#!/usr/bin/env python3
"""Telegram Master: backup and restore of the data directory (Railway volume or anywhere else).

    python3 railway_backup.py backup  [--full] [--no-telegram] [--keep N] [--data-dir DIR]
    python3 railway_backup.py restore (--file PATH | --file-id ID) [--force] [--show-env] [--data-dir DIR]
    python3 railway_backup.py list
    python3 railway_backup.py verify PATH

What a backup contains (one encrypted file):
  * 00_SYSTEM and 01_SESSIONS   accounts, settings, 2FA vault, history, Telegram sessions
    (with --full also 02_MEDIA, 03_BACKUPS and 04_LOGS)
  * env.json                    the TELEGRAM_* / GOOGLE_* / TM_* variables of the service,
                                including the vault key that cannot be recovered anywhere else
SQLite files are snapshotted with SQLite's own backup API, so they are consistent while the bot runs.

The file is encrypted with a passphrase (AES via Fernet, key derived with PBKDF2). Without the
passphrase it is useless, so it is safe to keep it in a Telegram chat. NEVER lose the passphrase.

Only the standard library and `cryptography` (already installed for the bot) are needed.
"""

import argparse
import base64
import getpass
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

MAGIC = b"TMBK1"
SALT_LEN = 16
PBKDF2_ITERATIONS = 600_000
FORMAT_VERSION = 1

APP_DIRS = ("00_SYSTEM", "01_SESSIONS", "02_MEDIA", "03_BACKUPS", "04_LOGS", "05_RUNTIME")
DEFAULT_DIRS = ("00_SYSTEM", "01_SESSIONS")
FULL_DIRS = ("00_SYSTEM", "01_SESSIONS", "02_MEDIA", "03_BACKUPS", "04_LOGS")
ALWAYS_EXCLUDED = ("02_MEDIA/TEMP", "05_RUNTIME/AUTH_TEMP")
SKIP_SUFFIXES = (".tmp", ".session-journal", "-wal", "-shm")
SQLITE_SUFFIXES = (".session", ".db")

ENV_PREFIXES = ("TELEGRAM_", "GOOGLE_", "TM_")
ENV_EXTRA = ("RAILWAY_DOCKERFILE_PATH", "RAILWAY_DEPLOYMENT_DRAINING_SECONDS", "ALLOW_EPHEMERAL_STORAGE")

MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_BOT_UPLOAD = 49 * 1024 * 1024        # Bot API sendDocument limit is 50 MB
MAX_BOT_DOWNLOAD = 19 * 1024 * 1024      # Bot API getFile limit is 20 MB
MIN_PASSPHRASE = 8
FILE_PREFIX = "telegram_master_backup_"
FILE_SUFFIX = ".tmbk"


class BackupError(Exception):
    pass


def say(message: str = "") -> None:
    print(message, flush=True)


# ------------------------------------------------------------------ paths

def resolve_data_dir(arg: str = "") -> Path:
    if arg:
        return Path(arg)
    explicit = os.getenv("TELEGRAM_DATA_DIR", "").strip()
    if explicit:
        return Path(explicit)
    mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if mount:
        return Path(mount) / "TelegramMaster"
    return Path("/data/TelegramMaster")


def backups_dir(data_dir: Path) -> Path:
    # next to the data directory (for example /data/backups), so it is on the same volume
    # but is never packed into a backup itself
    return data_dir.parent / "backups"


# ------------------------------------------------------------------ encryption

def _fernet(passphrase: str, salt: bytes):
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise BackupError("the 'cryptography' package is required (pip install cryptography).") from exc
    raw = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=32)
    return Fernet(base64.urlsafe_b64encode(raw))


def encrypt(data: bytes, passphrase: str) -> bytes:
    salt = os.urandom(SALT_LEN)
    return MAGIC + salt + _fernet(passphrase, salt).encrypt(data)


def decrypt(blob: bytes, passphrase: str) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + SALT_LEN + 10:
        raise BackupError("this is not a Telegram Master backup file.")
    salt = blob[len(MAGIC): len(MAGIC) + SALT_LEN]
    token = blob[len(MAGIC) + SALT_LEN:]
    try:
        from cryptography.fernet import InvalidToken
    except ImportError as exc:
        raise BackupError("the 'cryptography' package is required (pip install cryptography).") from exc
    try:
        return _fernet(passphrase, salt).decrypt(token)
    except InvalidToken as exc:
        raise BackupError("wrong passphrase, or the file is damaged.") from exc


def get_passphrase(confirm: bool) -> str:
    value = os.getenv("BACKUP_PASSPHRASE", "")
    if not value:
        if not sys.stdin or not sys.stdin.isatty():
            raise BackupError(
                "no passphrase. Start the command with  BACKUP_PASSPHRASE='your passphrase' "
                "(at least 8 characters)."
            )
        value = getpass.getpass("Passphrase: ")
        if confirm and getpass.getpass("Repeat passphrase: ") != value:
            raise BackupError("the two passphrases are different.")
    if len(value) < MIN_PASSPHRASE:
        raise BackupError(f"the passphrase must have at least {MIN_PASSPHRASE} characters.")
    return value


# ------------------------------------------------------------------ collecting files

def _excluded(rel: str) -> bool:
    return any(rel == item or rel.startswith(item + "/") for item in ALWAYS_EXCLUDED)


def collect_files(data_dir: Path, dirs) -> list:
    found = []
    for top in dirs:
        base = data_dir / top
        if not base.is_dir():
            continue
        for root, _dirs, names in os.walk(base):
            for name in sorted(names):
                path = Path(root) / name
                rel = path.relative_to(data_dir).as_posix()
                if _excluded(rel) or name.endswith(SKIP_SUFFIXES) or name.startswith("."):
                    continue
                if path.is_symlink() or not path.is_file():
                    continue
                found.append((rel, path))
    return sorted(found)


def snapshot(path: Path, tmpdir: Path) -> Path:
    """A consistent copy of a file. SQLite files go through SQLite's backup API."""
    target = tmpdir / uuid.uuid4().hex
    if path.name.endswith(SQLITE_SUFFIXES):
        src = dst = None
        try:
            src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
            dst = sqlite3.connect(str(target), timeout=10)
            src.backup(dst)
            dst.commit()
            return target
        except sqlite3.Error:
            say(f"  note: {path.name} could not be snapshotted as SQLite; copied as a plain file.")
        finally:
            for conn in (dst, src):
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
    shutil.copyfile(path, target)
    return target


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def capture_env() -> dict:
    return {
        name: value
        for name, value in sorted(os.environ.items())
        if (name.startswith(ENV_PREFIXES) or name in ENV_EXTRA) and value
    }


# ------------------------------------------------------------------ archive

def build_archive(data_dir: Path, dirs, env: dict) -> tuple:
    files = collect_files(data_dir, dirs)
    if not files:
        raise BackupError(f"no files found under {data_dir} ({', '.join(dirs)}).")
    total = sum(path.stat().st_size for _rel, path in files)
    if total > MAX_TOTAL_BYTES:
        raise BackupError(f"data is {total // (1024 * 1024)} MB; too large. Leave out --full.")

    with tempfile.TemporaryDirectory(prefix="tmbk_") as tmp:
        tmpdir = Path(tmp)
        buffer = io.BytesIO()
        entries = []
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for rel, path in files:
                snap = snapshot(path, tmpdir)
                digest = sha256_file(snap)
                archive.write(snap, arcname=rel)
                entries.append({"path": rel, "size": snap.stat().st_size, "sha256": digest})
                snap.unlink()
            sessions = sum(1 for item in entries if item["path"].startswith("01_SESSIONS/") and item["path"].endswith(".session"))
            meta = {
                "format": FORMAT_VERSION,
                "app": "TelegramMaster",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "source_data_dir": str(data_dir),
                "dirs": list(dirs),
                "sessions": sessions,
                "files": entries,
            }
            archive.writestr("env.json", json.dumps(env, ensure_ascii=False, indent=1))
            archive.writestr("meta.json", json.dumps(meta, ensure_ascii=False, indent=1))
    return buffer.getvalue(), meta


def read_archive(blob: bytes, passphrase: str) -> tuple:
    """Decrypts and fully verifies a backup. Returns (zipfile, meta, env)."""
    data = decrypt(blob, passphrase)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        bad = archive.testzip()
        if bad:
            raise BackupError(f"archive is damaged ({bad}).")
        meta = json.loads(archive.read("meta.json"))
        env = json.loads(archive.read("env.json"))
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        raise BackupError("the archive content is not valid.") from exc
    if meta.get("app") != "TelegramMaster" or meta.get("format") != FORMAT_VERSION:
        raise BackupError("unsupported backup format.")
    for entry in meta.get("files", []):
        content = archive.read(entry["path"])
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise BackupError(f"checksum mismatch for {entry['path']}.")
    return archive, meta, env


# ------------------------------------------------------------------ Telegram Bot API

def _api_base() -> str:
    return os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")


def _multipart(fields: dict, file_field: str, filename: str, data: bytes) -> tuple:
    boundary = "----tmbk" + uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + data + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def bot_api(token: str, method: str, fields: dict = None, file: tuple = None, timeout: int = 120):
    url = f"{_api_base()}/bot{token}/{method}"
    if file:
        body, content_type = _multipart(fields or {}, *file)
        request = urlrequest.Request(url, data=body, headers={"Content-Type": content_type})
    else:
        request = urlrequest.Request(url, data=urlparse.urlencode(fields or {}).encode())
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urlerror.HTTPError as exc:
        try:
            payload = json.loads(exc.read())
        except Exception:
            payload = {"ok": False, "description": f"HTTP {exc.code}"}
    except urlerror.URLError as exc:
        raise BackupError(f"network error: {exc.reason}") from exc
    if not payload.get("ok"):
        raise BackupError(f"Telegram refused the request: {payload.get('description', 'unknown error')}")
    return payload["result"]


def resolve_bot(args_token: str = "", args_chat: str = "") -> tuple:
    token = (args_token or os.getenv("BACKUP_BOT_TOKEN") or os.getenv("TELEGRAM_REMOTE_BOT_TOKEN") or "").strip()
    chat = (args_chat or os.getenv("BACKUP_CHAT_ID") or "").strip()
    if not chat:
        first = (os.getenv("TELEGRAM_REMOTE_ADMIN_IDS") or "").split(",")[0].strip()
        chat = first
    return token, chat


# ------------------------------------------------------------------ commands

def prune(directory: Path, keep: int) -> None:
    items = sorted(p for p in directory.glob(FILE_PREFIX + "*" + FILE_SUFFIX) if p.is_file())
    for old in items[:-keep] if keep > 0 else []:
        try:
            old.unlink()
        except OSError:
            pass


def cmd_backup(args) -> int:
    data_dir = resolve_data_dir(args.data_dir)
    if not data_dir.is_dir():
        raise BackupError(f"data directory not found: {data_dir}. Use --data-dir to point at it.")
    passphrase = get_passphrase(confirm=True)
    dirs = FULL_DIRS if args.full else DEFAULT_DIRS
    env = capture_env()

    say(f"Data directory : {data_dir}")
    say(f"Contents       : {', '.join(dirs)}")
    plain, meta = build_archive(data_dir, dirs, env)
    blob = encrypt(plain, passphrase)

    target_dir = backups_dir(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = target_dir / f"{FILE_PREFIX}{stamp}{FILE_SUFFIX}"
    tmp_target = target.with_name(target.name + ".part")
    tmp_target.write_bytes(blob)
    os.replace(tmp_target, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass

    read_archive(target.read_bytes(), passphrase)          # full verification of what was written
    digest = hashlib.sha256(blob).hexdigest()[:16]
    prune(target_dir, args.keep)

    say("")
    say(f"✅ Backup written and verified: {target}")
    say(f"   files: {len(meta['files'])} | sessions: {meta['sessions']} | variables: {len(env)} | "
        f"size: {len(blob) / 1024:.1f} KB | sha256: {digest}")

    exit_code = 0
    if not args.no_telegram:
        token, chat = resolve_bot(args.token, args.chat_id)
        if not token or not chat:
            say("⚠️  Not sent to Telegram: TELEGRAM_REMOTE_BOT_TOKEN / TELEGRAM_REMOTE_ADMIN_IDS are not visible in this shell.")
            say("   Pass --token and --chat-id, or download the file with the Railway CLI (see the guide).")
            exit_code = 3
        elif len(blob) > MAX_BOT_UPLOAD:
            say("⚠️  Not sent to Telegram: the file is bigger than 49 MB. Download it with the Railway CLI.")
            exit_code = 3
        else:
            try:
                caption = f"🔐 Telegram Master backup\n{target.name}\nsha256 {digest}\nsessions: {meta['sessions']}"
                result = bot_api(token, "sendDocument", {"chat_id": chat, "caption": caption},
                                 file=("document", target.name, blob))
                file_id = result["document"]["file_id"]
                bot_api(token, "sendMessage", {
                    "chat_id": chat,
                    "text": "🔑 file_id of the backup above (needed for  restore --file-id):\n\n" + file_id,
                })
                (target_dir / "last_backup.txt").write_text(f"{target.name}\n{file_id}\n", encoding="utf-8")
                say(f"✅ Sent to Telegram chat {chat}. The file_id was sent as a separate message.")
            except BackupError as exc:
                say(f"⚠️  Not sent to Telegram: {exc}")
                say("   The backup is still on the volume; download it with the Railway CLI.")
                exit_code = 3
    say("")
    say("Keep the passphrase somewhere safe. Without it the backup cannot be opened.")
    return exit_code


def _safe_target(data_dir: Path, rel: str) -> Path:
    clean = Path(rel)
    if clean.is_absolute() or ".." in clean.parts or not clean.parts or clean.parts[0] not in APP_DIRS:
        raise BackupError(f"refusing unsafe path in archive: {rel}")
    target = (data_dir / clean).resolve()
    if data_dir.resolve() not in target.parents:
        raise BackupError(f"refusing unsafe path in archive: {rel}")
    return target


def _has_state(data_dir: Path) -> bool:
    sessions = data_dir / "01_SESSIONS"
    if sessions.is_dir() and any(p.name.endswith(".session") for p in sessions.iterdir()):
        return True
    accounts = data_dir / "00_SYSTEM" / "accounts.json"
    try:
        return accounts.is_file() and accounts.read_text(encoding="utf-8").strip() not in ("", "{}")
    except OSError:
        return True


def _download_from_telegram(file_id: str, args, target_dir: Path) -> bytes:
    token, _chat = resolve_bot(args.token)
    if not token:
        raise BackupError("TELEGRAM_REMOTE_BOT_TOKEN is not set; cannot download. Use --file instead.")
    info = bot_api(token, "getFile", {"file_id": file_id})
    if info.get("file_size", 0) > MAX_BOT_DOWNLOAD:
        raise BackupError("the file is bigger than 20 MB; download it manually and use --file.")
    url = f"{_api_base()}/file/bot{token}/{info['file_path']}"
    try:
        with urlrequest.urlopen(url, timeout=120) as response:
            blob = response.read(MAX_BOT_DOWNLOAD + 1)
    except (urlerror.URLError, urlerror.HTTPError) as exc:
        raise BackupError(f"download failed: {getattr(exc, 'reason', exc)}") from exc
    if len(blob) > MAX_BOT_DOWNLOAD:
        raise BackupError("the file is bigger than 20 MB; download it manually and use --file.")
    target_dir.mkdir(parents=True, exist_ok=True)
    saved = target_dir / f"downloaded_{datetime.now().strftime('%Y%m%d_%H%M%S')}{FILE_SUFFIX}"
    saved.write_bytes(blob)
    say(f"Downloaded from Telegram: {saved}")
    return blob


def cmd_restore(args) -> int:
    data_dir = resolve_data_dir(args.data_dir)
    target_dir = backups_dir(data_dir)
    if args.file:
        path = Path(args.file)
        if not path.is_file():
            raise BackupError(f"file not found: {path}")
        blob = path.read_bytes()
    else:
        blob = _download_from_telegram(args.file_id, args, target_dir)

    passphrase = get_passphrase(confirm=False)
    archive, meta, env = read_archive(blob, passphrase)
    say(f"Backup from {meta['created_at']} | files: {len(meta['files'])} | sessions: {meta['sessions']} | checksums OK")

    data_dir.mkdir(parents=True, exist_ok=True)
    if _has_state(data_dir):
        if not args.force:
            raise BackupError(
                f"{data_dir} already contains accounts or sessions. Nothing was changed. "
                "Run again with --force to replace them (the current ones are kept in the backups folder)."
            )
        moved = target_dir / f"replaced_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        moved.mkdir(parents=True, exist_ok=True)
        for name in ("00_SYSTEM", "01_SESSIONS"):
            if (data_dir / name).exists():
                shutil.move(str(data_dir / name), str(moved / name))
        say(f"Existing state moved to {moved}")

    restored = 0
    for entry in meta["files"]:
        target = _safe_target(data_dir, entry["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.restore.tmp")
        tmp.write_bytes(archive.read(entry["path"]))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
        restored += 1

    say(f"✅ Restored {restored} files into {data_dir}")
    if env:
        say("")
        say(f"The backup contains {len(env)} service variables:")
        for name in env:
            say(f"   {name}")
        if args.show_env:
            say("")
            say("---- values (secret, do not share) ----")
            for name, value in env.items():
                say(f"{name}={value}")
        else:
            say("Add --show-env to print their values so you can set them in Railway.")
    say("")
    say("Next: restart the service so the bot loads the restored sessions.")
    return 0


def cmd_list(args) -> int:
    data_dir = resolve_data_dir(args.data_dir)
    directory = backups_dir(data_dir)
    items = sorted(directory.glob("*" + FILE_SUFFIX)) if directory.is_dir() else []
    if not items:
        say(f"No backups in {directory}")
        return 0
    for item in items:
        say(f"{item.name}  {item.stat().st_size / 1024:.1f} KB")
    last = directory / "last_backup.txt"
    if last.exists():
        say("")
        say("last upload (name, file_id):")
        say(last.read_text(encoding="utf-8").strip())
    return 0


def cmd_verify(args) -> int:
    path = Path(args.path)
    if not path.is_file():
        raise BackupError(f"file not found: {path}")
    _archive, meta, env = read_archive(path.read_bytes(), get_passphrase(confirm=False))
    say(f"✅ OK | created {meta['created_at']} | files: {len(meta['files'])} | sessions: {meta['sessions']} | variables: {len(env)}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Telegram Master backup and restore.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("backup", help="create an encrypted backup and send it to the admin on Telegram")
    p.add_argument("--full", action="store_true", help="also include media, local backups and logs")
    p.add_argument("--no-telegram", action="store_true", help="only keep the file on the volume")
    p.add_argument("--keep", type=int, default=5, help="how many backup files to keep on the volume")
    p.add_argument("--data-dir", default="")
    p.add_argument("--token", default="", help="bot token (default: TELEGRAM_REMOTE_BOT_TOKEN)")
    p.add_argument("--chat-id", default="", help="chat to send to (default: first TELEGRAM_REMOTE_ADMIN_IDS)")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="restore a backup into the data directory")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", default="", help="path of a .tmbk file")
    group.add_argument("--file-id", default="", help="Telegram file_id sent by the backup command")
    p.add_argument("--force", action="store_true", help="replace existing accounts and sessions")
    p.add_argument("--show-env", action="store_true", help="print the saved variable values")
    p.add_argument("--data-dir", default="")
    p.add_argument("--token", default="")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("list", help="list backups on the volume")
    p.add_argument("--data-dir", default="")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("verify", help="check that a backup file opens and is intact")
    p.add_argument("path")
    p.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BackupError as exc:
        say(f"❌ {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
