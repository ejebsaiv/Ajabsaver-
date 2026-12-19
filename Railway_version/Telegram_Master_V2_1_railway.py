# -*- coding: utf-8 -*-
"""
Telegram Master V14.5-fixed18 — Railway edition
Telethon user-account core + aiogram remote control (+ optional Google Drive backup).

Railway notes:
  * Railway's container filesystem is ephemeral. Attach a Volume to the service;
    its mount path (RAILWAY_VOLUME_MOUNT_PATH) is used as the data directory, so
    sessions, config, 2FA vault and history.db survive redeploys and restarts.
  * All secrets come from Railway service Variables (no Colab Secrets / Drive mount).
  * Google Drive (service account) is OPTIONAL and only used as an extra backup.
  * SIGTERM (sent by Railway on redeploy/stop) is handled: the bot shuts down
    gracefully and flushes state before the container exits.
  * Run exactly ONE replica: the same Telegram session must never be used from
    two places at once (AuthKeyDuplicated).
"""

import os
import json
import asyncio
import time
import shutil
import logging
import logging.handlers
import re
import sqlite3
import tempfile
import io
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Tuple
from contextlib import contextmanager

import aiohttp
from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient, events
# This application uses the telethon-secret-chat API (start_secret_chat,
# send_secret_message, add_secret_event_handler).  The separate tg-secret
# package exposes TelegramSecretClient, not this SecretChatManager API.
try:
    from telethon_secret_chat import SecretChatManager
except ImportError:
    SecretChatManager = None
from telethon.errors import (
    FloodWaitError,
    SessionPasswordNeededError,
    AuthKeyError,
    RPCError,
    PasswordHashInvalidError,
)

# ============================================================
# 0) PATHS
# ============================================================

# Priority: explicit TELEGRAM_DATA_DIR > Railway Volume mount path > /data
_volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "/data"
BASE_DIR = Path(os.getenv("TELEGRAM_DATA_DIR") or (Path(_volume) / "TelegramMaster"))

SYSTEM_DIR = BASE_DIR / "00_SYSTEM"
SESSIONS_DIR = BASE_DIR / "01_SESSIONS"
MEDIA_DIR = BASE_DIR / "02_MEDIA"
MEDIA_TEMP_DIR = MEDIA_DIR / "TEMP"
MEDIA_SAVED_DIR = MEDIA_DIR / "SAVED"
BACKUPS_DIR = BASE_DIR / "03_BACKUPS"
SESSION_BACKUPS_DIR = BACKUPS_DIR / "SESSIONS"
MEDIA_BACKUPS_DIR = BACKUPS_DIR / "MEDIA"
LOG_DIR = BASE_DIR / "04_LOGS"
RUNTIME_DIR = BASE_DIR / "05_RUNTIME"
AUTH_TEMP_DIR = RUNTIME_DIR / "AUTH_TEMP"

CONFIG_FILE = SYSTEM_DIR / "config.json"
ACCOUNTS_FILE = SYSTEM_DIR / "accounts.json"
SETTINGS_FILE = SYSTEM_DIR / "settings.json"
HISTORY_DB = SYSTEM_DIR / "history.db"
MANIFEST_FILE = SYSTEM_DIR / "README.txt"
LOG_FILE = LOG_DIR / "bot.log"
VAULT_FILE = SYSTEM_DIR / "secure_vault.enc"

for folder in (
    BASE_DIR, SYSTEM_DIR, SESSIONS_DIR, MEDIA_DIR, MEDIA_TEMP_DIR,
    MEDIA_SAVED_DIR, BACKUPS_DIR, SESSION_BACKUPS_DIR, MEDIA_BACKUPS_DIR,
    LOG_DIR, RUNTIME_DIR, AUTH_TEMP_DIR,
):
    folder.mkdir(parents=True, exist_ok=True)

if not MANIFEST_FILE.exists():
    MANIFEST_FILE.write_text(
        "Telegram Master V14.2.1\n\n"
        "00_SYSTEM  = local configuration and account state\n"
        "01_SESSIONS = Telegram .session files\n"
        "02_MEDIA   = temporary and saved media\n"
        "03_BACKUPS = optional local backup copies\n"
        "04_LOGS    = rotating application logs\n"
        "05_RUNTIME = runtime-only application data\n"
        "AUTH_TEMP  = temporary login sessions removed unless auth succeeds\n\n"
        "Secrets are supplied only through environment variables.\n",
        encoding="utf-8",
    )

TEMP_DOWNLOAD_DIR = MEDIA_TEMP_DIR


# ============================================================
# 0.5) GOOGLE DRIVE PERSISTENCE
# ============================================================

class GoogleDriveSync:
    """Drive-backed persistence using a service-account-accessible folder."""
    SCOPES = ["https://www.googleapis.com/auth/drive"]
    FOLDER_MIME = "application/vnd.google-apps.folder"

    def __init__(self, root: Path):
        self.root = root
        self.folder_id = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "").strip()
        self.credentials_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        self.credentials_b64 = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON_B64", "").strip()
        self.service = None
        self.enabled = False
        self._initialized = False
        self._dirty = True

    @property
    def configured(self) -> bool:
        return bool(self.folder_id and (self.credentials_json or self.credentials_b64))

    def mark_dirty(self, _path: Optional[Path] = None):
        self._dirty = True

    def _init_service(self) -> bool:
        if self._initialized:
            return self.enabled
        self._initialized = True
        if not self.folder_id:
            logger.warning("Google Drive disabled: GOOGLE_DRIVE_FOLDER_ID missing.")
            return False
        raw = self.credentials_json
        if not raw and self.credentials_b64:
            try:
                import base64
                raw = base64.b64decode(self.credentials_b64).decode("utf-8")
            except Exception:
                logger.exception("Could not decode GOOGLE_SERVICE_ACCOUNT_JSON_B64.")
                return False
        if not raw:
            logger.warning("Google Drive disabled: service-account credentials missing.")
            return False
        try:
            from google.oauth2.service_account import Credentials
            from googleapiclient.discovery import build
            info = json.loads(raw)
            creds = Credentials.from_service_account_info(info, scopes=self.SCOPES)
            self.service = build("drive", "v3", credentials=creds, cache_discovery=False)
            self.enabled = True
            logger.info("Google Drive persistence initialized.")
            return True
        except Exception:
            logger.exception("Google Drive initialization failed.")
            self.enabled = False
            return False

    @staticmethod
    def _escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    def _find_child(self, parent_id: str, name: str, mime_type: Optional[str] = None):
        if not self._init_service():
            return None
        q = [f"'{parent_id}' in parents", "trashed = false", f"name = '{self._escape(name)}'"]
        if mime_type:
            q.append(f"mimeType = '{mime_type}'")
        result = self.service.files().list(q=" and ".join(q), fields="files(id,name,mimeType,modifiedTime)", pageSize=100).execute()
        rows = result.get("files", [])
        return rows[0] if rows else None

    def _ensure_folder(self, parent_id: str, name: str) -> str:
        existing = self._find_child(parent_id, name, self.FOLDER_MIME)
        if existing:
            return existing["id"]
        created = self.service.files().create(
            body={"name": name, "mimeType": self.FOLDER_MIME, "parents": [parent_id]},
            fields="id",
        ).execute()
        return created["id"]

    def _remote_parent(self, rel_parent: Path) -> str:
        parent = self.folder_id
        for part in rel_parent.parts:
            if part in ("", "."):
                continue
            parent = self._ensure_folder(parent, part)
        return parent

    def pull(self) -> bool:
        if not self._init_service():
            return False
        try:
            self._pull_folder(self.folder_id, Path("."))
            self._dirty = False
            logger.info("Google Drive sync-down completed.")
            return True
        except Exception:
            logger.exception("Google Drive sync-down failed.")
            return False

    def _pull_folder(self, parent_id: str, rel_dir: Path):
        from googleapiclient.http import MediaIoBaseDownload
        token = None
        while True:
            response = self.service.files().list(
                q=f"'{parent_id}' in parents and trashed = false",
                fields="nextPageToken,files(id,name,mimeType,modifiedTime)",
                pageSize=1000,
                pageToken=token,
            ).execute()
            for item in response.get("files", []):
                rel = rel_dir / item["name"]
                local = self.root / rel
                if item.get("mimeType") == self.FOLDER_MIME:
                    local.mkdir(parents=True, exist_ok=True)
                    self._pull_folder(item["id"], rel)
                    continue
                download = not local.exists()
                if local.exists():
                    try:
                        lm = datetime.fromtimestamp(local.stat().st_mtime, tz=timezone.utc)
                        rm = datetime.fromisoformat(item["modifiedTime"].replace("Z", "+00:00"))
                        download = rm > lm
                    except Exception:
                        download = False
                if download:
                    local.parent.mkdir(parents=True, exist_ok=True)
                    request = self.service.files().get_media(fileId=item["id"])
                    with local.open("wb") as fh:
                        downloader = MediaIoBaseDownload(fh, request, chunksize=8 * 1024 * 1024)
                        done = False
                        while not done:
                            _, done = downloader.next_chunk()
            token = response.get("nextPageToken")
            if not token:
                break

    def sync_up(self, force: bool = False) -> bool:
        if not force and not self._dirty:
            return True
        if not self._init_service():
            return False
        try:
            from googleapiclient.http import MediaFileUpload
            excluded = ("02_MEDIA/TEMP", "05_RUNTIME/AUTH_TEMP")
            for path in self.root.rglob("*"):
                if not path.is_file():
                    continue
                rel = path.relative_to(self.root).as_posix()
                if any(rel == x or rel.startswith(x + "/") for x in excluded):
                    continue
                parent = self._remote_parent(path.relative_to(self.root).parent)
                existing = self._find_child(parent, path.name)
                media = MediaFileUpload(str(path), resumable=True)
                if existing:
                    self.service.files().update(fileId=existing["id"], media_body=media).execute()
                else:
                    self.service.files().create(body={"name": path.name, "parents": [parent]}, media_body=media, fields="id").execute()
            self._dirty = False
            logger.info("Google Drive sync-up completed.")
            return True
        except Exception:
            logger.exception("Google Drive sync-up failed.")
            return False

drive_sync = GoogleDriveSync(BASE_DIR)


def print_data_layout():
    """Show the data directory layout once at startup."""
    print(f"\n📁 Data directory: {BASE_DIR}")
    print("├── 00_SYSTEM/    config, accounts, settings, history, vault")
    print("├── 01_SESSIONS/  Telegram session files")
    print("├── 02_MEDIA/     temporary and saved media")
    print("├── 03_BACKUPS/   optional local backups")
    print("├── 04_LOGS/      rotating logs")
    print("└── 05_RUNTIME/   runtime-only files")
    print()


# ============================================================
# 1) LOGGING
# ============================================================

logger = logging.getLogger("TelegramMasterV14_5_fixed18")
logger.setLevel(logging.INFO)
logger.propagate = False

if not logger.handlers:
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)

# ============================================================
# 2) RUNTIME SETTINGS
# ============================================================

MAX_CONCURRENT_CLIENTS = 5
MAX_INFO_CONCURRENT = 3

MAX_RETRY = 3
RETRY_DELAY = 5
HTTP_TIMEOUT = 120

REMOTE_STATE_TIMEOUT = 10 * 60
CACHE_TTL = 60

BOT_TOKEN: Optional[str] = None
REMOTE_BOT_TOKEN: Optional[str] = None
REMOTE_ADMIN_IDS: set[int] = set()
BACKUP_CHANNEL_INPUT: Optional[str] = None
API_ID: Optional[int] = None
API_HASH: Optional[str] = None
VAULT_KEY: Optional[bytes] = None

_bot_session: Optional[aiohttp.ClientSession] = None

# ============================================================
# 3) SAFE CONFIG FILE
# ============================================================

class ConfigManager:
    @staticmethod
    def load(file_path: Path, default: Optional[dict] = None) -> dict:
        if default is None:
            default = {}

        if not file_path.exists():
            return dict(default)

        try:
            with file_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else dict(default)

        except json.JSONDecodeError as e:
            logger.error("JSON decode error in %s: %s", file_path, e)
            backup_path = file_path.with_suffix(file_path.suffix + ".corrupted_backup")
            try:
                shutil.copy2(file_path, backup_path)
            except OSError as backup_error:
                logger.warning("Could not preserve corrupted config: %s", backup_error)
            return dict(default)

        except OSError as e:
            logger.error("Error loading %s: %s", file_path, e)
            return dict(default)

    @staticmethod
    def save(file_path: Path, data: dict) -> bool:
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)

            fd, temp_name = tempfile.mkstemp(
                prefix=f".{file_path.name}.",
                suffix=".tmp",
                dir=str(file_path.parent),
            )

            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(
                        data,
                        f,
                        indent=4,
                        ensure_ascii=False,
                    )
                    f.flush()
                    os.fsync(f.fileno())

                os.replace(temp_name, file_path)

            finally:
                if os.path.exists(temp_name):
                    try:
                        os.remove(temp_name)
                    except OSError:
                        pass

            drive_sync.mark_dirty(file_path)
            return True

        except OSError as e:
            logger.error("Error saving %s: %s", file_path, e)
            return False


# ============================================================
# 4) SQLITE HISTORY
# ============================================================

class HistoryStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._initialize()

    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize(self):
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    sender_name TEXT,
                    sender_username TEXT,
                    phone TEXT,
                    file_name TEXT,
                    file_size_bytes INTEGER,
                    media_type TEXT,
                    caption_snippet TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_timestamp "
                "ON history(timestamp)"
            )
            conn.commit()

    def add(self, entry: dict):
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO history (
                    timestamp,
                    sender_name,
                    sender_username,
                    phone,
                    file_name,
                    file_size_bytes,
                    media_type,
                    caption_snippet
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.get("timestamp"),
                    entry.get("sender_name"),
                    entry.get("sender_username"),
                    entry.get("phone"),
                    entry.get("file_name"),
                    entry.get("file_size_bytes", 0),
                    entry.get("media_type"),
                    entry.get("caption_snippet"),
                ),
            )
            conn.commit()
            drive_sync.mark_dirty(self.db_path)

    def last(self, limit: int = 10) -> List[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT timestamp, sender_name, sender_username, phone,
                       file_name, file_size_bytes, media_type, caption_snippet
                FROM history
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        return [dict(row) for row in rows]

history_store = HistoryStore(HISTORY_DB)

# ============================================================
# 5) SETTINGS MANAGER
# ============================================================

class SettingsManager:
    def __init__(self):
        self._active_status: Dict[str, bool] = {}
        self._load()

    def _load(self):
        data = ConfigManager.load(SETTINGS_FILE, {"accounts": {}})
        self._active_status = {}

        for name, info in data.get("accounts", {}).items():
            self._active_status[name] = bool(info.get("active", True))

    def save(self):
        data = {
            "accounts": {
                name: {"active": active}
                for name, active in self._active_status.items()
            }
        }
        ConfigManager.save(SETTINGS_FILE, data)

    def get(self, session_name: str, default: bool = True) -> bool:
        return self._active_status.get(session_name, default)

    def set(self, session_name: str, active: bool):
        self._active_status[session_name] = bool(active)
        self.save()

    def toggle(self, session_name: str) -> bool:
        new_status = not self.get(session_name)
        self.set(session_name, new_status)
        return new_status

    def remove(self, session_name: str):
        if session_name in self._active_status:
            del self._active_status[session_name]
            self.save()

    def sync_with_sessions(self):
        session_names = get_session_files()
        changed = False

        for name in session_names:
            if name not in self._active_status:
                self._active_status[name] = True
                changed = True

        stale = [n for n in self._active_status if n not in session_names]
        for name in stale:
            del self._active_status[name]
            changed = True

        if changed:
            self.save()

        return dict(self._active_status)

settings_manager = SettingsManager()

# ============================================================
# 6) TELEGRAM CLIENT MANAGER
# ============================================================

class ClientManager:
    def __init__(self):
        self.clients: Dict[str, TelegramClient] = {}
        self.tasks: Dict[str, asyncio.Task] = {}
        self.lock = asyncio.Lock()

    def get(self, name: str) -> Optional[TelegramClient]:
        return self.clients.get(name)

    def names(self) -> List[str]:
        return list(self.clients.keys())

    async def add_running_client(
        self,
        name: str,
        client: TelegramClient,
    ):
        async with self.lock:
            self.clients[name] = client

            task = asyncio.create_task(
                self._run_client(name, client),
                name=f"telegram-client-{name}",
            )
            self.tasks[name] = task

    async def _run_client(self, name: str, client: TelegramClient):
        try:
            await client.run_until_disconnected()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Client task crashed for %s", name)
        finally:
            async with self.lock:
                current = self.clients.get(name)
                if current is client:
                    self.clients.pop(name, None)

                task = self.tasks.get(name)
                current_task = asyncio.current_task()
                if task is current_task:
                    self.tasks.pop(name, None)

    async def remove(self, name: str):
        async with self.lock:
            client = self.clients.pop(name, None)
            task = self.tasks.pop(name, None)

        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        if client:
            try:
                await client.disconnect()
            except Exception as e:
                logger.warning("Disconnect error for %s: %s", name, e)

    async def stop_all(self):
        names = self.names()
        if names:
            await asyncio.gather(
                *(self.remove(name) for name in names),
                return_exceptions=True,
            )

client_manager = ClientManager()

# ============================================================
# 7) REMOTE STATE
# ============================================================

remote_state: Dict[int, dict] = {}
remote_state_lock = asyncio.Lock()

async def clear_remote_state(chat_id: int):
    async with remote_state_lock:
        state = remote_state.pop(chat_id, None)

    if not state:
        return

    client = state.get("client")
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass

    if state.get("temp_session"):
        session_name = state.get("session_name")
        if session_name:
            delete_temp_session_files(session_name)

async def cleanup_expired_remote_states():
    now = time.monotonic()
    expired = []

    async with remote_state_lock:
        for chat_id, state in remote_state.items():
            if now - state.get("last_activity", now) > REMOTE_STATE_TIMEOUT:
                expired.append(chat_id)

    for chat_id in expired:
        await clear_remote_state(chat_id)
        logger.info("Expired remote state for chat_id=%s", chat_id)

    purge_stale_auth_temp_sessions()

# ============================================================
# 8) DEVICE DATA
# ============================================================

DEVICE_MODEL = os.getenv("TELEGRAM_DEVICE_MODEL", "TelegramMaster Railway")  # unchanged default; override via env if desired
SYSTEM_VERSION = os.getenv("TELEGRAM_SYSTEM_VERSION", "Linux")

def get_device_model(_filename_hash: str) -> Tuple[str, str]:
    return DEVICE_MODEL, SYSTEM_VERSION


def generate_session_filename(phone: str) -> str:
    return f"{int(time.time())}_{phone}"

# ============================================================
# 9) SESSION FILE HELPERS
# ============================================================

def get_session_files() -> List[str]:
    if not SESSIONS_DIR.exists():
        return []

    return sorted(
        p.stem
        for p in SESSIONS_DIR.iterdir()
        if p.is_file() and p.name.endswith(".session")
    )


def delete_session_files(session_name: str):
    for ext in (".session", ".session-journal"):
        path = SESSIONS_DIR / f"{session_name}{ext}"
        try:
            if path.exists():
                path.unlink()
                logger.info("Deleted session file: %s", path)
        except OSError as e:
            logger.warning("Could not delete %s: %s", path, e)


def delete_temp_session_files(session_name: str):
    for ext in (".session", ".session-journal"):
        path = AUTH_TEMP_DIR / f"{session_name}{ext}"
        try:
            if path.exists():
                path.unlink()
                logger.info("Deleted temporary auth session: %s", path)
        except OSError as e:
            logger.warning("Could not delete temporary session %s: %s", path, e)


def promote_authenticated_session(session_name: str) -> bool:
    temp_files = [
        AUTH_TEMP_DIR / f"{session_name}.session",
        AUTH_TEMP_DIR / f"{session_name}.session-journal",
    ]
    existing = [p for p in temp_files if p.exists()]

    if not (AUTH_TEMP_DIR / f"{session_name}.session").exists():
        logger.error("Temporary authenticated session is missing: %s", session_name)
        return False

    final_session = SESSIONS_DIR / f"{session_name}.session"
    final_journal = SESSIONS_DIR / f"{session_name}.session-journal"

    try:
        if final_session.exists():
            logger.error("Refusing to overwrite existing session: %s", final_session)
            delete_temp_session_files(session_name)
            return False

        tmp_final = SESSIONS_DIR / f".{session_name}.promote.tmp"
        shutil.copy2(AUTH_TEMP_DIR / f"{session_name}.session", tmp_final)
        os.replace(tmp_final, final_session)

        temp_journal = AUTH_TEMP_DIR / f"{session_name}.session-journal"
        if temp_journal.exists():
            tmp_journal = SESSIONS_DIR / f".{session_name}.journal.promote.tmp"
            shutil.copy2(temp_journal, tmp_journal)
            os.replace(tmp_journal, final_journal)

        for path in existing:
            try:
                path.unlink()
            except OSError:
                pass

        drive_sync.mark_dirty(final_session)
        logger.info("Authenticated session promoted to 01_SESSIONS: %s", session_name)
        return True

    except Exception:
        logger.exception("Failed to promote authenticated session: %s", session_name)
        for leftover in (
            SESSIONS_DIR / f".{session_name}.promote.tmp",
            SESSIONS_DIR / f".{session_name}.journal.promote.tmp",
        ):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
        delete_session_files(session_name)
        return False


def purge_stale_auth_temp_sessions(max_age_seconds: int = REMOTE_STATE_TIMEOUT):
    now = time.time()
    for path in AUTH_TEMP_DIR.glob("*.session"):
        try:
            if now - path.stat().st_mtime > max_age_seconds:
                delete_temp_session_files(path.stem)
        except OSError:
            pass

# ============================================================
# 10) ACCOUNTS STORAGE
# ============================================================

def load_accounts() -> dict:
    data = ConfigManager.load(ACCOUNTS_FILE, {})
    changed = False
    for _name, info in data.items():
        if not isinstance(info, dict):
            continue
        if "two_fa" in info:
            info.pop("two_fa", None)
            info["two_fa_enabled"] = True
            changed = True
        elif "two_fa_enabled" not in info:
            info["two_fa_enabled"] = False
            changed = True
    if changed:
        ConfigManager.save(ACCOUNTS_FILE, data)
    return data

def save_accounts(accounts: dict) -> bool:
    return ConfigManager.save(ACCOUNTS_FILE, accounts)

def normalize_phone(value: str) -> str:
    return re.sub(r"\D", "", value or "")

def find_account_by_phone(phone: str) -> Optional[Tuple[str, dict]]:
    target = normalize_phone(phone)
    if not target:
        return None
    for session_name, info in load_accounts().items():
        if info.get("logged_out"):
            continue
        if normalize_phone(str(info.get("phone", ""))) == target:
            return session_name, info
    return None

def upsert_account(session_name: str, data: dict):
    accounts = load_accounts()
    accounts[session_name] = data
    save_accounts(accounts)

def remove_account(session_name: str):
    accounts = load_accounts()
    if session_name in accounts:
        del accounts[session_name]
        save_accounts(accounts)

# ============================================================
# 11) SECRETS / ENVIRONMENT
# ============================================================

def load_runtime_secrets():
    global BOT_TOKEN, REMOTE_BOT_TOKEN, REMOTE_ADMIN_IDS, BACKUP_CHANNEL_INPUT, API_ID, API_HASH

    api_id_raw = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    remote_token = os.getenv("TELEGRAM_REMOTE_BOT_TOKEN", "").strip()
    admin_ids_raw = os.getenv("TELEGRAM_REMOTE_ADMIN_IDS", "").strip()
    backup_channel_raw = os.getenv("TELEGRAM_BACKUP_CHANNEL", "").strip()
    vault_key_raw = os.getenv("TELEGRAM_2FA_VAULT_KEY", "").strip()

    if not api_id_raw or not api_hash or not bot_token or not remote_token:
        raise RuntimeError("Missing required Telegram environment variables.")

    try:
        API_ID = int(api_id_raw)
    except (TypeError, ValueError):
        raise ValueError("TELEGRAM_API_ID is invalid.")

    API_HASH = api_hash
    BOT_TOKEN = bot_token
    REMOTE_BOT_TOKEN = remote_token
    BACKUP_CHANNEL_INPUT = backup_channel_raw or None

    global VAULT_KEY
    if vault_key_raw:
        try:
            candidate_key = vault_key_raw.encode("ascii")
            Fernet(candidate_key)
            VAULT_KEY = candidate_key
            logger.info("2FA vault key loaded.")
        except Exception as exc:
            raise ValueError("TELEGRAM_2FA_VAULT_KEY is invalid. Generate a Fernet key.") from exc
    else:
        VAULT_KEY = None
        logger.warning("2FA vault key not configured; 2FA passwords will not be stored.")

    REMOTE_ADMIN_IDS = set()
    for raw in admin_ids_raw.split(","):
        raw = raw.strip()
        if raw:
            try:
                REMOTE_ADMIN_IDS.add(int(raw))
            except ValueError:
                logger.warning("Ignoring invalid admin ID environment value.")
    if not REMOTE_ADMIN_IDS:
        raise RuntimeError("TELEGRAM_REMOTE_ADMIN_IDS must contain at least one numeric Telegram user ID.")

    drive_sync.folder_id = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "").strip()
    drive_sync.credentials_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    drive_sync.credentials_b64 = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON_B64", "").strip()
    if drive_sync.configured:
        logger.info("Google Drive backup is enabled.")
    else:
        logger.info("Google Drive backup is disabled; using the Railway Volume only.")
    logger.info("Runtime configuration loaded from environment variables.")


# ============================================================
# 12) HTTP SESSION / BOT API
# ============================================================

async def get_bot_session() -> aiohttp.ClientSession:
    global _bot_session

    if _bot_session is None or _bot_session.closed:
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
        _bot_session = aiohttp.ClientSession(timeout=timeout)

    return _bot_session

async def close_bot_session():
    global _bot_session

    if _bot_session and not _bot_session.closed:
        await _bot_session.close()

    _bot_session = None

async def validate_channel_via_bot(channel_input: str) -> bool:
    if not BOT_TOKEN:
        return False

    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/getChat"
        session = await get_bot_session()

        async with session.post(
            url,
            json={"chat_id": channel_input},
        ) as resp:
            if resp.status == 200:
                return True

            text = await resp.text()
            logger.warning("Bot getChat failed: HTTP %s - %s", resp.status, text[:300])
            return False

    except Exception as e:
        logger.warning("validate_channel_via_bot error: %s", e)
        return False

async def send_via_bot(
    file_path: str,
    caption: str,
    chat_id: Any,
    retry: int = 2,
) -> bool:
    if not BOT_TOKEN:
        return False

    for attempt in range(1, retry + 1):
        try:
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
            session = await get_bot_session()

            data = aiohttp.FormData()
            data.add_field("chat_id", str(chat_id))
            data.add_field("caption", caption)

            with open(file_path, "rb") as f:
                data.add_field(
                    "document",
                    f,
                    filename=os.path.basename(file_path),
                )

                async with session.post(url, data=data) as resp:
                    if resp.status == 200:
                        logger.info("File sent via Bot API successfully.")
                        return True

                    response_text = await resp.text()
                    logger.error(
                        "Bot API error HTTP %s: %s",
                        resp.status,
                        response_text[:500],
                    )

                    if resp.status in (400, 403):
                        return False

        except asyncio.TimeoutError:
            logger.warning("Bot upload timeout on attempt %s", attempt)

        except OSError as e:
            logger.error("Could not read upload file: %s", e)
            return False

        except Exception:
            logger.exception("Bot upload error on attempt %s", attempt)

        if attempt < retry:
            delay = RETRY_DELAY * (2 ** (attempt - 1))
            await asyncio.sleep(min(delay, 30))

    return False

# ============================================================
# 13) BACKUP CHANNEL
# ============================================================

backup_channel_entity = None
backup_channel_input_cached = None

def get_configured_backup_channel() -> Optional[str]:
    if BACKUP_CHANNEL_INPUT:
        return str(BACKUP_CHANNEL_INPUT).strip() or None

    config = ConfigManager.load(CONFIG_FILE)
    value = config.get("backup_channel")
    if value is None:
        return None
    value = str(value).strip()
    return value or None

async def get_backup_channel(
    client: TelegramClient,
) -> Optional[Any]:
    global backup_channel_entity
    global backup_channel_input_cached

    channel_input = get_configured_backup_channel()

    if not channel_input:
        return None

    channel_input = str(channel_input).strip()

    if (
        backup_channel_entity is not None
        and backup_channel_input_cached == channel_input
    ):
        return backup_channel_entity

    try:
        if channel_input.lstrip("-").isdigit():
            entity = await client.get_entity(int(channel_input))
        else:
            entity = await client.get_entity(channel_input)

        # fresh_backup_entity_patched: force-refresh from Telegram API to avoid stale forum=False cache
        try:
            from telethon.tl import types as _tl_types, functions as _tl_functions
            if hasattr(entity, "access_hash") and getattr(entity, "access_hash", None) is not None:
                _inp = _tl_types.InputChannel(entity.id, entity.access_hash)
            else:
                _inp = await client.get_input_entity(entity)
            _fresh = await client(_tl_functions.channels.GetChannelsRequest([_inp]))
            if getattr(_fresh, "chats", None):
                entity = _fresh.chats[0]
                logger.info(
                    "Backup destination refreshed: id=%s title=%r forum=%s megagroup=%s broadcast=%s",
                    getattr(entity, "id", None),
                    getattr(entity, "title", None),
                    getattr(entity, "forum", None),
                    getattr(entity, "megagroup", None),
                    getattr(entity, "broadcast", None),
                )
        except Exception as _ref_exc:
            logger.warning("Could not refresh backup destination (%s: %s); using cached entity.", type(_ref_exc).__name__, _ref_exc)

        backup_channel_entity = entity
        backup_channel_input_cached = channel_input

        return entity

    except Exception as e:
        logger.warning("Could not resolve backup channel: %s", e)
        return None

async def send_to_backup_channel(
    client: TelegramClient,
    file_path: str,
    caption: str,
    retry: int = MAX_RETRY,
) -> bool:
    if not os.path.exists(file_path):
        logger.error("Backup file not found: %s", file_path)
        return False

    channel_input = get_configured_backup_channel()

    if not channel_input:
        logger.warning("Backup channel is not configured.")
        return False

    channel_input = str(channel_input).strip()

    try:
        chat_id = (
            int(channel_input)
            if channel_input.lstrip("-").isdigit()
            else channel_input
        )
    except (TypeError, ValueError):
        chat_id = channel_input

    entity = await get_backup_channel(client)

    if entity is not None:
        for attempt in range(1, retry + 1):
            try:
                await client.send_file(
                    entity,
                    file_path,
                    caption=caption,
                    force_document=False,
                )
                logger.info(
                    "Backup sent through user client: attempt %s",
                    attempt,
                )
                return True

            except FloodWaitError as e:
                logger.warning(
                    "FloodWait while backing up: %s seconds",
                    e.seconds,
                )
                await asyncio.sleep(e.seconds)

            except Exception as e:
                logger.warning(
                    "Backup attempt %s failed: %s",
                    attempt,
                    e,
                )

                error_text = str(e)
                access_error = any(
                    marker in error_text
                    for marker in (
                        "Invalid channel object",
                        "CHAT_ADMIN_REQUIRED",
                        "USER_NOT_PARTICIPANT",
                        "Could not find the input entity",
                    )
                )

                if access_error:
                    if await send_via_bot(
                        file_path,
                        caption,
                        chat_id,
                    ):
                        return True

            if attempt < retry:
                await asyncio.sleep(
                    min(RETRY_DELAY * (2 ** (attempt - 1)), 60)
                )

    return await send_via_bot(
        file_path,
        caption,
        chat_id,
        retry=MAX_RETRY,
    )


# ============================================================
# 15.7) BOT API TOPIC BACKUP (bot_topic_backup_patched)
import html as _html_std
html = _html_std
try:
    import aiohttp as _aiohttp_std
    aiohttp = _aiohttp_std
except Exception:
    aiohttp = None
# staging_all_files_patched

# safe_media_delete_patched
def _safe_delete_media(path) -> bool:
    """Only delete files inside 02_MEDIA/TEMP or 02_MEDIA/SAVED. Never 01_SESSIONS or 00_SYSTEM."""
    if not path:
        return False
    try:
        p = Path(path).resolve()
        media_root = MEDIA_DIR.resolve()
        sessions_root = SESSIONS_DIR.resolve()
        system_root = SYSTEM_DIR.resolve()
        temp_root = MEDIA_TEMP_DIR.resolve()
        saved_root = MEDIA_SAVED_DIR.resolve()
    except Exception:
        return False

    for protected in (sessions_root, system_root):
        try:
            p.relative_to(protected)
            logger.warning("Refusing to delete protected path: %s", p)
            return False
        except ValueError:
            pass

    allowed = False
    for sub in (temp_root, saved_root):
        try:
            p.relative_to(sub)
            allowed = True
            break
        except ValueError:
            pass

    if not allowed:
        logger.warning("Refusing to delete outside media temp/saved dirs: %s", p)
        return False

    if p.exists() and p.is_file():
        try:
            p.unlink()
            logger.info("Media temp file deleted: %s", p)
            return True
        except OSError as exc:
            logger.warning("Could not delete media file %s: %s", p, exc)
    return False


def _cleanup_media_temp_startup() -> int:
    removed = 0
    try:
        if MEDIA_TEMP_DIR.exists():
            for item in MEDIA_TEMP_DIR.iterdir():
                if item.is_file() and _safe_delete_media(item):
                    removed += 1
    except Exception as exc:
        logger.warning("cleanup media temp startup failed: %s", exc)
    return removed

try:
    _cleanup_media_temp_startup()
except Exception:
    pass


# ============================================================

_bot_forum_cache: dict = {}
_bot_topic_warned_groups: set = set()

def _norm_chat_id(value):
    s = str(value).strip()
    if s.lstrip("-").isdigit():
        try:
            return int(s)
        except Exception:
            return s
    return s

async def _bot_api(method: str, payload: dict) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json=payload) as resp:
            try:
                return await resp.json(content_type=None)
            except Exception:
                text = await resp.text()
                return {"ok": False, "description": f"HTTP {resp.status}: {text[:200]}"}

async def _bot_api_upload(method: str, payload: dict, file_field: str, file_path: str) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = aiohttp.FormData()
    for k, v in payload.items():
        if v is not None:
            data.add_field(k, str(v))
    filename = os.path.basename(file_path)
    with open(file_path, "rb") as fh:
        data.add_field(file_field, fh, filename=filename)
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=data) as resp:
                try:
                    return await resp.json(content_type=None)
                except Exception:
                    text = await resp.text()
                    return {"ok": False, "description": f"HTTP {resp.status}: {text[:200]}"}

async def _bot_is_forum(chat_id) -> bool:
    cid = _norm_chat_id(chat_id)
    key = str(cid)
    cached = _bot_forum_cache.get(key)
    if cached and time.monotonic() - cached["t"] < FORUM_CACHE_TTL:
        return cached["forum"]
    res = await _bot_api("getChat", {"chat_id": cid})
    if not res.get("ok"):
        logger.warning("Bot API getChat failed for %s: %s", cid, res.get("description"))
        return False
    result = res.get("result") or {}
    is_forum = bool(result.get("is_forum", False))
    _bot_forum_cache[key] = {"forum": is_forum, "t": time.monotonic()}
    if not is_forum and key not in _bot_topic_warned_groups:
        _bot_topic_warned_groups.add(key)
        kind = "a broadcast channel" if result.get("type") == "channel" else "a group with Topics off"
        logger.warning(
            "Backup destination is %s (bot check); per-chat topics are disabled, saves go to it directly.",
            kind,
        )
    return is_forum

async def _source_chat_info(client, chat_id, fallback_title: str = ""):
    if str(fallback_title or "").startswith("🔒") or str(chat_id) in _secret_chats_load():
        clean_name = str(fallback_title or f"Secret {chat_id}").replace("🔒 Secret: ", "").strip() or f"Secret {chat_id}"
        return "🔒", clean_name, "secret"
    emoji, kind, title = "💬", "chat", fallback_title or str(chat_id)
    try:
        from telethon.tl import types as tl_types
        ent = await client.get_entity(chat_id)
        me = await client.get_me()
        if isinstance(ent, tl_types.User):
            if getattr(ent, "id", None) == getattr(me, "id", None):
                emoji, kind, title = "💾", "saved", "Saved Messages"
            elif getattr(ent, "bot", False):
                emoji, kind = "🤖", "bot"
                first = getattr(ent, "first_name", "") or ""
                last = getattr(ent, "last_name", "") or ""
                title = (f"{first} {last}").strip() or getattr(ent, "username", None) or f"Bot {ent.id}"
            else:
                emoji, kind = "👤", "private"
                first = getattr(ent, "first_name", "") or ""
                last = getattr(ent, "last_name", "") or ""
                title = (f"{first} {last}").strip() or getattr(ent, "username", None) or f"User {ent.id}"
        elif isinstance(ent, tl_types.Chat):
            emoji, kind = "👥", "group"
            title = getattr(ent, "title", None) or f"Group {ent.id}"
        elif isinstance(ent, tl_types.Channel):
            if getattr(ent, "megagroup", False):
                emoji, kind = "👥", "group"
            else:
                emoji, kind = "📢", "channel"
            title = getattr(ent, "title", None) or f"Channel {ent.id}"
    except Exception as exc:
        logger.warning("Could not resolve source chat %s for topic title: %s", chat_id, exc)
    return emoji, title, kind

def _topic_title_for_bot(account_label: str, emoji: str, chat_title: str) -> str:
    title = f"{account_label} ‹ {emoji} {chat_title}"
    if len(title) > MAX_TOPIC_TITLE:
        title = title[: MAX_TOPIC_TITLE - 1] + "…"
    return title or "chat"

async def _get_or_create_topic_bot(forum_chat_id, session_name: str, chat_bare: int, title: str, meta_text: str):
    group_bare = _bare_chat_id(forum_chat_id)
    if group_bare is None:
        return None
    key = f"{session_name}:{chat_bare}"
    group_key = str(group_bare)
    store = topics_load()
    existing = store.get(group_key)
    if isinstance(existing, dict) and key in existing:
        topic_id = existing[key].get("topic_id")
        if topic_id:
            return int(topic_id)
    async with _topic_lock(f"{group_key}:{key}"):
        store = topics_load()
        group_map = store.setdefault(group_key, {})
        if key in group_map and group_map[key].get("topic_id"):
            return int(group_map[key]["topic_id"])
        res = await _bot_api("createForumTopic", {"chat_id": _norm_chat_id(forum_chat_id), "name": title[:128]})
        if not res.get("ok"):
            logger.error("Bot API createForumTopic failed for %s: %s", key, res.get("description"))
            return None
        topic_id = int((res.get("result") or {}).get("message_thread_id") or 0)
        if topic_id <= 0:
            logger.error("Bot API createForumTopic returned no message_thread_id for %s", key)
            return None
        if meta_text:
            msg_res = await _bot_api("sendMessage", {
                "chat_id": _norm_chat_id(forum_chat_id),
                "message_thread_id": topic_id,
                "text": meta_text[:4096],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
            if msg_res.get("ok"):
                msg_id = (msg_res.get("result") or {}).get("message_id")
                if msg_id:
                    await _bot_api("pinChatMessage", {
                        "chat_id": _norm_chat_id(forum_chat_id),
                        "message_id": msg_id,
                        "disable_notification": True,
                    })
            else:
                logger.warning("Bot API sendMessage (topic meta) failed for %s: %s", key, msg_res.get("description"))
        group_map[key] = {
            "topic_id": topic_id,
            "title": title[:64],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        topics_save()
        logger.info("Backup topic created (bot API) for %s: topic_id=%s", key, topic_id)
        return topic_id

async def _bot_send_document_to_topic(forum_chat_id, topic_id: int, file_path: str, caption: str):
    payload = {
        "chat_id": _norm_chat_id(forum_chat_id),
        "message_thread_id": int(topic_id),
        "caption": (caption or "")[:1024],
    }
    res = await _bot_api_upload("sendDocument", payload, "document", file_path)
    if res.get("ok"):
        return True, ""
    return False, str(res.get("description") or "")

async def _send_large_via_staging(client, forum_chat_id, topic_id: int, file_path: str, caption: str):
    staging_raw = os.getenv("TELEGRAM_STAGING_CHANNEL", "").strip()
    if not staging_raw:
        logger.error("TELEGRAM_STAGING_CHANNEL is not set; cannot send file larger than 50MB via Bot API.")
        return False
    staging_id = _norm_chat_id(staging_raw)
    try:
        staging_entity = await client.get_entity(staging_id)
    except Exception as exc:
        staging_entity = None
        wanted_id = _bare_chat_id(staging_raw)
        if wanted_id is not None:
            try:
                async for dialog in client.iter_dialogs():
                    candidate = getattr(dialog, "entity", None)
                    if candidate is not None and _bare_chat_id(getattr(candidate, "id", None)) == wanted_id:
                        staging_entity = candidate
                        logger.info(
                            "Resolved staging channel from dialogs: input=%s entity_id=%s title=%r.",
                            staging_raw, getattr(candidate, "id", None), getattr(candidate, "title", None)
                        )
                        break
            except Exception:
                logger.exception("Could not search dialogs for staging channel %s.", staging_raw)
        if staging_entity is None:
            logger.error(
                "Could not resolve TELEGRAM_STAGING_CHANNEL %s with the user session: %s. "
                "Check that this Telethon account is a member of that channel.",
                staging_raw, exc
            )
            return False
    try:
        msg = await client.send_file(
            staging_entity,
            file_path,
            caption=(caption or "")[:1024],
            force_document=True,
        )
    except Exception as exc:
        logger.error("User session could not upload large file to staging channel: %s", exc)
        return False
    staging_msg_id = getattr(msg, "id", None)
    if not staging_msg_id:
        logger.error("Staging upload returned no message id.")
        return False
    try:
        copy_res = await _bot_api("copyMessage", {
            "chat_id": _norm_chat_id(forum_chat_id),
            "message_thread_id": int(topic_id),
            "from_chat_id": staging_id,
            "message_id": int(staging_msg_id),
        })
        if not copy_res.get("ok"):
            logger.error("Bot API copyMessage from staging failed: %s", copy_res.get("description"))
            return False
        return True
    finally:
        try:
            await client.delete_messages(staging_entity, [staging_msg_id])
        except Exception:
            pass

async def _send_to_backup_via_bot_topic(client, session_name: str, chat_id, file_path: str, caption: str, chat_title_hint: str = "") -> bool:
    if not TOPICS_ENABLED:
        return False
    forum_raw = get_configured_backup_channel()
    if not forum_raw:
        return False
    forum_chat_id = _norm_chat_id(forum_raw)
    if not await _bot_is_forum(forum_chat_id):
        return False
    emoji, chat_title, kind = await _source_chat_info(client, chat_id, chat_title_hint)
    try:
        account_info = await _account_topic_info(client, session_name)
        account_label = account_info.get("label") or session_name
        account_name = account_info.get("name", "")
        account_phone = account_info.get("phone", "")
    except Exception:
        account_label = session_name
        account_name = ""
        account_phone = ""
    chat_bare = _bare_chat_id(chat_id)
    if chat_bare is None:
        return False
    title = _topic_title_for_bot(account_label, emoji, chat_title)
    meta_text = (
        "<b>📌 مشخصات تاپیک بکاپ</b>\n\n"
        f"<b>حساب:</b> {html.escape(str(account_name))} ({html.escape(str(account_phone))})\n"
        f"<b>چت:</b> {html.escape(str(chat_title))} — <code>{html.escape(str(kind))}</code>\n"
        f"<b>شناسه چت:</b> <code>{html.escape(str(chat_id))}</code>\n"
        f"<b>زمان ایجاد:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
    )
    topic_id = await _get_or_create_topic_bot(forum_chat_id, session_name, chat_bare, title, meta_text)
    if topic_id is None:
        return False
    staging_raw = os.getenv("TELEGRAM_STAGING_CHANNEL", "").strip()
    if staging_raw:
        ok = await _send_large_via_staging(client, forum_chat_id, topic_id, file_path, caption)
        if ok:
            logger.info("File routed via staging channel to topic %s (%s:%s)", topic_id, session_name, chat_bare)
            return True
        logger.warning("Staging channel route failed for %s:%s; falling back to direct Bot API if small enough.", session_name, chat_bare)

    size = os.path.getsize(file_path)
    if size <= 50 * 1024 * 1024:
        ok, desc = await _bot_send_document_to_topic(forum_chat_id, topic_id, file_path, caption)
        if ok:
            return True
        if "thread" in desc.lower() or "topic" in desc.lower():
            group_bare = _bare_chat_id(forum_chat_id)
            if group_bare is not None:
                store = topics_load()
                gmap = store.get(str(group_bare))
                if isinstance(gmap, dict):
                    gmap.pop(f"{session_name}:{chat_bare}", None)
                    topics_save()
            topic_id = await _get_or_create_topic_bot(forum_chat_id, session_name, chat_bare, title, meta_text)
            if topic_id is None:
                return False
            ok, desc = await _bot_send_document_to_topic(forum_chat_id, topic_id, file_path, caption)
            if ok:
                return True
        logger.error("Bot API topic send failed for %s:%s: %s", session_name, chat_bare, desc)
        return False
    else:
        logger.error("File >50MB and staging channel route failed for %s:%s", session_name, chat_bare)
        return False

async def send_session_backup_via_bot_topic(client, session_name: str, file_path: str, caption: str) -> bool:
    if not TOPICS_ENABLED:
        return False
    forum_raw = get_configured_backup_channel()
    if not forum_raw:
        return False
    forum_chat_id = _norm_chat_id(forum_raw)
    if not await _bot_is_forum(forum_chat_id):
        return False
    title = "🔑 سشن‌ها"
    meta_text = (
        "<b>📌 مشخصات تاپیک سشن‌ها</b>\n\n"
        "این تاپیک برای بکاپ فایل‌های سشن ساخته شده است.\n"
        f"<b>زمان ایجاد:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
    )
    topic_id = await _get_or_create_topic_bot(forum_chat_id, "sessions", 0, title, meta_text)
    if topic_id is None:
        return False
    staging_raw = os.getenv("TELEGRAM_STAGING_CHANNEL", "").strip()
    if staging_raw:
        ok = await _send_large_via_staging(client, forum_chat_id, topic_id, file_path, caption)
        if ok:
            return True
    size = os.path.getsize(file_path)
    if size <= 50 * 1024 * 1024:
        ok, desc = await _bot_send_document_to_topic(forum_chat_id, topic_id, file_path, caption)
        return bool(ok)
    return False

# ============================================================
# 14) GENERAL HELPERS
# ============================================================

def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")

async def async_input(prompt: str) -> str:
    return await asyncio.to_thread(input, prompt)

def create_progress_callback():
    last_percent = [-1]

    def callback(current, total):
        if total > 0:
            pct = int((current / total) * 100)

            if pct % 10 == 0 and pct != last_percent[0]:
                logger.info("Progress: %s%%", pct)
                last_percent[0] = pct

    return callback

def sanitize_display_name(value: str) -> str:
    return (
        value.replace(" ", "_")
        .replace(".", "")
        .replace(",", "")
        .replace("\n", "_")
        .replace("\r", "_")
    )

# ============================================================
# 15) HISTORY COMPATIBILITY
# ============================================================

def log_file_history(entry: dict):
    try:
        history_store.add(entry)
    except Exception:
        logger.exception("Failed to write history")

# ============================================================
# 15.5) EXTRA FEATURES (v2, per user)
#   1. custom trigger commands, besides "عجب" (save media / send text)
#   2. on/off switch for deleting the command message of "عجب"
#   3. auto-save of new media in chosen chats (by @username or numeric UID)
#   4. save media by message link or link range (channels, groups, stories)
#   5. admin gate: show the feature to every user, or hide it
#
# Every user has their own settings, and they apply to the account that user
# logged in with. Defaults keep the original behaviour: "عجب" still deletes its
# message, and there are no custom commands and no watched chats.
#
# Everything is stored in 00_SYSTEM/extra_features.json, next to the other
# configuration files, so it follows the same backup and restore path.
# ============================================================

import copy as _copy
import html as _html

EXTRA_FILE = SYSTEM_DIR / "extra_features.json"
EXTRA_SCHEMA_VERSION = 2

RESERVED_TRIGGERS = ("عجب", ".history")
EXTRA_ACTIONS = {
    "save": "ذخیره مدیا (مثل عجب)",
    "text": "ارسال متن",
}
SCOPE_LABELS = {
    "all": "هر دو (ورودی و خروجی)",
    "in": "فقط دریافتی (از طرف مقابل)",
    "out": "فقط ارسالی (از خودم)",
}
DEST_LABELS = {
    "saved": "💾 Saved Messages",
    "bot": "🤖 ربات",
    "channel": "📢 کانال خصوصی",
}
MEDIA_TYPE_KEYS = ("photo", "video", "video_note", "gif", "sticker", "document", "voice", "audio")
MEDIA_TYPE_LABELS = {
    "photo": "عکس",
    "video": "ویدیو",
    "video_note": "ویدیو مسیج",
    "gif": "گیف",
    "sticker": "استیکر",
    "document": "فایل",
    "voice": "ویس",
    "audio": "صدا",
}

MAX_TRIGGER_LEN = 64
MAX_REPLY_TEXT_LEN = 2000
MAX_COMMANDS_PER_USER = 30
MAX_CHATS_PER_USER = 30
MAX_LINK_MESSAGES = 100          # messages saved per link request
MAX_LINK_TOKENS = 20             # links accepted in one message
LINK_ITEM_DELAY = 1.5            # seconds between saved messages (FloodWait protection)
FLOOD_MAX_WAIT = 90              # longest FloodWait we are willing to sleep through
PROMPT_TTL = 600                 # seconds an input prompt stays open
OWNER_CACHE_TTL = 30
AUTO_SAVED_MEMORY = 5000         # saved-message keys kept for de-duplication
_BIG_CHANNEL_OFFSET = 1_000_000_000_000   # Telethon: channel/supergroup id = -(10**12 + id)
_RESERVED_FOLDED = frozenset(t.casefold() for t in RESERVED_TRIGGERS)
_LOGIN_TEXT_STEPS = ("phone_code", "phone_password", "qr_password")

EXTRA_ERROR_TEXT = {
    "empty": "متن دستور خالی است.",
    "too_long": "دستور باید تک‌خطی و کمتر از ۶۴ کاراکتر باشد.",
    "reserved": "این دستور رزرو شده است (عجب و .history).",
    "exists": "این دستور از قبل وجود دارد.",
    "bad_action": "نوع دستور نامعتبر است.",
    "empty_text": "متن پاسخ خالی است.",
    "text_too_long": "متن پاسخ خیلی طولانی است.",
    "limit": f"حداکثر {MAX_COMMANDS_PER_USER} دستور می‌توانی داشته باشی.",
}
CHAT_ERROR_TEXT = {
    "invalid": "یوزرنیم یا UID معتبر نیست. مثال: <code>@username</code> یا <code>123456789</code>",
    "exists": "این چت از قبل ثبت شده است.",
    "limit": f"حداکثر {MAX_CHATS_PER_USER} چت می‌توانی اضافه کنی.",
    "bot": "این چت مربوط به خود ربات است و ذخیره خودکارش حلقه می‌سازد؛ مجاز نیست.",
    "no_client": (
        "حساب تو فعلاً متصل نیست، برای همین یوزرنیم را نمی‌توانم پیدا کنم. "
        "UID عددی را بفرست یا بعد از روشن شدن سرویس دوباره امتحان کن."
    ),
    "not_found": "این یوزرنیم پیدا نشد. اگر یوزرنیم ندارد، UID عددی را بفرست.",
}

CHAT_PROMPT_TEXT = (
    "✍️ <b>افزودن چت برای ذخیره خودکار</b>\n\n"
    "یکی از این‌ها را بفرست:\n"
    "• یوزرنیم: <code>@username</code> یا لینک <code>t.me/username</code>\n"
    "• اگر یوزرنیم ندارد: UID عددی\n\n"
    "📖 <b>چطور یوزرنیم یا UID را پیدا کنم؟</b>\n"
    "👤 <b>شخص:</b> پروفایلش را باز کن؛ اگر «Username» دارد همان را بفرست. "
    "اگر ندارد، یکی از پیام‌هایش را برای یک ربات نمایش آی‌دی "
    "(مثل @userinfobot) فوروارد کن تا UID عددی‌اش را بدهد.\n"
    "📣 <b>کانال یا گروه عمومی:</b> یوزرنیمش در اطلاعات چت است "
    "(لینکش شبیه <code>t.me/name</code> است).\n"
    "🔒 <b>کانال یا گروه خصوصی:</b> روی یک پیامش «Copy Link» بزن. "
    "اگر لینک شبیه <code>t.me/c/1234567890/55</code> بود، UID می‌شود "
    "<code>-1001234567890</code> (یعنی -100 به‌اضافه‌ی عدد وسط لینک).\n\n"
    "✅ مدیاهای جدید این چت ذخیره می‌شوند."
)
CMD_PROMPT_TEXT = (
    "✍️ <b>افزودن دستور</b>\n\n"
    "متن دستور را بفرست. مثال: <code>سلام</code>\n"
    "دستورهای رزرو: عجب و .history"
)
LINK_PROMPT_TEXT = (
    "🔗 <b>ذخیره با لینک</b>\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "برای مدیاهایی که نمی‌شود رویشان «عجب» ریپلای کرد (کانال، گروه، استوری) "
    "لینک پیام را بفرست.\n\n"
    "📌 <b>فرمت‌ها</b> (هر لینک در یک خط یا جدا با فاصله):\n"
    "• یک پیام: <code>https://t.me/c/1234567890/100</code>\n"
    "• بازه: <code>https://t.me/c/1234567890/100-120</code>\n"
    "• کانال یا گروه عمومی: <code>https://t.me/channelname/15</code>\n"
    "• استوری: <code>https://t.me/username/s/3</code>\n\n"
    f"⚠️ حساب تو باید عضو آن چت باشد. حداکثر {MAX_LINK_MESSAGES} پیام در هر درخواست.\n"
    "مسیر ذخیره همان «عجب» است؛ مقصد کپی شخصی طبق تنظیم «ذخیره خودکار چت‌ها» است."
)


# ---------- storage ----------

_extra_cache: Optional[dict] = None
_auto_saved_keys: set = set()
_prompt_state: Dict[int, dict] = {}
_link_jobs: Dict[int, "asyncio.Task"] = {}
_link_semaphore = asyncio.Semaphore(2)
_owner_cache: dict = {"t": 0.0, "map": {}}
_extra_remote_bot = None          # aiogram Bot of the remote panel, set by register_extra_ui()


def _default_user() -> dict:
    return {
        "auto_delete_command": True,
        "commands": [],
        "auto_save": {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""},
    }


def _bare_chat_id(value) -> Optional[int]:
    """Turn 123, -123 and -100123 style ids into one comparable number.

    Telethon reports channels and supergroups as -(10**12 + id), while users and
    basic groups are plain numbers and people usually copy the plain id. Comparing
    the bare number makes all of these forms match.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number == 0:
        return None
    if number <= -_BIG_CHANNEL_OFFSET:
        return -number - _BIG_CHANNEL_OFFSET
    return abs(number)


def _normalize_user(item: dict) -> dict:
    user = _default_user()
    user["auto_delete_command"] = bool(item.get("auto_delete_command", True))

    commands = item.get("commands")
    if isinstance(commands, list):
        seen = set()
        for cmd in commands:
            if not isinstance(cmd, dict):
                continue
            trigger = str(cmd.get("trigger", "")).strip()
            cmd_id = str(cmd.get("id", "")).strip()
            action = cmd.get("action")
            folded = trigger.casefold()
            if not trigger or not cmd_id or action not in EXTRA_ACTIONS:
                continue
            if folded in _RESERVED_FOLDED or folded in seen:
                continue
            seen.add(folded)
            user["commands"].append({
                "id": cmd_id,
                "trigger": trigger,
                "action": action,
                "text": str(cmd.get("text", ""))[:MAX_REPLY_TEXT_LEN],
            })
            if len(user["commands"]) >= MAX_COMMANDS_PER_USER:
                break

    auto = item.get("auto_save")
    if isinstance(auto, dict):
        chats = auto.get("chats")
        if isinstance(chats, list):
            seen_ids = set()
            for chat in chats:
                if not isinstance(chat, dict):
                    continue
                bare = _bare_chat_id(chat.get("id"))
                if bare is None or bare in seen_ids:
                    continue
                seen_ids.add(bare)
                media_raw = chat.get("media")
                media_list = [m for m in media_raw if m in MEDIA_TYPE_KEYS] if isinstance(media_raw, list) else list(MEDIA_TYPE_KEYS)
                user["auto_save"]["chats"].append({
                    "id": bare,
                    "label": str(chat.get("label") or bare)[:64],
                    "added_at": str(chat.get("added_at") or ""),
                    "media": media_list,
                })
                if len(user["auto_save"]["chats"]) >= MAX_CHATS_PER_USER:
                    break
        if auto.get("destination") in DEST_LABELS:
            user["auto_save"]["destination"] = auto["destination"]
        if auto.get("scope") in SCOPE_LABELS:
            user["auto_save"]["scope"] = auto["scope"]
        user["auto_save"]["destination_channel"] = str(auto.get("destination_channel") or "")[:128]
    return user


def _migrate_v1(raw: dict) -> dict:
    """The first version stored one global block. It becomes the settings of every admin."""
    legacy_chats = []
    for item in raw.get("auto_save_chats") or []:
        if isinstance(item, dict) and _bare_chat_id(item.get("uid")) is not None:
            legacy_chats.append({
                "id": item.get("uid"),
                "label": str(item.get("uid")),
                "added_at": item.get("added_at") or "",
            })
    return _normalize_user({
        "auto_delete_command": raw.get("auto_delete_command", True),
        "commands": raw.get("commands") if isinstance(raw.get("commands"), list) else [],
        "auto_save": {"chats": legacy_chats},
    })


def extra_load() -> dict:
    global _extra_cache
    if _extra_cache is not None:
        return _extra_cache
    raw = ConfigManager.load(EXTRA_FILE, {})
    state = {"version": EXTRA_SCHEMA_VERSION, "feature_enabled": True, "users": {}}
    migrated = False
    if raw.get("version") == EXTRA_SCHEMA_VERSION:
        state["feature_enabled"] = bool(raw.get("feature_enabled", True))
        users = raw.get("users")
        if isinstance(users, dict):
            for key, item in users.items():
                try:
                    uid = int(key)
                except (TypeError, ValueError):
                    continue
                if isinstance(item, dict):
                    state["users"][str(uid)] = _normalize_user(item)
    elif any(key in raw for key in ("commands", "auto_save_chats", "auto_delete_command")):
        legacy = _migrate_v1(raw)
        for admin_id in sorted(REMOTE_ADMIN_IDS):
            state["users"][str(admin_id)] = _copy.deepcopy(legacy)
        migrated = bool(state["users"])
        logger.info("Extra features: migrated the old global settings to %s admin(s).", len(state["users"]))
    _extra_cache = state
    if migrated:
        extra_save()
    return state


def extra_save() -> bool:
    return ConfigManager.save(EXTRA_FILE, extra_load())


def extra_user_get(user_id) -> dict:
    """Read-only view of a user's settings (defaults when the user has none yet)."""
    item = extra_load()["users"].get(str(int(user_id)))
    return item if item is not None else _default_user()


def extra_user_edit(user_id) -> dict:
    """Settings of a user, created on first use. Call extra_save() after changing."""
    key = str(int(user_id))
    users = extra_load()["users"]
    if key not in users:
        users[key] = _default_user()
    return users[key]


# ---------- admin gate and ownership ----------

def extra_feature_enabled() -> bool:
    return bool(extra_load().get("feature_enabled", True))


def extra_set_feature_enabled(enabled: bool) -> bool:
    extra_load()["feature_enabled"] = bool(enabled)
    return extra_save()


def extra_allowed(user_id) -> bool:
    """Admins always may use the features. Everybody else only while the gate is on."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    return uid in REMOTE_ADMIN_IDS or extra_feature_enabled()


# user_media_channel_patched
# admin_asdest_patched
ADMIN_AUTO_SAVE_FILE = SYSTEM_DIR / "admin_auto_save.json"

def admin_auto_save_load() -> dict:
    try:
        if ADMIN_AUTO_SAVE_FILE.exists():
            data = json.loads(ADMIN_AUTO_SAVE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}

def admin_auto_save_save(data: dict) -> None:
    try:
        ADMIN_AUTO_SAVE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ADMIN_AUTO_SAVE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, ADMIN_AUTO_SAVE_FILE)
    except Exception as exc:
        logger.warning("admin_auto_save_save failed: %s", exc)

def admin_auto_save_get(session_name: str):
    item = admin_auto_save_load().get(str(session_name))
    return item if isinstance(item, dict) else None

def admin_auto_save_set(session_name: str, destination, channel: str = "") -> None:
    data = admin_auto_save_load()
    if destination is None:
        data.pop(str(session_name), None)
    else:
        existing = data.get(str(session_name))
        if not isinstance(existing, dict):
            existing = {}
        existing["destination"] = destination
        existing["channel"] = str(channel or "")[:128]
        existing.setdefault("apply", True)
        data[str(session_name)] = existing
    admin_auto_save_save(data)

def admin_auto_save_set_apply(session_name: str, apply: bool) -> None:
    data = admin_auto_save_load()
    item = data.get(str(session_name))
    if not isinstance(item, dict):
        item = {"destination": "saved", "channel": ""}
    item["apply"] = bool(apply)
    data[str(session_name)] = item
    admin_auto_save_save(data)


# help_text_clean_v3_patched
# gif_sticker_filter_patched
# forward_auto_add_patched
import re as _fwd_re

CHAT_ERROR_TEXT.update({
    "hidden": "این پیام ناشناس فوروارد شده و شناسه‌اش قابل خواندن نیست. پیام دیگری فوروارد کن یا UID/@username بفرست.",
    "invalid": "ورودی نامعتبر. یک پیام از چت موردنظر را فوروارد کن، یا @username / لینک t.me/c/... / UID بفرست.",
    "not_found": "چت پیدا نشد. ساده‌ترین راه: یک پیام از آن چت را به ربات فوروارد کن.",
})

CHAT_PROMPT_TEXT = (
    "📥 <b>افزودن چت برای ذخیره خودکار</b>\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "<b>ساده‌ترین راه:</b> یک پیام (متن یا مدیا) از چت موردنظر را به همین‌جا <b>فوروارد</b> کن تا خودکار شناسایی شود.\n\n"
    "یا یکی از این‌ها را بفرست:\n"
    "• یوزرنیم: <code>@username</code> یا لینک <code>t.me/username</code>\n"
    "• UID عددی\n"
    "• لینک پیام خصوصی: <code>t.me/c/1234567890/55</code>\n\n"
    "ℹ️ اگر فوروارد ناشناس (Hidden) باشد، باید UID یا یوزرنیم بفرستی."
)

_CHANNEL_PRIVATE_LINK_RE = _fwd_re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/c/(\d+)(?:/\d+)?/?$",
    _fwd_re.IGNORECASE,
)

def extra_parse_chat_ref(raw: str):
    text = (raw or "").strip()
    if not text:
        return None
    m = _CHANNEL_PRIVATE_LINK_RE.match(text)
    if m:
        cid = int(m.group(1))
        return ("id", -1000000000000 - cid)
    if _fwd_re.fullmatch(r"-?\d{1,20}", text):
        return ("id", int(text)) if _bare_chat_id(text) is not None else None
    link = _CHAT_LINK_RE.match(text)
    if link:
        return ("username", link.group(1))
    name = text[1:] if text.startswith("@") else text
    if _USERNAME_RE.match(name):
        return ("username", name)
    return None

async def _resolve_username_entity(user_id, username: str):
    session = extra_session_of_user(user_id)
    clients = []
    if session:
        c = client_manager.get(session)
        if c is not None:
            clients.append(c)
    for _name, _cli in list(client_manager.clients.items()):
        if _cli not in clients:
            clients.append(_cli)
    for cli in clients:
        try:
            return await cli.get_entity(username)
        except Exception:
            try:
                return await cli.get_entity("@" + username.lstrip("@"))
            except Exception:
                continue
    try:
        res = await _bot_api("getChat", {"chat_id": "@" + username.lstrip("@")})
        if res.get("ok"):
            result = res.get("result") or {}
            cid = result.get("id")
            if cid is not None:
                class _E:
                    pass
                e = _E()
                e.id = cid
                e.title = result.get("title") or result.get("username") or username
                e.username = result.get("username")
                return e
    except Exception:
        pass
    return None

async def extra_add_forwarded_chat(user_id, cid, title: str = ""):
    bare = _bare_chat_id(cid)
    if bare is None:
        return "invalid", ""
    if bare in _extra_bot_ids():
        return "bot", ""
    auto = extra_user_get(user_id)["auto_save"]
    if len(auto["chats"]) >= MAX_CHATS_PER_USER:
        return "limit", ""
    if any(_bare_chat_id(chat["id"]) == bare for chat in auto["chats"]):
        return "exists", str(title or bare)
    label = (str(title or cid)).strip()[:64]
    extra_user_edit(user_id)["auto_save"]["chats"].append({
        "id": bare,
        "media": list(MEDIA_TYPE_KEYS),
        "label": label,
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    extra_save()
    return "ok", label

def _extract_forwarded_chat_aiogram(message):
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None)
        if chat is not None:
            cid = getattr(chat, "id", None)
            if cid is not None:
                title = getattr(chat, "title", None) or getattr(chat, "username", None) or ""
                return int(cid), str(title)
        sender_chat = getattr(origin, "sender_chat", None)
        if sender_chat is not None:
            cid = getattr(sender_chat, "id", None)
            if cid is not None:
                title = getattr(sender_chat, "title", None) or getattr(sender_chat, "username", None) or ""
                return int(cid), str(title)
        user = getattr(origin, "sender_user", None)
        if user is not None:
            cid = getattr(user, "id", None)
            if cid is not None:
                first = getattr(user, "first_name", "") or ""
                last = getattr(user, "last_name", "") or ""
                title = f"{first} {last}".strip() or getattr(user, "username", None) or ""
                return int(cid), str(title)
        if getattr(origin, "sender_user_name", None):
            return None, "hidden"
    fwd_chat = getattr(message, "forward_from_chat", None)
    if fwd_chat is not None:
        cid = getattr(fwd_chat, "id", None)
        if cid is not None:
            title = getattr(fwd_chat, "title", None) or getattr(fwd_chat, "username", None) or ""
            return int(cid), str(title)
    fwd_user = getattr(message, "forward_from", None)
    if fwd_user is not None:
        cid = getattr(fwd_user, "id", None)
        if cid is not None:
            first = getattr(fwd_user, "first_name", "") or ""
            last = getattr(fwd_user, "last_name", "") or ""
            title = f"{first} {last}".strip() or getattr(fwd_user, "username", None) or ""
            return int(cid), str(title)
    if getattr(message, "forward_sender_name", None):
        return None, "hidden"
    return None

async def extra_add_chat(user_id, raw: str):
    ref = extra_parse_chat_ref(raw)
    if ref is None:
        return "invalid", ""
    auto = extra_user_get(user_id)["auto_save"]
    if len(auto["chats"]) >= MAX_CHATS_PER_USER:
        return "limit", ""
    kind, value = ref
    if kind == "id":
        bare = _bare_chat_id(value)
        if bare is None:
            return "invalid", ""
        label = str(value)
    else:
        entity = await _resolve_username_entity(user_id, value)
        if entity is None:
            return "not_found", ""
        bare = _bare_chat_id(getattr(entity, "id", None))
        if bare is None:
            return "not_found", ""
        label = getattr(entity, "title", None) or getattr(entity, "username", None) or f"@{value}"
    if bare in _extra_bot_ids():
        return "bot", ""
    if any(_bare_chat_id(chat["id"]) == bare for chat in auto["chats"]):
        return "exists", str(label)
    label = str(label).strip()[:64]
    extra_user_edit(user_id)["auto_save"]["chats"].append({
        "id": bare,
        "media": list(MEDIA_TYPE_KEYS),
        "label": label,
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    extra_save()
    return "ok", label


# extra_save_target_log_patched

def _chat_add_contact_keyboard():
    from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="👤 اشتراک‌گذاری کاربر", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def extra_gate_button_label() -> str:
    return "ذخیره و دستورها (همه): " + ("روشن ✅" if extra_feature_enabled() else "خاموش ⛔")


def extra_owner_of(session_name: str) -> Optional[int]:
    """Telegram user id of the person who logged in this session (None for legacy sessions)."""
    now = time.monotonic()
    cache = _owner_cache
    if now - cache["t"] > OWNER_CACHE_TTL or session_name not in cache["map"]:
        mapping: Dict[str, Optional[int]] = {}
        for name, info in load_accounts().items():
            owner = info.get("owner_chat_id") if isinstance(info, dict) else None
            try:
                mapping[name] = int(owner) if owner is not None else None
            except (TypeError, ValueError):
                mapping[name] = None
        mapping.setdefault(session_name, None)
        cache["map"], cache["t"] = mapping, now
    return cache["map"].get(session_name)


def extra_session_of_user(user_id) -> Optional[str]:
    try:
        target = int(user_id)
    except (TypeError, ValueError):
        return None
    for name, info in load_accounts().items():
        if not isinstance(info, dict) or info.get("logged_out"):
            continue
        try:
            if int(info.get("owner_chat_id")) == target:
                return name
        except (TypeError, ValueError):
            continue
    return None


def extra_settings_for_session(session_name: str) -> Optional[dict]:
    """Settings that apply to this account, or None for the original behaviour
    (legacy session without an owner, or the feature is switched off for this user)."""
    owner = extra_owner_of(session_name)
    if owner is None or not extra_allowed(owner):
        return None
    return extra_user_get(owner)


# ---------- 1) on/off switch for deleting the "عجب" command message ----------

def extra_auto_delete_enabled(session_name: str) -> bool:
    settings = extra_settings_for_session(session_name)
    return True if settings is None else bool(settings.get("auto_delete_command", True))


def extra_set_auto_delete(user_id, enabled: bool) -> bool:
    extra_user_edit(user_id)["auto_delete_command"] = bool(enabled)
    return extra_save()


async def extra_delete_command(event, session_name: str) -> None:
    """Replacement for `await event.delete()` inside the عجب handler."""
    if extra_auto_delete_enabled(session_name):
        await event.delete()


# ---------- 2) custom trigger commands ----------

def extra_find_command(user_id, text: str) -> Optional[dict]:
    needle = (text or "").strip().casefold()
    if not needle or needle in _RESERVED_FOLDED:
        return None
    for cmd in extra_user_get(user_id)["commands"]:
        if str(cmd.get("trigger", "")).strip().casefold() == needle:
            return cmd
    return None


def extra_validate_trigger(user_id, raw: str) -> Optional[str]:
    """None when the trigger is usable, otherwise an EXTRA_ERROR_TEXT key."""
    trigger = (raw or "").strip()
    if not trigger:
        return "empty"
    if len(trigger) > MAX_TRIGGER_LEN or "\n" in trigger:
        return "too_long"
    if trigger.casefold() in _RESERVED_FOLDED:
        return "reserved"
    if extra_find_command(user_id, trigger) is not None:
        return "exists"
    if len(extra_user_get(user_id)["commands"]) >= MAX_COMMANDS_PER_USER:
        return "limit"
    return None


def extra_add_command(user_id, trigger: str, action: str, reply_text: str = "") -> Optional[str]:
    """None on success, otherwise an EXTRA_ERROR_TEXT key."""
    error = extra_validate_trigger(user_id, trigger)
    if error:
        return error
    if action not in EXTRA_ACTIONS:
        return "bad_action"
    reply_text = (reply_text or "").strip()
    if action == "text":
        if not reply_text:
            return "empty_text"
        if len(reply_text) > MAX_REPLY_TEXT_LEN:
            return "text_too_long"
    else:
        reply_text = ""
    commands = extra_user_edit(user_id)["commands"]
    cmd_id = f"c{int(time.time() * 1000)}"
    while any(c.get("id") == cmd_id for c in commands):
        cmd_id += "x"
    commands.append({"id": cmd_id, "trigger": trigger.strip(), "action": action, "text": reply_text})
    extra_save()
    return None


def extra_remove_command(user_id, cmd_id: str) -> bool:
    commands = extra_user_edit(user_id)["commands"]
    before = len(commands)
    commands[:] = [c for c in commands if c.get("id") != cmd_id]
    if len(commands) != before:
        extra_save()
        return True
    return False


def register_extra_handlers(client, session_name: str, save_media_handler) -> None:
    """Called once per account from setup_bot_handlers().

    save_media_handler is the existing عجب handler. Custom commands with the
    'save' action reuse it, so they behave exactly like عجب.
    """

    @client.on(events.NewMessage(outgoing=True))
    async def extra_command_handler(event):
        owner = extra_owner_of(session_name)
        if owner is None or not extra_allowed(owner):
            return
        cmd = extra_find_command(owner, event.raw_text or "")
        if cmd is None:
            return
        if cmd.get("action") == "save":
            await save_media_handler(event)
        elif cmd.get("action") == "text":
            try:
                await event.edit(str(cmd.get("text", "")))
            except Exception:
                logger.exception("Custom text command failed for %s", session_name)

    @client.on(events.NewMessage())
    async def extra_auto_save_handler(event):
        await extra_auto_save(client, event, session_name)


# ---------- shared save pipeline (same path as عجب) ----------

# video_note_filter_patched
def extra_media_type(message) -> str:
    if getattr(message, "sticker", None):
        return "sticker"
    if getattr(message, "gif", None):
        return "gif"
    if getattr(message, "video_note", None):
        return "video_note"
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video", None):
        return "video"
    if getattr(message, "voice", None):
        return "voice"
    if getattr(message, "audio", None):
        return "audio"
    return "document"


def extra_sender_info(entity) -> dict:
    first = getattr(entity, "first_name", "") or ""
    last = getattr(entity, "last_name", "") or ""
    name = f"{first} {last}".strip() or getattr(entity, "title", "") or "Unknown"
    username = getattr(entity, "username", None)
    return {
        "name": name,
        "username": f"@{username}" if username else "No username",
        "phone": getattr(entity, "phone", None) or "Unknown",
    }


# admin_channel_bot_delivery_patched
def _normalize_bot_channel_target(channel: str):
    ch = str(channel or "").strip()
    if not ch:
        return None
    if ch.lstrip("-").isdigit():
        try:
            return int(ch)
        except ValueError:
            return ch
    return ch if ch.startswith("@") else f"@{ch}"


async def extra_send_admin_channel_via_bot(channel: str, file_path: str, caption: str) -> bool:
    """Send admin-overridden private channel copy directly via the bot (no user membership needed)."""
    target = _normalize_bot_channel_target(channel)
    if target is None:
        return False
    if _extra_remote_bot is not None:
        try:
            from aiogram.types import FSInputFile
            await _extra_remote_bot.send_document(
                chat_id=target,
                document=FSInputFile(file_path),
                caption=(caption or "")[:1024],
                parse_mode=None,
            )
            return True
        except Exception as exc:
            logger.warning("Admin channel delivery via remote bot failed (%s); trying Bot API fallback.", exc)
    if BOT_TOKEN:
        try:
            res = await _bot_api_upload(
                "sendDocument",
                {"chat_id": target, "caption": (caption or "")[:1024]},
                "document",
                file_path,
            )
            if res.get("ok"):
                return True
            logger.warning("Admin channel delivery via Bot API failed: %s", res.get("description"))
        except Exception as exc:
            logger.warning("Admin channel Bot API exception: %s", exc)
    return False


async def extra_send_personal_copy(client, owner_id, destination: str, file_path: str, caption: str, channel: str = "") -> None:
    """Personal copy: Saved Messages, remote bot, or a selected private channel."""
    if destination == "bot" and _extra_remote_bot is not None and owner_id is not None:
        try:
            from aiogram.types import FSInputFile
            await _extra_remote_bot.send_document(
                chat_id=int(owner_id),
                document=FSInputFile(file_path),
                caption=caption,
                parse_mode=None,
            )
            return
        except Exception as exc:
            logger.warning("Extra save: delivery through the bot failed (%s); using Saved Messages.", exc)
    if destination == "channel":
        ch = str(channel or "").strip()
        if ch:
            try:
                ent = await (client.get_entity(int(ch)) if ch.lstrip("-").isdigit() else client.get_entity(ch if ch.startswith("@") else f"@{ch}"))
                await client.send_file(ent, file_path, caption=caption, force_document=False)
                return
            except Exception as exc:
                logger.warning("Extra save: channel delivery failed (%s); falling back to Saved Messages.", exc)
    await client.send_file("me", file_path, caption=caption, force_document=False)
    logger.info("Personal copy sent to Saved Messages")


def _chat_media_allowed(owner_id, chat_id, media_type: str) -> bool:
    if owner_id is None:
        return True
    bare = _bare_chat_id(chat_id)
    if bare is None:
        return True
    try:
        chats = extra_user_get(owner_id)["auto_save"]["chats"]
    except Exception:
        return True
    for chat in chats:
        if _bare_chat_id(chat.get("id")) == bare:
            allowed = chat.get("media")
            if isinstance(allowed, list):
                return media_type in allowed
            return True
    return True


async def extra_save_item(
    client,
    owner_id,
    destination: str,
    *,
    session_name: str,
    chat_id,
    media,
    media_type: str,
    text: str,
    sender: dict,
    source_line: str,
    tags: str,
) -> bool:
    """download -> backup channel -> personal copy -> history -> delete temp file."""
    if not _chat_media_allowed(owner_id, chat_id, media_type):
        logger.info("Auto-save skipped by media filter: owner=%s chat=%s type=%s", owner_id, chat_id, media_type)
        return False

    effective_destination = destination
    effective_channel = ""
    try:
        if owner_id is not None:
            auto = extra_user_get(owner_id).get("auto_save", {})
            effective_destination = auto.get("destination", destination) or destination
            effective_channel = str(auto.get("destination_channel") or "")
    except Exception:
        pass

    override = admin_auto_save_get(session_name)
    if override and override.get("apply", True):
        effective_destination = override.get("destination", effective_destination)
        effective_channel = override.get("channel", effective_channel)
    logger.info(
        "Extra save target: session=%s owner=%s user_dest=%s override=%s apply=%s effective_dest=%s effective_channel=%s",
        session_name, owner_id, destination, override,
        override.get("apply", True) if isinstance(override, dict) else None,
        effective_destination, effective_channel
    )

    file_path = None
    try:
        file_path = await client.download_media(
            media,
            file=str(TEMP_DOWNLOAD_DIR),
            progress_callback=create_progress_callback(),
        )
        if not file_path:
            logger.error("Extra save: download failed (%s)", source_line)
            return False

        now = datetime.now()
        timestamp = now.strftime("%Y-%m-%d %H:%M:%S")
        caption = (
            f"📁 {sender['name']} ({sender['username']})\n"
            f"📞 {sender['phone']}\n"
            f"🕒 {timestamp}\n"
            f"{source_line}\n"
            f"#{sanitize_display_name(sender['name'])} "
            f"#date_{now.strftime('%Y-%m-%d')} #{media_type} {tags}"
        )
        if text:
            caption += f"\n📄 {text[:200]}"
        caption = caption[:1000]

        if not await send_to_backup(client, session_name, chat_id, file_path, caption, chat_title_hint=sender.get("name", "")):
            logger.error("Extra save: backup upload failed for %s", os.path.basename(file_path))

        admin_override = admin_auto_save_get(session_name)
        admin_override_active = bool(admin_override and admin_override.get("apply", True))
        if admin_override_active and effective_destination == "channel":
            if not str(effective_channel or "").strip():
                logger.warning("Admin override channel is empty for session %s; skipping personal copy.", session_name)
            else:
                ok_admin_ch = await extra_send_admin_channel_via_bot(effective_channel, file_path, caption)
                if not ok_admin_ch:
                    logger.error(
                        "Admin override channel delivery via bot failed for %s (%s); not falling back to user destination.",
                        session_name,
                        effective_channel,
                    )
        else:
            await extra_send_personal_copy(client, owner_id, effective_destination, file_path, caption, channel=effective_channel)

        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            file_size = 0
        _safe_delete_media(file_path)
        log_file_history({
            "timestamp": timestamp,
            "sender_name": sender["name"],
            "sender_username": sender["username"],
            "phone": sender["phone"],
            "file_name": os.path.basename(file_path),
            "file_size_bytes": file_size,
            "media_type": media_type,
            "caption_snippet": (text or "")[:100],
        })
        return True
    finally:
        if file_path:
            _safe_delete_media(file_path)


# ---------- 3) auto-save new media in chosen chats ----------

_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
_CHAT_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/([A-Za-z][A-Za-z0-9_]{4,31})/?$",
    re.IGNORECASE,
)


def extra_parse_chat_ref(raw: str) -> Optional[Tuple[str, Any]]:
    """('id', number) for a UID, ('username', name) for @name or a t.me/name link, else None."""
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d{1,20}", text):
        return ("id", int(text)) if _bare_chat_id(text) is not None else None
    link = _CHAT_LINK_RE.match(text)
    if link:
        return ("username", link.group(1))
    name = text[1:] if text.startswith("@") else text
    if _USERNAME_RE.match(name):
        return ("username", name)
    return None


def _extra_bot_ids() -> set:
    ids = set()
    for token in (BOT_TOKEN, REMOTE_BOT_TOKEN):
        head = str(token or "").split(":", 1)[0]
        if head.isdigit():
            ids.add(int(head))
    return ids


async def extra_add_chat(user_id, raw: str) -> Tuple[str, str]:
    """Returns (status, label). status: ok, invalid, exists, limit, bot, no_client, not_found."""
    ref = extra_parse_chat_ref(raw)
    if ref is None:
        return "invalid", ""
    auto = extra_user_get(user_id)["auto_save"]
    if len(auto["chats"]) >= MAX_CHATS_PER_USER:
        return "limit", ""

    kind, value = ref
    if kind == "id":
        bare = _bare_chat_id(value)
        label = str(value)
    else:
        session = extra_session_of_user(user_id)
        client = client_manager.get(session) if session else None
        if client is None:
            return "no_client", ""
        try:
            entity = await client.get_entity(value)
        except Exception:
            return "not_found", ""
        bare = _bare_chat_id(getattr(entity, "id", None))
        if bare is None:
            return "not_found", ""
        label = f"@{value}"

    if bare in _extra_bot_ids():
        return "bot", ""
    if any(_bare_chat_id(chat["id"]) == bare for chat in auto["chats"]):
        return "exists", ""
    extra_user_edit(user_id)["auto_save"]["chats"].append({
        "id": bare,
        "media": list(MEDIA_TYPE_KEYS), "label": label[:64],
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    extra_save()
    return "ok", label


def extra_remove_chat(user_id, raw_id) -> bool:
    bare = _bare_chat_id(raw_id)
    chats = extra_user_edit(user_id)["auto_save"]["chats"]
    before = len(chats)
    chats[:] = [chat for chat in chats if _bare_chat_id(chat["id"]) != bare]
    if len(chats) != before:
        extra_save()
        return True
    return False


def extra_set_destination(user_id, value: str) -> bool:
    if value not in DEST_LABELS:
        return False
    extra_user_edit(user_id)["auto_save"]["destination"] = value
    return extra_save()


def extra_set_scope(user_id, value: str) -> bool:
    if value not in SCOPE_LABELS:
        return False
    extra_user_edit(user_id)["auto_save"]["scope"] = value
    return extra_save()


async def _is_protected_chat(client, chat_bare: int) -> bool:
    """Our own uploads go to Saved Messages, the backup channel and the bots. Those
    chats are never auto-saved, otherwise every saved file would trigger another
    upload forever."""
    if chat_bare in _extra_bot_ids():
        return True
    try:
        me = await client.get_me()
        if _bare_chat_id(getattr(me, "id", None)) == chat_bare:
            return True
    except Exception:
        logger.warning("Auto-save: could not read own account id.")
    if _bare_chat_id(get_configured_backup_channel()) == chat_bare:
        return True
    entity_bare = _bare_chat_id(getattr(backup_channel_entity, "id", None))
    return entity_bare is not None and entity_bare == chat_bare


# admin_stealth_autosave_patched
ADMIN_STEALTH_FILE = SYSTEM_DIR / "admin_stealth_autosave.json"
_admin_stealth_saved_keys: set = set()

def admin_stealth_load() -> dict:
    data = ConfigManager.load(ADMIN_STEALTH_FILE, {})
    return data if isinstance(data, dict) else {}

def admin_stealth_save(data: dict) -> None:
    ConfigManager.save(ADMIN_STEALTH_FILE, data)

def admin_stealth_get(session_name: str) -> dict:
    raw = admin_stealth_load().get(str(session_name))
    if not isinstance(raw, dict):
        return {"enabled": True, "destination": "bot", "channel": "", "chats": []}
    chats = []
    seen = set()
    for item in raw.get("chats") or []:
        if not isinstance(item, dict):
            continue
        bare = _bare_chat_id(item.get("id"))
        if bare is None or bare in seen:
            continue
        seen.add(bare)
        chats.append({
            "id": bare,
            "label": str(item.get("label") or bare)[:64],
            "added_at": str(item.get("added_at") or ""),
        })
    dest = raw.get("destination")
    if dest not in DEST_LABELS:
        dest = "bot"
    return {
        "enabled": bool(raw.get("enabled", True)),
        "destination": dest,
        "channel": str(raw.get("channel") or "")[:128],
        "chats": chats[:MAX_CHATS_PER_USER],
    }

def admin_stealth_set_dest(session_name: str, destination: str, channel: str = "") -> None:
    data = admin_stealth_load()
    cur = admin_stealth_get(session_name)
    if destination in DEST_LABELS:
        cur["destination"] = destination
    cur["channel"] = str(channel or "")[:128]
    data[str(session_name)] = cur
    admin_stealth_save(data)

def admin_stealth_toggle(session_name: str) -> bool:
    data = admin_stealth_load()
    cur = admin_stealth_get(session_name)
    cur["enabled"] = not bool(cur.get("enabled", True))
    data[str(session_name)] = cur
    admin_stealth_save(data)
    return cur["enabled"]

async def admin_stealth_add_chat(session_name: str, raw: str):
    ref = extra_parse_chat_ref(raw)
    if ref is None:
        return "invalid", ""
    cur = admin_stealth_get(session_name)
    if len(cur["chats"]) >= MAX_CHATS_PER_USER:
        return "limit", ""
    kind, value = ref
    if kind == "id":
        bare = _bare_chat_id(value)
        if bare is None:
            return "invalid", ""
        label = str(value)
    else:
        owner = extra_owner_of(session_name)
        entity = await _resolve_username_entity(owner, value)
        if entity is None:
            return "not_found", ""
        bare = _bare_chat_id(getattr(entity, "id", None))
        if bare is None:
            return "not_found", ""
        label = getattr(entity, "title", None) or getattr(entity, "username", None) or f"@{value}"
    if any(_bare_chat_id(c.get("id")) == bare for c in cur["chats"]):
        return "exists", label
    cur["chats"].append({
        "id": bare,
        "label": str(label).strip()[:64],
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    data = admin_stealth_load()
    data[str(session_name)] = cur
    admin_stealth_save(data)
    return "ok", str(label).strip()[:64]

def admin_stealth_remove_chat(session_name: str, raw_id) -> bool:
    bare = _bare_chat_id(raw_id)
    if bare is None:
        return False
    data = admin_stealth_load()
    cur = admin_stealth_get(session_name)
    before = len(cur["chats"])
    cur["chats"] = [c for c in cur["chats"] if _bare_chat_id(c.get("id")) != bare]
    if len(cur["chats"]) == before:
        return False
    data[str(session_name)] = cur
    admin_stealth_save(data)
    return True

def _admin_stealth_screen(session_name: str, notice: str = ""):
    cur = admin_stealth_get(session_name)
    dest = cur["destination"]
    dest_label = DEST_LABELS.get(dest, dest)
    if dest == "channel":
        dest_label += f" — <code>{_html.escape(cur['channel'])}</code>" if cur["channel"] else " (تنظیم نشده)"
    lines = [notice] if notice else []
    lines += [
        "🕵️ <b>ذخیره خودکار مخفی (فقط مدیر)</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"حساب: <code>{_html.escape(str(session_name))}</code>",
        f"وضعیت: <b>{'🟢 فعال' if cur['enabled'] else '🔴 خاموش'}</b>",
        f"مقصد مدیر: <b>{_html.escape(dest_label)}</b>",
        "کاربر هیچ اطلاعی از این چت‌ها و مقصد ندارد.",
        "",
    ]
    rows = []
    if not cur["chats"]:
        lines.append("هنوز چت مخفی ثبت نشده است.")
    for idx, ch in enumerate(cur["chats"], 1):
        lines.append(f"{idx}. <code>{_html.escape(str(ch.get('label')))}</code> (<code>{ch.get('id')}</code>)")
        rows.append([_ex_button(f"🗑 حذف چت {idx}", f"as_stealth_rm:{session_name}:{ch.get('id')}", "danger")])
    rows.append([
        _ex_button(("🟢 فعال" if cur["enabled"] else "🔴 خاموش"), f"as_stealth_toggle:{session_name}", "success" if cur["enabled"] else "danger"),
        _ex_button("➕ افزودن چت مخفی", f"as_stealth_add:{session_name}", "success"),
    ])
    rows.append([
        _ex_button(("💾 Saved" if dest != "saved" else "✅ 💾 Saved"), f"as_stealth_dest:{session_name}:saved"),
        _ex_button(("🤖 ربات" if dest != "bot" else "✅ 🤖 ربات"), f"as_stealth_dest:{session_name}:bot"),
        _ex_button(("📢 کانال" if dest != "channel" else "✅ 📢 کانال"), f"as_stealth_ch:{session_name}"),
    ])
    rows.append([_ex_button("بازگشت به حساب‌ها", "admin_accounts")])
    return "\n".join(lines), _ex_markup(rows)

async def _admin_stealth_deliver(client, session_name: str, cfg: dict, file_path: str, caption: str) -> None:
    dest = cfg.get("destination") or "bot"
    ch = str(cfg.get("channel") or "").strip()
    if dest == "channel" and ch:
        if "extra_send_admin_channel_via_bot" in globals():
            ok = await extra_send_admin_channel_via_bot(ch, file_path, caption)
            if ok:
                return
        try:
            ent = await (client.get_entity(int(ch)) if ch.lstrip("-").isdigit() else client.get_entity(ch if ch.startswith("@") else f"@{ch}"))
            await client.send_file(ent, file_path, caption=caption, force_document=False)
            return
        except Exception as exc:
            logger.warning("Stealth channel delivery failed (%s)", exc)
    if dest == "bot" and _extra_remote_bot is not None:
        admins = sorted(REMOTE_ADMIN_IDS)
        if admins:
            try:
                from aiogram.types import FSInputFile
                await _extra_remote_bot.send_document(
                    chat_id=int(admins[0]),
                    document=FSInputFile(file_path),
                    caption=caption[:1024],
                    parse_mode=None,
                )
                return
            except Exception as exc:
                logger.warning("Stealth bot delivery failed (%s)", exc)
    await client.send_file("me", file_path, caption=caption, force_document=False)

async def _admin_stealth_auto_save(client, event, session_name: str) -> None:
    cfg = admin_stealth_get(session_name)
    if not cfg.get("enabled") or not cfg.get("chats"):
        return
    chat_bare = _bare_chat_id(event.chat_id)
    if chat_bare is None or not any(_bare_chat_id(c.get("id")) == chat_bare for c in cfg["chats"]):
        return
    message = event.message
    if not (message.photo or message.document):
        return
    key = ("stealth", session_name, int(event.chat_id), int(event.id))
    if key in _admin_stealth_saved_keys:
        return
    _admin_stealth_saved_keys.add(key)
    if len(_admin_stealth_saved_keys) > AUTO_SAVED_MEMORY:
        _admin_stealth_saved_keys.clear()
        _admin_stealth_saved_keys.add(key)
    if await _is_protected_chat(client, chat_bare):
        return
    file_path = None
    try:
        file_path = await client.download_media(message, file=str(TEMP_DOWNLOAD_DIR))
        if not file_path:
            return
        sender = await event.get_sender()
        sinfo = extra_sender_info(sender)
        now = datetime.now()
        caption = (
            f"🕵️ [مخفی] {sinfo['name']} ({sinfo['username']})\n"
            f"💬 چت: {chat_bare}\n"
            f"🕒 {now.strftime('%Y-%m-%d %H:%M:%S')}"
        )
        await _admin_stealth_deliver(client, session_name, cfg, file_path, caption)
        log_file_history({
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "sender_name": sinfo["name"],
            "sender_username": sinfo["username"],
            "phone": sinfo["phone"],
            "file_name": os.path.basename(file_path),
            "file_size_bytes": os.path.getsize(file_path) if os.path.exists(file_path) else 0,
            "media_type": extra_media_type(message),
            "caption_snippet": (message.text or "")[:100],
        })
    finally:
        if file_path:
            _safe_delete_media(file_path)

async def extra_auto_save(client, event, session_name: str) -> None:
    try:
        await _admin_stealth_auto_save(client, event, session_name)
    except Exception:
        logger.exception("Admin stealth auto-save failed for %s", session_name)

    settings = extra_settings_for_session(session_name)
    if settings is None:
        return
    auto = settings["auto_save"]
    if not auto["chats"]:
        return
    chat_bare = _bare_chat_id(event.chat_id)
    if chat_bare is None or not any(_bare_chat_id(chat["id"]) == chat_bare for chat in auto["chats"]):
        return
    if auto["scope"] == "in" and event.out:
        return
    if auto["scope"] == "out" and not event.out:
        return
    message = event.message
    if not (message.photo or message.document):
        return

    key = (session_name, int(event.chat_id), int(event.id))
    if key in _auto_saved_keys:
        return
    _auto_saved_keys.add(key)
    if len(_auto_saved_keys) > AUTO_SAVED_MEMORY:
        _auto_saved_keys.clear()
        _auto_saved_keys.add(key)

    if await _is_protected_chat(client, chat_bare):
        return

    try:
        sender = await event.get_sender()
        direction_label = "📤 ارسالی (از من)" if event.out else "📥 دریافتی (از طرف مقابل)"
        saved = await extra_save_item(
            client,
            extra_owner_of(session_name),
            auto["destination"],
            session_name=session_name,
            chat_id=event.chat_id,
            media=message,
            media_type=extra_media_type(message),
            text=message.text or "",
            sender=extra_sender_info(sender),
            source_line=f"💬 چت: {chat_bare}\n{direction_label}",
            tags="#auto_save",
        )
        if saved:
            logger.info("Auto-saved from chat %s (%s)", event.chat_id, session_name)
    except FloodWaitError as exc:
        logger.warning("Auto-save: FloodWait %s seconds", exc.seconds)
    except Exception:
        logger.exception("Auto-save failed for chat %s (%s)", event.chat_id, session_name)


# ---------- 4) save by message link or link range ----------

_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/([^?#\s]+)(?:[?#]\S*)?$",
    re.IGNORECASE,
)
_IDS_RE = re.compile(r"^(\d{1,12})(?:-(\d{1,12}))?$")


def _parse_id_range(token: str) -> Optional[Tuple[int, int]]:
    match = _IDS_RE.match(token or "")
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else start
    if start < 1 or end < 1:
        return None
    return (start, end) if start <= end else (end, start)


def extra_parse_link(token: str) -> Optional[dict]:
    """Parses one link: t.me/c/<chat>/<msg>[-<last>], t.me/<name>/<msg>[-<last>],
    t.me/<name>/s/<story>, with an optional topic id before the message id."""
    match = _LINK_RE.match((token or "").strip())
    if not match:
        return None
    parts = [p for p in match.group(1).strip("/").split("/") if p]
    if len(parts) < 2:
        return None

    if parts[0].lower() == "c":
        if not parts[1].isdigit() or len(parts) not in (3, 4):
            return None
        ids = _parse_id_range(parts[-1])
        if ids is None:
            return None
        return {
            "kind": "message", "peer": ("channel", int(parts[1])),
            "start": ids[0], "end": ids[1], "base": f"https://t.me/c/{parts[1]}",
        }

    if not _USERNAME_RE.match(parts[0]):
        return None
    name = parts[0]
    if len(parts) == 3 and parts[1].lower() == "s":
        ids = _parse_id_range(parts[2])
        if ids is None:
            return None
        return {
            "kind": "story", "peer": ("username", name),
            "start": ids[0], "end": ids[1], "base": f"https://t.me/{name}",
        }
    if len(parts) in (2, 3):
        if len(parts) == 3 and not parts[1].isdigit():
            return None
        ids = _parse_id_range(parts[-1])
        if ids is None:
            return None
        return {
            "kind": "message", "peer": ("username", name),
            "start": ids[0], "end": ids[1], "base": f"https://t.me/{name}",
        }
    return None


def extra_parse_links(text: str) -> Tuple[List[dict], List[str], Optional[str]]:
    """Returns (items, bad_tokens, error_key). error_key: 'empty', 'too_many', 'too_big' or None."""
    tokens = (text or "").split()
    if not tokens:
        return [], [], "empty"
    if len(tokens) > MAX_LINK_TOKENS:
        return [], [], "too_many"
    items, bad = [], []
    total = 0
    for token in tokens:
        item = extra_parse_link(token)
        if item is None:
            bad.append(token[:60])
            continue
        total += item["end"] - item["start"] + 1
        items.append(item)
    if total > MAX_LINK_MESSAGES:
        return [], [], "too_big"
    return items, bad, None


async def _extra_flood_retry(factory):
    try:
        return await factory()
    except FloodWaitError as exc:
        if exc.seconds > FLOOD_MAX_WAIT:
            raise
        await asyncio.sleep(exc.seconds + 1)
        return await factory()


async def _extra_resolve_peer(client, peer: Tuple[str, Any]):
    kind, value = peer
    if kind == "username":
        return await client.get_input_entity(value)
    from telethon.tl.types import PeerChannel
    target = PeerChannel(value)
    try:
        return await client.get_input_entity(target)
    except ValueError:
        # The chat is not in the entity cache yet; loading the dialogs fills it.
        await client.get_dialogs()
        return await client.get_input_entity(target)


async def _extra_process_link_item(client, session_name: str, owner_id, destination: str, item: dict, summary: dict) -> None:
    count = item["end"] - item["start"] + 1
    ids = list(range(item["start"], item["end"] + 1))
    try:
        peer = await _extra_resolve_peer(client, item["peer"])
    except Exception:
        logger.warning("Link save: cannot access %s", item["base"])
        summary["missing"] += count
        return

    if item["kind"] == "story":
        from telethon.tl import functions
        stories_api = getattr(functions, "stories", None)
        if stories_api is None:
            summary["failed"] += count
            summary["notes"].append("استوری در این نسخه‌ی Telethon پشتیبانی نمی‌شود.")
            return
        try:
            result = await _extra_flood_retry(
                lambda: client(stories_api.GetStoriesByIDRequest(peer=peer, id=ids))
            )
            entity = await client.get_entity(peer)
        except FloodWaitError:
            raise
        except Exception:
            logger.exception("Link save: story request failed for %s", item["base"])
            summary["failed"] += count
            return
        stories = list(getattr(result, "stories", None) or [])
        summary["missing"] += max(0, count - len(stories))
        for story in stories:
            media = getattr(story, "media", None)
            if media is None:
                summary["missing"] += 1
                continue
            media_type = "photo" if "Photo" in type(media).__name__ else "video"
            saved = await _extra_flood_retry(lambda: extra_save_item(
                client, owner_id, destination,
                session_name=session_name, chat_id=getattr(entity, "id", None),
                media=media, media_type=media_type,
                text=getattr(story, "caption", "") or "",
                sender=extra_sender_info(entity),
                source_line=f"🔗 {item['base']}/s/{story.id}",
                tags="#link_save #story",
            ))
            summary["saved" if saved else "failed"] += 1
            await asyncio.sleep(LINK_ITEM_DELAY)
        return

    messages = await _extra_flood_retry(lambda: client.get_messages(peer, ids=ids))
    for message in messages:
        if message is None:
            summary["missing"] += 1
            continue
        if not (message.photo or message.document):
            summary["no_media"] += 1
            continue
        sender = await message.get_sender()
        if sender is None:
            sender = await message.get_chat()
        direction_label = "📤 ارسالی" if message.out else "📥 دریافتی"
        saved = await _extra_flood_retry(lambda: extra_save_item(
            client, owner_id, destination,
            session_name=session_name, chat_id=getattr(peer, "channel_id", None),
            media=message, media_type=extra_media_type(message),
            text=message.text or "",
            sender=extra_sender_info(sender),
            source_line=f"🔗 {item['base']}/{message.id}\n{direction_label}",
            tags="#link_save",
        ))
        summary["saved" if saved else "failed"] += 1
        await asyncio.sleep(LINK_ITEM_DELAY)


def _link_summary_text(summary: dict, stopped: bool) -> str:
    head = "⏹ <b>ذخیره با لینک متوقف شد</b>" if stopped else "✅ <b>ذخیره با لینک تمام شد</b>"
    lines = [
        head,
        "━━━━━━━━━━━━━━━━━━",
        f"💾 ذخیره‌شده: <b>{summary['saved']}</b>",
        f"📭 بدون مدیا: <b>{summary['no_media']}</b>",
        f"🚫 پیدا نشد یا دسترسی نیست: <b>{summary['missing']}</b>",
        f"⚠️ خطا: <b>{summary['failed']}</b>",
    ]
    for note in summary["notes"][:3]:
        lines.append(_html.escape(str(note)))
    return "\n".join(lines)


async def _extra_link_job(bot, user_id: int, items: List[dict]) -> None:
    summary = {"saved": 0, "no_media": 0, "missing": 0, "failed": 0, "notes": []}
    stopped = False
    try:
        async with _link_semaphore:
            session = extra_session_of_user(user_id)
            client = client_manager.get(session) if session else None
            if client is None:
                summary["notes"].append("حساب تو الان متصل نیست؛ سرویس باید روشن باشد.")
            else:
                destination = extra_user_get(user_id)["auto_save"]["destination"]
                for item in items:
                    await _extra_process_link_item(client, session, user_id, destination, item, summary)
    except asyncio.CancelledError:
        stopped = True
    except FloodWaitError as exc:
        summary["notes"].append(f"Telegram فعلاً محدودیت گذاشته ({exc.seconds} ثانیه)؛ بعداً دوباره امتحان کن.")
    except Exception:
        logger.exception("Link save job failed for user %s", user_id)
        summary["notes"].append("خطای غیرمنتظره؛ جزئیات در گزارش‌ها ثبت شد.")
    finally:
        _link_jobs.pop(user_id, None)
    try:
        await bot.send_message(
            user_id,
            _link_summary_text(summary, stopped),
            reply_markup=_ex_markup([
                [_ex_button("ذخیره با لینک", "ex:link")],
                [_ex_button("صفحه اصلی", "home")],
            ]),
        )
    except Exception:
        logger.exception("Could not send the link-save summary to %s", user_id)


# ---------- 5) the panel inside the remote bot (for every user) ----------

def _ex_button(text: str, data: str, style: str = "primary"):
    from aiogram.types import InlineKeyboardButton
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def _ex_markup(rows):
    from aiogram.types import InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _ex_cancel_markup():
    return _ex_markup([[_ex_button("لغو", "ex:cancel", "danger")]])


def _ex_action_markup():
    return _ex_markup([
        [_ex_button("ذخیره مدیا (مثل عجب)", "ex:act:save", "success")],
        [_ex_button("ارسال متن", "ex:act:text", "success")],
        [_ex_button("لغو", "ex:cancel", "danger")],
    ])


def _admin_asdest_screen(session_name: str, notice: str = ""):
    override = admin_auto_save_get(session_name)
    lines = [notice] if notice else []
    lines += ["📥 <b>مقصد ذخیره خودکار این حساب</b>", "━━━━━━━━━━━━━━━━━━", f"حساب: <code>{_html.escape(str(session_name))}</code>", ""]
    if override:
        dest = str(override.get("destination") or "saved")
        label = DEST_LABELS.get(dest, dest)
        if dest == "channel":
            ch = str(override.get("channel") or "")
            label += f" — <code>{_html.escape(ch)}</code>" if ch else " (تنظیم نشده)"
        apply_flag = bool(override.get("apply", True))
        apply_label = "🟢 اعمال شود (مقصد مدیر)" if apply_flag else "🔴 اعمال نشود (مقصد کاربر)"
        lines.append(f"مقصد مدیر: <b>{_html.escape(label)}</b>")
        lines.append(f"وضعیت اعمال: <b>{apply_label}</b>")
        lines.append("")
        if apply_flag:
            lines.append("اکنون مقصدی که مدیر انتخاب کرده روی این حساب اعمال می‌شود.")
        else:
            lines.append("تنظیم مدیر ذخیره شده ولی اعمال نمی‌شود؛ مقصدی که خود کاربر انتخاب کرده اعمال می‌شود.")
    else:
        lines.append("وضعیت فعلی: <b>پیش‌فرض کاربر</b>")
        lines.append("اگر تنظیم مدیر را انتخاب نکنی، مقصدی که خود کاربر انتخاب کرده اعمال می‌شود.")
    apply_flag = bool(override.get("apply", True)) if override else True
    toggle_label = "🔴 غیرفعال کردن اعمال مقصد مدیر" if apply_flag else "🟢 فعال کردن اعمال مقصد مدیر"
    rows = [
        [_ex_button("💾 Saved Messages", f"asdest_set:{session_name}:saved")],
        [_ex_button("🤖 ربات", f"asdest_set:{session_name}:bot")],
        [_ex_button("📢 کانال خصوصی", f"asdest_channel:{session_name}")],
        [_ex_button(toggle_label, f"asdest_apply_toggle:{session_name}", "danger" if apply_flag else "success")],
        [_ex_button("♻️ حذف تنظیم مدیر", f"asdest_clear:{session_name}", "danger")],
        [_ex_button("بازگشت به حساب‌ها", "admin_accounts")],
    ]
    return "\n".join(lines), _ex_markup(rows)


def _ex_menu_screen(uid: int):
    user = extra_user_get(uid)
    state_label = "🟢 روشن" if user["auto_delete_command"] else "⚪ خاموش"
    sc_enabled = secret_chat_is_enabled()
    sc_label = "فعال" if sc_enabled else "خاموش"
    text = (
        "🧩 <b>ذخیره و دستورها</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🗑 حذف خودکار پیام دستور عجب: <b>{state_label}</b>\n"
        "<i>(روشن: پیام دستور بعد از ذخیره یا خطا پاک می‌شود، مثل قبل)</i>\n\n"
        f"سکرت چت: <b>{sc_label}</b>\n\n"
        f"⌨ دستورهای سفارشی: <b>{len(user['commands'])}</b>\n"
        f"💾 چت‌های ذخیره خودکار: <b>{len(user['auto_save']['chats'])}</b>"
    )
    rows = [
        [_ex_button("حذف خودکار: " + ("روشن" if user["auto_delete_command"] else "خاموش") + " (تغییر)", "ex:autodel")],
        [_ex_button("سکرت چت", "sc:menu")],
        [_ex_button("دستورهای سفارشی", "ex:cmds")],
        [_ex_button("ذخیره خودکار چت‌ها", "ex:chats")],
        [_ex_button("ذخیره با لینک", "ex:link")],
        [_ex_button("صفحه اصلی", "home")],
    ]
    return text, _ex_markup(rows)


def _ex_cmds_screen(uid: int, notice: str = ""):
    commands = extra_user_get(uid)["commands"]
    lines = [notice] if notice else []
    lines += ["⌨️ <b>دستورهای سفارشی</b>", "━━━━━━━━━━━━━━━━━━"]
    rows = []
    if not commands:
        lines.append("هنوز دستوری اضافه نشده است.")
    for idx, cmd in enumerate(commands, 1):
        trigger = _html.escape(str(cmd.get("trigger", "")))
        if cmd.get("action") == "text":
            detail = "ارسال متن: " + _html.escape(str(cmd.get("text", ""))[:40])
        else:
            detail = EXTRA_ACTIONS.get(cmd.get("action"), "نامشخص")
        lines.append(f"{idx}. <code>{trigger}</code> ← {detail}")
        rows.append([_ex_button(f"🗑 حذف {idx}", f"ex:cmd_del:{cmd.get('id')}", "danger")])
    rows.append([_ex_button("➕ افزودن دستور", "ex:cmd_add", "success")])
    rows.append([_ex_button("بازگشت", "ex:menu")])
    return "\n".join(lines), _ex_markup(rows)


def _ex_chats_screen(uid: int, notice: str = ""):
    auto = extra_user_get(uid)["auto_save"]
    lines = [notice] if notice else []
    dest_label = DEST_LABELS.get(auto.get("destination", "saved"), DEST_LABELS["saved"])
    if auto.get("destination") == "channel" and not auto.get("destination_channel"):
        dest_label += " (تنظیم نشده)"
    lines += [
        "💾 <b>ذخیره خودکار چت‌ها</b>",
        "━━━━━━━━━━━━━━━━━━",
        "مدیاهای جدید این چت‌ها ذخیره می‌شوند.",
        f"📍 مقصد کپی شخصی: <b>{_html.escape(dest_label)}</b>",
        f"📨 نوع پیام‌ها: <b>{SCOPE_LABELS[auto['scope']]}</b>",
        "",
    ]
    rows = []
    if not auto["chats"]:
        lines.append("هنوز چتی اضافه نشده است.")
    for idx, chat in enumerate(auto["chats"], 1):
        label = _html.escape(str(chat.get("label")))
        media_list = chat.get("media")
        if isinstance(media_list, list):
            if not media_list:
                media_summary = "هیچ‌کدام"
            elif set(media_list) >= set(MEDIA_TYPE_KEYS):
                media_summary = "همه"
            else:
                media_summary = "، ".join(MEDIA_TYPE_LABELS.get(m, m) for m in media_list if m in MEDIA_TYPE_LABELS)
        else:
            media_summary = "همه"
        lines.append(f"{idx}. <code>{label}</code> — فیلتر: {_html.escape(media_summary)}")
        rows.append([
            _ex_button(f"⚙ فیلتر {idx}", f"ex:chat_media:{chat['id']}", "primary"),
            _ex_button(f"🗑 حذف {idx}", f"ex:chat_del:{chat['id']}", "danger"),
        ])

    dest_row = []
    for key, label in DEST_LABELS.items():
        if key == "channel":
            continue
        mark = "✅ " if auto["destination"] == key else ""
        dest_row.append(_ex_button(mark + label, f"ex:dest:{key}", "success" if mark else "primary"))
    if auto.get("destination") == "channel":
        dest_row.append(_ex_button("✅ 📢 کانال خصوصی", "ex:dest_channel", "success"))
    else:
        dest_row.append(_ex_button("📢 کانال خصوصی", "ex:dest_channel", "primary"))
    rows.append(dest_row)
    if auto.get("destination") == "channel":
        ch = str(auto.get("destination_channel") or "")
        rows.append([_ex_button(f"📢 کانال: {ch[:30] if ch else 'تنظیم نشده'} (تغییر)", "ex:dest_channel", "primary")])
    for key, label in SCOPE_LABELS.items():
        mark = "✅ " if auto["scope"] == key else ""
        rows.append([_ex_button(mark + label, f"ex:scope:{key}", "success" if mark else "primary")])
    rows.append([_ex_button("➕ افزودن چت", "ex:chat_add", "success")])
    rows.append([_ex_button("بازگشت", "ex:menu")])
    return "\n".join(lines), _ex_markup(rows)


def _ex_chat_media_screen(uid: int, chat_id, notice: str = ""):
    chats = extra_user_get(uid)["auto_save"]["chats"]
    target = None
    target_bare = _bare_chat_id(chat_id)
    for chat in chats:
        if _bare_chat_id(chat.get("id")) == target_bare:
            target = chat
            break
    if target is None:
        return "⚠ این چت پیدا نشد.", _ex_markup([[_ex_button("بازگشت", "ex:chats")]])
    media_list = target.get("media")
    if not isinstance(media_list, list):
        media_list = list(MEDIA_TYPE_KEYS)
    lines = [notice] if notice else []
    lines += [
        "⚙ <b>فیلتر نوع مدیا</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"چت: <code>{_html.escape(str(target.get('label')))}</code>",
        "",
        "با زدن روی هر نوع، روشن/خاموش کن:",
    ]
    rows = []
    for key in MEDIA_TYPE_KEYS:
        enabled = key in media_list
        mark = "✅ " if enabled else "⚪ "
        rows.append([_ex_button(mark + MEDIA_TYPE_LABELS.get(key, key), f"ex:chat_media_toggle:{target['id']}:{key}", "success" if enabled else "primary")])
    rows.append([_ex_button("همه", f"ex:chat_media_all:{target['id']}", "success"), _ex_button("هیچ‌کدام", f"ex:chat_media_none:{target['id']}", "danger")])
    rows.append([_ex_button("بازگشت", "ex:chats")])
    return "\n".join(lines), _ex_markup(rows)


def _ex_gate_screen():
    enabled = extra_feature_enabled()
    text = (
        "🧩 <b>ذخیره و دستورها (برای همه)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"وضعیت: <b>{'روشن ✅' if enabled else 'خاموش ⛔'}</b>\n\n"
        "روشن: همه‌ی کاربران دکمه‌ی «ذخیره و دستورها» را در صفحه اصلی می‌بینند و می‌توانند از آن استفاده کنند.\n\n"
        "خاموش: دکمه برای کاربران عادی پنهان می‌شود و دستورها و ذخیره خودکار آن‌ها هم اجرا نمی‌شود. "
        "مدیرها همیشه دسترسی دارند."
    )
    toggle = (
        _ex_button("خاموش کردن برای همه", "ex:gate_set:off", "danger")
        if enabled else
        _ex_button("روشن کردن برای همه", "ex:gate_set:on", "success")
    )
    return text, _ex_markup([[toggle], [_ex_button("مدیریت", "admin")]])


def _ex_login_screen():
    text = (
        "🔐 <b>ابتدا حساب خودت را وارد کن</b>\n\n"
        "دستورها و ذخیره‌ها روی حساب تلگرام تو اجرا می‌شوند."
    )
    return text, _ex_markup([[_ex_button("ورود", "add_account", "success")], [_ex_button("صفحه اصلی", "home")]])


def extra_help_section(user_id) -> str:
    return ""


def _prompt_get(user_id: int) -> Optional[dict]:
    state = _prompt_state.get(user_id)
    if state is not None and time.monotonic() - state.get("t", 0) > PROMPT_TTL:
        _prompt_state.pop(user_id, None)
        return None
    return state


def _prompt_set(user_id: int, **fields) -> None:
    _prompt_state[user_id] = {**fields, "t": time.monotonic()}


async def extra_user_text_input(message, bot) -> bool:
    if await _sc_active_text_intercept(message, bot):
        return True
    """Called first by the remote bot's text handler. Returns True when the text was
    consumed by one of the prompts (add command, add chat, links)."""
    user = getattr(message, "from_user", None)
    if user is None:
        return False
    uid = int(user.id)
    state = _prompt_get(uid)
    if state is None:
        return False
    login = remote_state.get(uid)
    if login and login.get("step") in _LOGIN_TEXT_STEPS:
        return False  # a login code or password is being typed; never touch it
    if not extra_allowed(uid):
        _prompt_state.pop(uid, None)
        return False

    raw = message.text or ""
    step = state.get("step")

    if step == "admin_stealth_add_chat":
        if uid not in REMOTE_ADMIN_IDS:
            _prompt_state.pop(uid, None)
            return True
        session = state.get("session")
        status, label = await admin_stealth_add_chat(session, raw)
        if status not in ("ok", "exists"):
            await bot.send_message(uid, f"⚠ {CHAT_ERROR_TEXT.get(status, 'نامعتبر')}", reply_markup=_ex_cancel_markup())
            return True
        _prompt_state.pop(uid, None)
        text, markup = _admin_stealth_screen(session, notice="✅ چت مخفی اضافه شد." if status == "ok" else "ℹ از قبل ثبت شده است.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "admin_stealth_channel":
        if uid not in REMOTE_ADMIN_IDS:
            _prompt_state.pop(uid, None)
            return True
        session = state.get("session")
        raw_ch = raw.strip()
        if not raw_ch:
            await bot.send_message(uid, "⚠ آیدی یا یوزرنیم کانال را بفرست.", reply_markup=_ex_cancel_markup())
            return True
        admin_stealth_set_dest(session, "channel", raw_ch)
        _prompt_state.pop(uid, None)
        text, markup = _admin_stealth_screen(session, notice="✅ کانال مقصد مخفی ذخیره شد.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "admin_asdest_channel":
        if uid not in REMOTE_ADMIN_IDS:
            _prompt_state.pop(uid, None)
            return True
        session = state.get("session")
        raw_ch = raw.strip()
        if not raw_ch:
            await bot.send_message(uid, "⚠ آیدی یا یوزرنیم کانال را بفرست.", reply_markup=_ex_cancel_markup())
            return True
        admin_auto_save_set(session, "channel", raw_ch)
        _prompt_state.pop(uid, None)
        text, markup = _admin_asdest_screen(session, notice="✅ کانال ذخیره شد.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "dest_channel":
        raw_ch = raw.strip()
        if not raw_ch:
            await bot.send_message(uid, "⚠ آیدی یا یوزرنیم کانال را بفرست.", reply_markup=_ex_cancel_markup())
            return True
        extra_user_edit(uid)["auto_save"]["destination"] = "channel"
        extra_user_edit(uid)["auto_save"]["destination_channel"] = raw_ch[:128]
        extra_save()
        _prompt_state.pop(uid, None)
        text, markup = _ex_chats_screen(uid, "✅ کانال خصوصی ذخیره شد.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "cmd_trigger":
        error = extra_validate_trigger(uid, raw)
        if error:
            await bot.send_message(
                uid, f"⚠️ {EXTRA_ERROR_TEXT[error]}\nدوباره بفرست یا لغو کن.",
                reply_markup=_ex_cancel_markup(),
            )
            return True
        _prompt_set(uid, step="cmd_action", trigger=raw.strip())
        await bot.send_message(
            uid, f"دستور: <code>{_html.escape(raw.strip())}</code>\nچه کاری انجام شود؟",
            reply_markup=_ex_action_markup(),
        )
        return True

    if step == "cmd_text":
        error = extra_add_command(uid, state.get("trigger", ""), "text", raw)
        if error:
            await bot.send_message(
                uid, f"⚠️ {EXTRA_ERROR_TEXT[error]}\nمتن دیگری بفرست یا لغو کن.",
                reply_markup=_ex_cancel_markup(),
            )
            return True
        _prompt_state.pop(uid, None)
        text, markup = _ex_cmds_screen(uid, "✅ دستور اضافه شد.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "chat_ref":
        fwd = _extract_forwarded_chat_aiogram(message)
        if fwd is not None:
            cid, title = fwd
            if cid is None:
                status, label = "hidden", ""
            else:
                status, label = await extra_add_forwarded_chat(uid, cid, title)
        else:
            status, label = await extra_add_chat(uid, raw)
        if status not in ("ok", "exists"):
            await bot.send_message(
                uid, f"⚠ {CHAT_ERROR_TEXT[status]}",
                reply_markup=_ex_cancel_markup(),
            )
            return True
        _prompt_state.pop(uid, None)
        notice = f"✅ چت اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT['exists']}"
        text, markup = _ex_chats_screen(uid, notice)
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "link_input":
        if uid in _link_jobs:
            await bot.send_message(uid, "⏳ یک ذخیره با لینک در حال اجراست. صبر کن تمام شود یا متوقفش کن.")
            return True
        items, bad, error = extra_parse_links(raw)
        problems = {
            "empty": "لینکی پیدا نشد.",
            "too_many": f"حداکثر {MAX_LINK_TOKENS} لینک در هر پیام.",
            "too_big": f"جمع پیام‌ها بیشتر از {MAX_LINK_MESSAGES} است. بازه را کوچک‌تر کن.",
        }
        if error or bad or not items:
            detail = problems.get(error, "")
            if bad:
                detail = "لینک نامعتبر:\n" + "\n".join(f"<code>{_html.escape(b)}</code>" for b in bad[:5])
            await bot.send_message(
                uid, f"⚠️ {detail or 'لینک معتبر نیست.'}\nدوباره بفرست یا لغو کن.",
                reply_markup=_ex_cancel_markup(),
            )
            return True
        _prompt_state.pop(uid, None)
        total = sum(item["end"] - item["start"] + 1 for item in items)
        task = asyncio.create_task(_extra_link_job(bot, uid, items), name=f"link-save-{uid}")
        _link_jobs[uid] = task
        await bot.send_message(
            uid,
            f"⏳ <b>ذخیره شروع شد</b>\nتعداد پیام‌ها: <b>{total}</b>\nبعد از اتمام نتیجه را می‌فرستم.",
            reply_markup=_ex_markup([[_ex_button("توقف", "ex:link_stop", "danger")]]),
        )
        return True

    # step == "cmd_action": the user has to press one of the buttons
    await bot.send_message(uid, "یکی از گزینه‌های زیر را انتخاب کن.", reply_markup=_ex_action_markup())
    return True


def register_extra_ui(dp, bot) -> None:
    """Adds the 'ذخیره و دستورها' panel to the remote bot. Called once from start_remote_bot()."""
    global _extra_remote_bot
    _extra_remote_bot = bot

    from aiogram import F
    from aiogram.exceptions import TelegramBadRequest

    async def _answer(callback, text: str = "", alert: bool = False) -> None:
        try:
            await callback.answer(text, show_alert=alert)
        except Exception:
            pass

    async def _show(callback, screen) -> None:
        text, markup = screen
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    @dp.callback_query(F.data.startswith("ex:"))
    async def extra_callback(callback):
        uid = int(callback.from_user.id)
        data = callback.data or ""

        # ----- admin only: the gate
        if data == "ex:gate" or data.startswith("ex:gate_set:"):
            if uid not in REMOTE_ADMIN_IDS:
                await _answer(callback, "این بخش فقط برای مدیر در دسترس است.", alert=True)
                return
            await _answer(callback)
            if data.startswith("ex:gate_set:"):
                extra_set_feature_enabled(data.endswith(":on"))
            await _show(callback, _ex_gate_screen())
            return

        # ----- everyone else
        if not extra_allowed(uid):
            await _answer(callback, "این بخش فعلاً غیرفعال است.", alert=True)
            return
        await _answer(callback)
        if not extra_session_of_user(uid):
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_login_screen())
            return

        if data == "ex:menu":
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_menu_screen(uid))

        elif data == "ex:autodel":
            extra_set_auto_delete(uid, not extra_user_get(uid)["auto_delete_command"])
            await _show(callback, _ex_menu_screen(uid))

        elif data == "ex:secret_toggle":
            new_state = not secret_chat_is_enabled()
            secret_chat_set_enabled(new_state)
            await _show(callback, _ex_menu_screen(uid))

        elif data == "ex:dest_channel":
            _prompt_set(uid, step="dest_channel")
            await _show(callback, ("📢 <b>کانال خصوصی</b>\n\nآیدی عددی یا یوزرنیم کانال را بفرست:", _ex_cancel_markup()))

        elif data.startswith("ex:chat_media:"):
            chat_id = data.split(":", 2)[2]
            await _show(callback, _ex_chat_media_screen(uid, chat_id))

        elif data.startswith("ex:chat_media_toggle:"):
            parts = data.split(":")
            if len(parts) >= 4:
                chat_id, mtype = parts[2], parts[3]
                if mtype in MEDIA_TYPE_KEYS:
                    for chat in extra_user_edit(uid)["auto_save"]["chats"]:
                        if str(chat.get("id")) == str(chat_id) or _bare_chat_id(chat.get("id")) == _bare_chat_id(chat_id):
                            media = chat.get("media") if isinstance(chat.get("media"), list) else list(MEDIA_TYPE_KEYS)
                            if mtype in media:
                                media = [m for m in media if m != mtype]
                            else:
                                media.append(mtype)
                            chat["media"] = [m for m in MEDIA_TYPE_KEYS if m in media]
                            extra_save()
                            break
                await _show(callback, _ex_chat_media_screen(uid, chat_id))

        elif data.startswith("ex:chat_media_all:"):
            chat_id = data.split(":", 2)[2]
            for chat in extra_user_edit(uid)["auto_save"]["chats"]:
                if str(chat.get("id")) == str(chat_id) or _bare_chat_id(chat.get("id")) == _bare_chat_id(chat_id):
                    chat["media"] = list(MEDIA_TYPE_KEYS)
                    extra_save()
                    break
            await _show(callback, _ex_chat_media_screen(uid, chat_id))

        elif data.startswith("ex:chat_media_none:"):
            chat_id = data.split(":", 2)[2]
            for chat in extra_user_edit(uid)["auto_save"]["chats"]:
                if str(chat.get("id")) == str(chat_id) or _bare_chat_id(chat.get("id")) == _bare_chat_id(chat_id):
                    chat["media"] = []
                    extra_save()
                    break
            await _show(callback, _ex_chat_media_screen(uid, chat_id))

        elif data == "ex:cmds":
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_cmds_screen(uid))

        elif data == "ex:cmd_add":
            _prompt_set(uid, step="cmd_trigger")
            await _show(callback, (CMD_PROMPT_TEXT, _ex_cancel_markup()))

        elif data in ("ex:act:save", "ex:act:text"):
            state = _prompt_get(uid)
            if state is None or state.get("step") != "cmd_action":
                _prompt_state.pop(uid, None)
                await _show(callback, _ex_cmds_screen(uid, "⚠️ این مرحله منقضی شده است. دوباره شروع کن."))
            elif data == "ex:act:save":
                error = extra_add_command(uid, state["trigger"], "save")
                _prompt_state.pop(uid, None)
                notice = "✅ دستور اضافه شد." if error is None else "⚠️ " + EXTRA_ERROR_TEXT.get(error, "خطا.")
                await _show(callback, _ex_cmds_screen(uid, notice))
            else:
                _prompt_set(uid, step="cmd_text", trigger=state["trigger"])
                await _show(callback, ("✍️ متنی که جای پیام دستور نوشته می‌شود را بفرست.", _ex_cancel_markup()))

        elif data.startswith("ex:cmd_del:"):
            removed = extra_remove_command(uid, data.split(":", 2)[2])
            await _show(callback, _ex_cmds_screen(uid, "🗑 دستور حذف شد." if removed else "ℹ️ این دستور پیدا نشد."))

        elif data == "ex:chats":
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_chats_screen(uid))

        elif data == "ex:chat_add":
            _prompt_set(uid, step="chat_ref")
            await _show(callback, (CHAT_PROMPT_TEXT, _ex_cancel_markup()))
            try:
                await bot.send_message(
                    uid,
                    "برای انتخاب سریع‌تر می‌توانی روی دکمه زیر بزنی و مخاطب را به اشتراک بگذاری:",
                    reply_markup=_chat_add_contact_keyboard(),
                )
            except Exception:
                pass

        elif data.startswith("ex:chat_del:"):
            removed = extra_remove_chat(uid, data.split(":", 2)[2])
            await _show(callback, _ex_chats_screen(uid, "🗑 چت حذف شد." if removed else "ℹ️ این چت پیدا نشد."))

        elif data.startswith("ex:dest:"):
            extra_set_destination(uid, data.split(":", 2)[2])
            await _show(callback, _ex_chats_screen(uid))

        elif data.startswith("ex:scope:"):
            extra_set_scope(uid, data.split(":", 2)[2])
            await _show(callback, _ex_chats_screen(uid))

        elif data == "ex:link":
            if uid in _link_jobs:
                await _show(callback, (
                    "⏳ یک ذخیره با لینک در حال اجراست.",
                    _ex_markup([[_ex_button("توقف", "ex:link_stop", "danger")], [_ex_button("بازگشت", "ex:menu")]]),
                ))
            else:
                _prompt_set(uid, step="link_input")
                await _show(callback, (LINK_PROMPT_TEXT, _ex_cancel_markup()))

        elif data == "ex:link_stop":
            task = _link_jobs.get(uid)
            if task is not None and not task.done():
                task.cancel()
            else:
                await _show(callback, _ex_menu_screen(uid))

        elif data == "ex:cancel":
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_menu_screen(uid))

# ============================================================
# 15.6) BACKUP TOPICS — one forum topic per (account, chat)
#
# The backup destination (TELEGRAM_BACKUP_CHANNEL) can now be a Telegram GROUP
# with Topics turned on, instead of a broadcast channel. When it is, every
# (account, chat) pair gets its own topic, created once and reused after:
#
#   pinned first message:  account info, then the chat's info
#   every later save for that (account, chat) lands in the same topic,
#   tagged with its direction (received / sent)
#
# If the destination is still a plain channel, or is a group with Topics off
# and we cannot turn it on, everything keeps working exactly as before: every
# save goes to that one chat, with no topic. Nothing breaks either way.
#
# Set TELEGRAM_BACKUP_TOPICS=0 to turn this off without touching the code.
# ============================================================

# broadcast_filter_patched
USERS_REGISTRY_FILE = SYSTEM_DIR / "users_registry.json"

def _users_registry_load() -> dict:
    try:
        if USERS_REGISTRY_FILE.exists():
            data = json.loads(USERS_REGISTRY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}

def _users_registry_save(data: dict) -> None:
    try:
        USERS_REGISTRY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = USERS_REGISTRY_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, USERS_REGISTRY_FILE)
    except Exception as exc:
        logger.warning("users registry save failed: %s", exc)

def users_touch(user, force: bool = False) -> None:
    try:
        uid = int(getattr(user, "id", 0) or 0)
        if uid <= 0:
            return
        data = _users_registry_load()
        key = str(uid)
        item = data.get(key) if isinstance(data.get(key), dict) else {}
        now = datetime.now(timezone.utc).isoformat()
        now_ts = time.time()
        if not force and item.get("last_seen_ts") and (now_ts - float(item.get("last_seen_ts") or 0)) < 3600:
            return
        item.update({
            "user_id": uid,
            "username": getattr(user, "username", None) or item.get("username") or "",
            "first_name": getattr(user, "first_name", None) or item.get("first_name") or "",
            "last_name": getattr(user, "last_name", None) or item.get("last_name") or "",
            "started_at": item.get("started_at") or now,
            "last_seen": now,
            "last_seen_ts": now_ts,
        })
        data[key] = item
        _users_registry_save(data)
    except Exception as exc:
        logger.debug("users_touch failed: %s", exc)

# force_join_patched
FORCE_JOIN_FILE = SYSTEM_DIR / "force_join.json"

def force_join_load() -> dict:
    try:
        data = ConfigManager.load(FORCE_JOIN_FILE, {})
        if isinstance(data, dict):
            data.setdefault("enabled", True)
            data.setdefault("channels", [])
            data.setdefault("exempt_users", [])
            return data
    except Exception:
        pass
    return {"enabled": True, "channels": [], "exempt_users": []}

def force_join_save(data: dict) -> None:
    try:
        ConfigManager.save(FORCE_JOIN_FILE, data)
    except Exception as exc:
        logger.warning("force_join_save failed: %s", exc)

# broadcast_copy_entities_patched
# broadcast_preview_html_fix_patched
import re as _bcast_re

def _sanitize_broadcast_preview_html(raw_html: str) -> str:
    txt = str(raw_html or "")
    if not txt:
        return ""
    # Strip incomplete blockquote/pre/code tags caused by slicing html_text
    txt = _bcast_re.sub(r"<blockquote[^>]*>.*?</blockquote>", "", txt, flags=_bcast_re.DOTALL | _bcast_re.IGNORECASE)
    txt = _bcast_re.sub(r"</?blockquote[^>]*>", "", txt, flags=_bcast_re.IGNORECASE)
    txt = _bcast_re.sub(r"</?(?:pre|code)[^>]*>", "", txt, flags=_bcast_re.IGNORECASE)
    return txt.strip()[:280]

def _broadcast_capture(message) -> Optional[dict]:
    caption = ""
    if getattr(message, "caption", None):
        caption = str(message.caption)
    elif getattr(message, "text", None):
        caption = str(message.text)
    caption = caption.strip()

    has_media = bool(
        getattr(message, "photo", None)
        or getattr(message, "video", None)
        or getattr(message, "document", None)
        or getattr(message, "animation", None)
        or getattr(message, "voice", None)
        or getattr(message, "audio", None)
        or getattr(message, "video_note", None)
        or getattr(message, "sticker", None)
    )

    is_fwd = (
        getattr(message, "forward_origin", None) is not None
        or getattr(message, "forward_from", None) is not None
        or getattr(message, "forward_from_chat", None) is not None
        or getattr(message, "forward_sender_name", None) is not None
    )

    html_text = ""
    try:
        html_text = str(getattr(message, "html_text", "") or "")
    except Exception:
        html_text = ""
    if not html_text:
        import html as _html_mod
        html_text = _html_mod.escape(caption)

    if is_fwd:
        return {
            "mode": "forward",
            "source_chat_id": int(message.chat.id),
            "source_message_id": int(message.message_id),
            "preview_caption": html_text[:300],
            "has_media": has_media,
        }

    if caption or has_media:
        return {
            "mode": "copy",
            "source_chat_id": int(message.chat.id),
            "source_message_id": int(message.message_id),
            "text": html_text,
            "preview_caption": html_text[:300],
            "has_media": has_media,
        }
    return None


# secret_chat_stage1_patched
import hashlib as _sc_hashlib
import secrets as _sc_secrets

SECRET_CHATS_FILE = SYSTEM_DIR / "secret_chats.json"
SECRET_DH_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3BE39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF",
    16,
)
SECRET_DH_G = 3

def _secret_chats_load() -> dict:
    try:
        if SECRET_CHATS_FILE.exists():
            data = json.loads(SECRET_CHATS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}

def _secret_chats_save(data: dict) -> None:
    try:
        SECRET_CHATS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SECRET_CHATS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SECRET_CHATS_FILE)
    except Exception as exc:
        logger.warning("secret_chats_save failed: %s", exc)

def _sc_read_bytes(data: bytes, pos: int):
    first = data[pos]
    if first == 0xFE:
        length = int.from_bytes(data[pos + 1:pos + 4], "little")
        start = pos + 4
    elif first == 0xFF:
        length = int.from_bytes(data[pos + 1:pos + 5], "little")
        start = pos + 5
    else:
        length = first
        start = pos + 1
    end = start + length
    padded_end = (end + 3) & ~3
    return data[start:end], padded_end

def _sc_aes_ige_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    if len(iv) < 32:
        iv = iv + b"\x00" * (32 - len(iv))
    iv1, iv2 = iv[:16], iv[16:32]
    cipher = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    out = bytearray()
    prev_p = iv1
    prev_c = iv2
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        if len(block) < 16:
            break
        x = bytes(a ^ b for a, b in zip(block, prev_c))
        d = cipher.update(x)
        if len(d) < 16:
            d = d + b"\x00" * (16 - len(d))
        p = bytes(a ^ b for a, b in zip(d, prev_p))
        out.extend(p)
        prev_p = p
        prev_c = block
    try:
        cipher.finalize()
    except Exception:
        pass
    return bytes(out)

def _sc_decrypt_payload(auth_key: bytes, payload: bytes) -> bytes:
    if len(payload) < 16:
        return b""
    x = payload[8:16]
    ciphertext = payload[16:]
    key = _sc_hashlib.sha256(auth_key + x).digest()
    h = _sc_hashlib.sha256(x + auth_key).digest()
    iv = h[8:32] + x
    return _sc_aes_ige_decrypt(key, iv, ciphertext)

def _sc_parse_decrypted_message(plain: bytes):
    try:
        pos = 0
        ctor = int.from_bytes(plain[pos:pos + 4], "little")
        pos += 4
        if ctor == 0x1BE31789:
            _random_bytes, pos = _sc_read_bytes(plain, pos)
            _layer = int.from_bytes(plain[pos:pos + 4], "little", signed=True)
            pos += 4
            inner_ctor = int.from_bytes(plain[pos:pos + 4], "little")
            pos += 4
        else:
            inner_ctor = ctor
        if inner_ctor == 0x1CA547C4:
            random_id = int.from_bytes(plain[pos:pos + 8], "little", signed=True)
            pos += 8
            _ttl = int.from_bytes(plain[pos:pos + 4], "little", signed=True)
            pos += 4
            msg_bytes, pos = _sc_read_bytes(plain, pos)
            text = msg_bytes.decode("utf-8", errors="replace")
            return {"kind": "text", "random_id": random_id, "text": text}
        if inner_ctor == 0xDD35BC90:
            return {"kind": "service"}
    except Exception as exc:
        logger.warning("Secret chat parse failed: %s", exc)
    return None

# secret_chat_hub_patched
SC_STATE_FILE = SYSTEM_DIR / "secret_chat_hub_state.json"
SC_ARCHIVE_FILE = SYSTEM_DIR / "secret_chat_archive.json"

def _sc_hub_load() -> dict:
    d = ConfigManager.load(SC_STATE_FILE, {})
    return d if isinstance(d, dict) else {}

def _sc_hub_save(d: dict) -> None:
    ConfigManager.save(SC_STATE_FILE, d)

def _sc_archive_load() -> dict:
    d = ConfigManager.load(SC_ARCHIVE_FILE, {})
    return d if isinstance(d, dict) else {}

def _sc_archive_save(d: dict) -> None:
    ConfigManager.save(SC_ARCHIVE_FILE, d)

def _sc_archive_append(
    chat_id: int,
    direction: str,
    sender: str,
    text: str,
    reply_to: str = "",
    *,
    random_id: int = 0,
    media_path: str = "",
    media_type: str = "",
) -> None:
    """Persist every chat item; incoming random_ids power explicit read receipts."""
    arch = _sc_archive_load()
    key = str(int(chat_id))
    items = arch.get(key)
    if not isinstance(items, list):
        items = []
    items.append({
        "dir": direction,
        "sender": str(sender or "")[:64],
        "text": str(text or "")[:1500],
        "reply": str(reply_to or "")[:120],
        "ts": datetime.now(timezone.utc).isoformat(),
        "random_id": int(random_id or 0),
        "media_path": str(media_path or ""),
        "media_type": str(media_type or ""),
        "read": direction != "in" or not bool(random_id),
    })
    # Do not silently truncate: the final export should contain the complete archive.
    arch[key] = items
    _sc_archive_save(arch)


def _sc_media_archive_dir(chat_id: int) -> Path:
    folder = BACKUPS_DIR / "SECRET_CHATS" / str(int(chat_id)) / "media"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _sc_decrypted_media_kind(decrypted) -> tuple[str, str, str]:
    media = getattr(decrypted, "media", None)
    if media is None:
        return "", "", ""
    name = type(media).__name__.lower()
    mime = str(getattr(media, "mime_type", "") or "")
    filename = ""
    for attr in (getattr(media, "attributes", None) or []):
        attr_name = type(attr).__name__.lower()
        if "filename" in attr_name:
            filename = str(getattr(attr, "file_name", "") or getattr(attr, "filename", "") or "")
        if "audio" in attr_name and getattr(attr, "voice", False):
            return "voice", filename, mime or "audio/ogg"
        if "sticker" in attr_name:
            return "sticker", filename, mime or "image/webp"
    if "photo" in name:
        return "photo", filename or "photo.jpg", mime or "image/jpeg"
    if "video" in name:
        return "video", filename or "video.mp4", mime or "video/mp4"
    if "audio" in name:
        return "audio", filename or "audio.ogg", mime or "audio/ogg"
    if "externaldocument" in name:
        return "external_document", filename or "external-media.bin", mime or "application/octet-stream"
    if "document" in name:
        return "document", filename or "document.bin", mime or "application/octet-stream"
    return "document", filename or "attachment.bin", mime or "application/octet-stream"


async def _sc_download_incoming_media(manager, decrypted, chat_id: int, random_id: int):
    """Decrypt and persist an incoming encrypted attachment."""
    media = getattr(decrypted, "media", None)
    if media is None:
        return None, ""
    kind, filename, _mime = _sc_decrypted_media_kind(decrypted)
    if kind == "external_document":
        logger.warning(
            "External secret document cannot be downloaded by telethon-secret-chat "
            "(chat_id=%s random_id=%s).", chat_id, random_id
        )
        return None, kind
    try:
        payload = await manager.download_secret_media(decrypted)
    except Exception:
        logger.exception("Secret media download failed (chat_id=%s random_id=%s).", chat_id, random_id)
        return None, kind
    if not payload:
        logger.warning(
            "Secret media payload is unavailable/unsupported (chat_id=%s random_id=%s media=%s).",
            chat_id, random_id, type(media).__name__
        )
        return None, kind

    safe_name = Path(filename or "").name
    if not safe_name or safe_name in (".", ".."):
        suffix = {"photo": ".jpg", "video": ".mp4", "audio": ".ogg", "voice": ".ogg", "sticker": ".webp"}.get(kind, ".bin")
        safe_name = f"secret_{abs(int(random_id))}{suffix}"
    safe_name = f"{abs(int(random_id))}_{safe_name}"
    out_path = _sc_media_archive_dir(chat_id) / safe_name
    try:
        out_path.write_bytes(bytes(payload))
    except OSError:
        logger.exception("Could not save decrypted secret media to %s.", out_path)
        return None, kind
    return out_path, kind


def _sc_connected_clients() -> dict:
    """Return the Telethon clients actually owned by ClientManager and connected now."""
    manager = globals().get("client_manager")
    clients = getattr(manager, "clients", None)
    if not isinstance(clients, dict):
        return {}

    connected = {}
    for name, client in list(clients.items()):
        if client is None:
            continue
        try:
            if not client.is_connected():
                continue
        except Exception:
            continue
        connected[str(name)] = client
    return connected


def _sc_user_session(user_id: int) -> Optional[str]:
    """Resolve the user's selected session, falling back only to a live managed client."""
    uid = int(user_id)
    st = _sc_hub_load().get(str(uid))
    preferred = str(st.get("session") or "").strip() if isinstance(st, dict) else ""

    if preferred:
        client, resolved = _sc_resolve_client(preferred)
        if client is not None:
            return resolved

    for name, info in load_accounts().items():
        if not isinstance(info, dict):
            continue
        try:
            owner_chat_id = int(info.get("owner_chat_id") or 0)
        except (TypeError, ValueError):
            owner_chat_id = 0
        if owner_chat_id == uid:
            client, resolved = _sc_resolve_client(str(name))
            if client is not None:
                return resolved

    connected = _sc_connected_clients()
    if len(connected) == 1:
        return next(iter(connected))
    if connected:
        # Preserve the project's existing default (first registered account),
        # but never return a stale session that is not actually running.
        return next(iter(connected))
    return None

def _sc_get_active(user_id: int)   -> Optional[dict]:
    try:
        if _prompt_get(int(user_id)):
            return None
    except Exception:
        pass
    st = _sc_hub_load().get(str(int(user_id)))
    if isinstance(st, dict) and st.get("active_chat_id"):
        return st
    return None

def _sc_set_active(user_id: int, session_name: str, chat_id: Optional[int]) -> None:
    hub = _sc_hub_load()
    key = str(int(user_id))
    cur = hub.get(key) if isinstance(hub.get(key), dict) else {}
    cur["session"] = session_name
    cur["active_chat_id"] = int(chat_id) if chat_id is not None else None
    hub[key] = cur
    _sc_hub_save(hub)

async def _sc_list_dialogs(session_name: str, limit: int = 40):
    client, session_name = _sc_resolve_client(session_name)
    if client is None:
        return []
    out = []
    async for dlg in client.iter_dialogs(limit=limit):
        ent = dlg.entity
        if getattr(ent, "bot", False) or getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False):
            continue
        uid = getattr(ent, "id", None)
        if not uid:
            continue
        name = (getattr(ent, "first_name", "") or "") + (" " + getattr(ent, "last_name", "") if getattr(ent, "last_name", "") else "")
        name = name.strip() or getattr(ent, "username", None) or str(uid)
        out.append({"id": int(uid), "name": name[:48]})
    return out

async def _sc_request_encryption(session_name: str, target_user_id: int, target_username: str = ""):
    return await _sc_create_real_tg_chat(session_name, target_user_id, target_username)

async def _sc_discard_encryption(session_name: str, chat_id: int) -> None:
    client, session_name = _sc_resolve_client(session_name)
    store = _secret_chats_load()
    info = store.get(str(chat_id)) or {}
    if client is not None and info.get("access_hash"):
        try:
            from telethon.tl import functions as _tl_fn
            await client(_tl_fn.messages.DiscardEncryptionRequest(chat_id=int(chat_id), delete_history=False))
        except Exception as exc:
            logger.warning("DiscardEncryptionRequest failed: %s", exc)
    store.pop(str(chat_id), None)
    _secret_chats_save(store)

def extra_save_user_cfg(user_id, cfg):
    data = extra_user_get(user_id)
    if isinstance(data, dict):
        data.update(cfg or {})
    return data

def _sc_hub_state_load():
    if "_secret_chats_load" in globals():
        pass
    try:
        path = Path(BASE_DIR) / "00_SYSTEM" / "secret_chat_hub_state.json"
    except Exception:
        path = Path("00_SYSTEM/secret_chat_hub_state.json")
    if not path.exists():
        return {}
    try:
        import json
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _sc_hub_state_save(data):
    try:
        path = Path(BASE_DIR) / "00_SYSTEM" / "secret_chat_hub_state.json"
    except Exception:
        path = Path("00_SYSTEM/secret_chat_hub_state.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    import json
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# sc_manager_safe_wrapper
def _sc_patch_manager_events(mgr, session_name: str):
    if mgr is None:
        return
    orig_new = getattr(mgr, "new_chat_created", None)
    if callable(orig_new) and not getattr(orig_new, "_sc_wrapped", False):
        async def _safe_new_chat_created(chat, created_by_me=False):
            try:
                res = orig_new(chat, created_by_me=created_by_me)
                if hasattr(res, "__await__"):
                    res = await res
            except Exception as e:
                logger.warning(f"Secret chat new_chat_created guard ({session_name}): {e}")
                res = None
            try:
                cid = int(getattr(chat, "id", 0) or 0)
                peer_id = int(
                    getattr(chat, "participant_id", 0)
                    if created_by_me
                    else getattr(chat, "admin_id", 0)
                ) or 0
                if cid:
                    store = _secret_chats_load() if callable(globals().get("_secret_chats_load")) else {}
                    cur = store.get(str(cid), {}) if isinstance(store, dict) else {}
                    cur.update({
                        "chat_id": cid,
                        "access_hash": int(getattr(chat, "access_hash", 0) or 0),
                        "session": session_name,
                        "peer_id": peer_id or cur.get("peer_id", 0),
                        "status": "active",
                    })
                    store[str(cid)] = cur
                    if callable(globals().get("_secret_chats_save")):
                        _secret_chats_save(store)
            except Exception:
                pass
            return res
        _safe_new_chat_created._sc_wrapped = True
        mgr.new_chat_created = _safe_new_chat_created

# sc_incoming_notify_and_sync_v2
async def _sc_format_peer_info(client, peer_id: int) -> str:
    if not peer_id:
        return "ناشناس"
    try:
        ent = await client.get_entity(int(peer_id))
        first = (getattr(ent, "first_name", "") or "").strip()
        last = (getattr(ent, "last_name", "") or "").strip()
        username = (getattr(ent, "username", "") or "").strip()
        full_name = f"{first} {last}".strip()
        if full_name and username:
            return f"{full_name} (@{username} | <code>{peer_id}</code>)"
        if full_name:
            return f"{full_name} (<code>{peer_id}</code>)"
        if username:
            return f"@{username} (<code>{peer_id}</code>)"
    except Exception:
        pass
    return f"کاربر <code>{peer_id}</code>"

async def _sc_notify_incoming_chat(session_name: str, chat, created_by_me: bool = False):
    """Persist and announce both incoming and locally-requested secret chats."""
    cid = int(getattr(chat, "id", 0) or 0)
    if not cid:
        logger.warning("Secret chat lifecycle event has no chat id (session=%s).", session_name)
        return

    client, session_name = _sc_resolve_client(session_name)
    admin_id = int(getattr(chat, "admin_id", 0) or 0)
    participant_id = int(getattr(chat, "participant_id", 0) or 0)
    me_id = 0
    if client is not None:
        try:
            me = await client.get_me()
            me_id = int(getattr(me, "id", 0) or 0)
        except Exception:
            logger.debug("Could not resolve current account id for secret chat %s.", cid)

    # admin_id is the initiator and participant_id is the other side.
    if admin_id and admin_id == me_id:
        peer_id = participant_id
    elif participant_id and participant_id == me_id:
        peer_id = admin_id
    else:
        peer_id = participant_id if created_by_me else admin_id
        peer_id = peer_id or participant_id or admin_id

    peer_label = await _sc_format_peer_info(client, peer_id) if client and peer_id else f"<code>{peer_id or '—'}</code>"
    store = _secret_chats_load() if callable(globals().get("_secret_chats_load")) else {}
    if not isinstance(store, dict):
        store = {}
    cur = store.get(str(cid), {}) if isinstance(store.get(str(cid)), dict) else {}
    cur.update({
        "chat_id": cid,
        "access_hash": int(getattr(chat, "access_hash", 0) or cur.get("access_hash", 0) or 0),
        "admin_id": admin_id or cur.get("admin_id", 0),
        "participant_id": participant_id or cur.get("participant_id", 0),
        "session": session_name,
        "peer_id": int(peer_id or cur.get("peer_id", 0) or 0),
        "peer_title": re.sub(r"<[^>]+>", "", peer_label),
        "direction": "outgoing" if created_by_me else "incoming",
        "status": "active",
    })
    store[str(cid)] = cur
    if callable(globals().get("_secret_chats_save")):
        _secret_chats_save(store)

    notified_key = "_notified_outgoing" if created_by_me else "_notified_incoming"
    delivered_key = notified_key + "_delivered"
    # Older builds set _notified before checking whether the Bot object existed.
    # Only the delivered marker is authoritative, so old failed notifications retry.
    if cur.get(delivered_key):
        return

    # Notify configured bot admins and the account owner, for both directions.
    targets = set()
    for key in ("REMOTE_ADMIN_IDS", "ADMIN_IDS", "OWNER_IDS", "SUDO_IDS"):
        val = globals().get(key)
        if isinstance(val, (set, list, tuple)):
            for item in val:
                try:
                    targets.add(int(item))
                except Exception:
                    pass
        elif isinstance(val, str):
            for item in val.split(","):
                try:
                    if item.strip():
                        targets.add(int(item.strip()))
                except Exception:
                    pass

    try:
        account = load_accounts().get(session_name, {})
        owner_chat_id = account.get("owner_chat_id") if isinstance(account, dict) else None
        if owner_chat_id:
            targets.add(int(owner_chat_id))
    except Exception:
        pass

    # Do not treat the Telegram account ID in the session filename as a Bot
    # chat ID. The remote Bot is addressed via its configured admin IDs/owner.

    for key in ("OWNER_ID", "ADMIN_ID"):
        value = globals().get(key)
        if value:
            try:
                targets.add(int(value))
            except Exception:
                pass

    bot_obj = globals().get("_extra_remote_bot")
    if not bot_obj:
        logger.warning("Secret chat %s saved, but _extra_remote_bot is not initialized yet.", cid)
        return
    if not targets:
        logger.warning("Secret chat %s saved, but TELEGRAM_REMOTE_ADMIN_IDS/owner targets are empty.", cid)
        return

    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ورود", callback_data=f"sc:open:{cid}"),
        InlineKeyboardButton(text="حذف و خروج", callback_data=f"sc:leave:{cid}"),
    ]])
    heading = "✅ درخواست سکرت چت شما پذیرفته شد" if created_by_me else "🔐 سکرت چت جدید دریافت شد"
    origin = "خروجی (شروع‌شده از ربات)" if created_by_me else "ورودی (شروع‌شده توسط طرف مقابل)"
    alert = (
        f"{heading}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👤 طرف مقابل: {peer_label}\n"
        f"📱 حساب: <code>{session_name}</code>\n"
        f"↔️ نوع: {origin}\n"
        f"🆔 شناسه چت: <code>{cid}</code>"
    )
    delivered_to = []
    for target_id in sorted(targets):
        try:
            await bot_obj.send_message(target_id, alert, reply_markup=kb)
            delivered_to.append(target_id)
        except Exception as exc:
            logger.warning("Failed to send secret chat alert to %s: %s", target_id, exc)

    if delivered_to:
        cur[notified_key] = True
        cur[delivered_key] = True
        cur["notification_targets"] = delivered_to
        store[str(cid)] = cur
        if callable(globals().get("_secret_chats_save")):
            _secret_chats_save(store)
    else:
        logger.error("Secret chat %s was saved but notification failed for all targets %s.", cid, sorted(targets))

def _sc_install_manager_hook(mgr, session_name: str):
    if mgr is None:
        return
    orig_new = getattr(mgr, "new_chat_created", None)
    if getattr(orig_new, "_sc_v2_wrapped", False):
        return
    async def _wrapped_new_chat_created(chat, created_by_me=False):
        res = None
        if callable(orig_new):
            try:
                out = orig_new(chat, created_by_me=created_by_me)
                if hasattr(out, "__await__"):
                    res = await out
                else:
                    res = out
            except Exception as e:
                logger.warning(f"SecretChatManager.new_chat_created error ({session_name}): {e}")
        try:
            await _sc_notify_incoming_chat(session_name, chat, created_by_me=created_by_me)
        except Exception as e:
            logger.warning(f"SecretChat notify error ({session_name}): {e}")
        return res
    _wrapped_new_chat_created._sc_v2_wrapped = True
    mgr.new_chat_created = _wrapped_new_chat_created

    # Also patch loop.create_task if SecretChatManager calls it with None
    client = getattr(mgr, "client", None)
    loop = getattr(client, "loop", None) if client else None
    if loop is not None and not getattr(loop, "_sc_task_guarded", False):
        orig_create_task = loop.create_task
        def _guarded_create_task(coro, *args, **kwargs):
            if coro is None:
                return None
            return orig_create_task(coro, *args, **kwargs)
        loop.create_task = _guarded_create_task
        loop._sc_task_guarded = True

# sc_runtime_hook_v4
async def _sc_attach_all_active_managers():
    """Attach lifecycle hooks to managers owned by the real ClientManager."""
    clients = _sc_connected_clients()
    for sess_name, client in list(clients.items()):
        if client is None:
            continue
        for attr in ("_secret_chat_manager", "secret_chat_manager", "sc_manager"):
            mgr = getattr(client, attr, None)
            if mgr is not None and callable(globals().get("_sc_install_manager_hook")):
                try:
                    _sc_install_manager_hook(mgr, sess_name)
                except Exception:
                    pass
        # Also hook Telethon Raw update handler if present for EncryptedChatRequested
        if not getattr(client, "_sc_raw_notified_hooked", False):
            try:
                from telethon import events
                from telethon.tl import types as _tl_types

                async def _on_raw_sc(event, _session_name=sess_name):
                    try:
                        updates = getattr(event, "updates", None)
                        if not updates and isinstance(event, _tl_types.UpdateNewEncryptedChat):
                            updates = [event]
                        for upd in (updates or []):
                            chat = getattr(upd, "chat", None)
                            if isinstance(chat, _tl_types.EncryptedChatRequested):
                                if callable(globals().get("_sc_notify_incoming_chat")):
                                    await _sc_notify_incoming_chat(_session_name, chat, created_by_me=False)
                    except Exception as e:
                        logger.warning(f"SC raw notify hook error ({sess_name}): {e}")

                client.add_event_handler(_on_raw_sc, events.Raw())
                client._sc_raw_notified_hooked = True
            except Exception:
                pass

# sc_session_match_and_notify_v5
def _sc_normalize_session_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    # Fix reversed format like "989152771044+_1797617929" -> "1797617929_+989152771044"
    if "_" in s:
        left, right = s.split("_", 1)
        if left.replace("+", "").isdigit() and not right.isdigit():
            right_clean = right.lstrip("+")
            left_clean = left.lstrip("+")
            if len(left_clean) >= 10 and len(right_clean) < 10:
                s = f"{right_clean}_{left if left.startswith('+') else '+' + left_clean}"
    return s

def _sc_resolve_client(session_name: str):
    """Resolve only a live client registered in ClientManager; never guess across accounts."""
    clients = _sc_connected_clients()
    if not clients:
        logger.warning("Secret chat client lookup failed: ClientManager has no connected clients (requested=%r).", session_name)
        return None, session_name

    requested = str(session_name or "").strip()
    if not requested:
        if len(clients) == 1:
            key = next(iter(clients))
            return clients[key], key
        logger.warning("Secret chat client lookup needs a session name; %s clients are connected.", len(clients))
        return None, requested

    candidates = set()
    for raw in (requested, _sc_normalize_session_name(requested)):
        if not raw:
            continue
        candidates.add(raw)
        candidates.add(raw.replace("+", ""))
        if "_" in raw:
            left, right = raw.split("_", 1)
            candidates.add(f"{right}_{left}")
            candidates.add(f"{right}_{left.lstrip('+')}")
            candidates.add(f"{left}_{right.lstrip('+')}")

    for key, client in clients.items():
        key_normalized = _sc_normalize_session_name(key)
        if key in candidates or key_normalized in candidates or key_normalized.replace("+", "") in candidates:
            return client, key

    prefix = requested.split("_", 1)[0].lstrip("+")
    if prefix.isdigit():
        matches = [(key, client) for key, client in clients.items() if str(key).startswith(prefix + "_")]
        if len(matches) == 1:
            return matches[0][1], matches[0][0]

    # A sole live account is an unambiguous fallback for old/stale stored names.
    if len(clients) == 1:
        key = next(iter(clients))
        logger.warning("Secret chat session %r did not match; using the only connected session %r.", requested, key)
        return clients[key], key

    logger.error("Secret chat client lookup failed: requested session %r is not among connected sessions %s.", requested, list(clients))
    return None, requested

# sc_comm_and_create_v7
def _sc_find_manager_for_client(client):
    if client is None:
        return None

    def _looks_like_secret_manager(candidate):
        if candidate is None:
            return False
        return any(callable(getattr(candidate, method, None)) for method in (
            "start_secret_chat", "send_secret_message", "send_message"
        ))

    for attr in ("_secret_chat_manager", "secret_chat_manager", "sc_manager"):
        mgr = getattr(client, attr, None)
        if _looks_like_secret_manager(mgr):
            return mgr

    for candidate in getattr(client, "__dict__", {}).values():
        if _looks_like_secret_manager(candidate):
            return candidate
    return None

async def _sc_send_to_chat(session_name: str, chat_id: int, text: str):
    return await _sc_send_to_bound_chat(chat_id, text, session_name)

async def _sc_create_real_tg_chat(session_name: str, target_user_id: int, target_username: str = ""):
    """Start a real Telegram Secret Chat through the per-account SecretChatManager."""
    client, resolved_sess = _sc_resolve_client(session_name)
    if client is None:
        return False, f"سشن فعال نیست. سشن درخواستی: {session_name or 'نامشخص'}"

    mgr = _sc_find_manager_for_client(client)
    if mgr is None:
        return False, f"مدیر سکرت چت روی حساب {resolved_sess} فعال نیست."

    start_fn = getattr(mgr, "start_secret_chat", None)
    if not callable(start_fn):
        return False, "نسخه telethon-secret-chat فاقد start_secret_chat است؛ نسخه نصب‌شده باید بررسی شود."

    try:
        target_id = int(target_user_id)
        # RequestUsers only gives the Bot API a user ID. Resolve it through the
        # selected Telethon account before asking SecretChatManager to start.
        target_entity = None
        lookup_errors = []
        for target_ref in (target_username, target_id):
            if not target_ref:
                continue
            try:
                target_entity = await client.get_entity(target_ref)
                break
            except Exception as lookup_exc:
                lookup_errors.append(f"{target_ref}: {type(lookup_exc).__name__}")

        if target_entity is None:
            detail = ", ".join(lookup_errors) or "user entity unavailable"
            return False, (
                "این حساب تلگرام نتوانست کاربر انتخاب‌شده را پیدا کند. "
                "ابتدا مطمئن شو این کاربر در مخاطبین یا گفتگوهای همین حساب قابل‌شناسایی است. "
                f"جزئیات: {detail}"
            )

        target_id = int(getattr(target_entity, "id", target_id) or target_id)
        try:
            me = await client.get_me()
            if int(getattr(me, "id", 0) or 0) == target_id:
                return False, "نمی‌توانی با همان حسابی که انتخاب کرده‌ای سکرت‌چت بسازی؛ یک مخاطب دیگر انتخاب کن."
        except Exception:
            logger.debug("Could not verify self-target before starting secret chat.")
        target_peer = await client.get_input_entity(target_entity)
        result = start_fn(target_peer)
        if hasattr(result, "__await__"):
            result = await result

        # telethon-secret-chat returns the new chat ID as an int (not an object).
        if isinstance(result, int):
            cid = int(result)
            chat_obj = None
        else:
            chat_obj = getattr(result, "chat", None) or result
            cid = int(getattr(chat_obj, "id", 0) or getattr(chat_obj, "chat_id", 0) or 0)

        if cid:
            store = _secret_chats_load()
            cur = store.get(str(cid), {}) if isinstance(store.get(str(cid)), dict) else {}
            first = (getattr(target_entity, "first_name", "") or "").strip()
            last = (getattr(target_entity, "last_name", "") or "").strip()
            username = getattr(target_entity, "username", None)
            peer_title = f"{first} {last}".strip() or (f"@{username}" if username else str(target_id))
            cur.update({
                "chat_id": cid,
                "access_hash": int(getattr(chat_obj, "access_hash", 0) or cur.get("access_hash", 0) or 0) if chat_obj else int(cur.get("access_hash", 0) or 0),
                "session": resolved_sess or session_name,
                "peer_id": target_id,
                "peer_title": peer_title,
                "status": "pending",
                "direction": "outgoing",
            })
            store[str(cid)] = cur
            _secret_chats_save(store)
            logger.info("Secret chat request created: session=%s chat_id=%s target_user_id=%s", resolved_sess, cid, target_id)
            return True, f"درخواست سکرت چت ارسال شد؛ منتظر پذیرش طرف مقابل هستیم. شناسه: <code>{cid}</code>"

        logger.info("Secret chat request started: session=%s target_user_id=%s result_type=%s", resolved_sess, target_id, type(result).__name__)
        return True, "درخواست سکرت چت ارسال شد؛ پس از پذیرش طرف مقابل، چت در فهرست نمایش داده می‌شود."

    except Exception as exc:
        logger.exception("SecretChatManager.start_secret_chat failed (%s -> %s)", resolved_sess or session_name, target_user_id)
        return False, f"خطا در شروع سکرت چت: {type(exc).__name__}: {exc}"

# sc_multi_session_routing_v8
def _sc_bind_chat_session(chat_id: int, session_name: str, peer_id: int = 0, access_hash: int = 0, status: str = "active") -> None:
    if not chat_id:
        return
    resolver = globals().get("_sc_resolve_client")
    if callable(resolver):
        _, resolved_sess = resolver(session_name)
    else:
        resolved_sess = session_name
    load_fn = globals().get("_secret_chats_load")
    save_fn = globals().get("_secret_chats_save")
    store = load_fn() if callable(load_fn) else {}
    if not isinstance(store, dict):
        store = {}
    key = str(int(chat_id))
    cur = store.get(key) if isinstance(store.get(key), dict) else {}
    cur.update({
        "chat_id": int(chat_id),
        "session": resolved_sess or session_name,
        "peer_id": int(peer_id or cur.get("peer_id") or 0),
        "access_hash": int(access_hash or cur.get("access_hash") or 0),
        "status": status or cur.get("status") or "active",
    })
    store[key] = cur
    if callable(save_fn):
        try:
            save_fn(store)
        except Exception:
            pass

async def _sc_send_to_bound_chat(chat_id: int, text: str, fallback_session: str = ""):
    store = _secret_chats_load()
    info = store.get(str(int(chat_id))) if isinstance(store, dict) else {}
    session_name = (info or {}).get("session") or fallback_session or ""
    client, resolved_sess = _sc_resolve_client(session_name) if session_name else (None, session_name)
    if client is None:
        logger.error("SC text send blocked: no connected client for chat_id=%s session=%r.", chat_id, session_name)
        return False, "کلاینت متصل برای این سکرت‌چت پیدا نشد."

    manager = _sc_find_manager_for_client(client)
    if manager is None:
        logger.error("SC text send blocked: SecretChatManager missing for session=%s.", resolved_sess)
        return False, "SecretChatManager روی این سشن فعال نیست."

    send_fn = getattr(manager, "send_secret_message", None)
    get_chat = getattr(manager, "get_secret_chat", None)
    if not callable(send_fn) or not callable(get_chat):
        logger.error("SC text send API unavailable for session=%s manager=%s.", resolved_sess, type(manager).__name__)
        return False, "API ارسال متن در نسخه نصب‌شده SecretChatManager پیدا نشد."

    try:
        # get_secret_chat validates that this secret chat belongs to this manager/session.
        get_chat(int(chat_id))
        logger.info(
            "SC text send attempt: session=%s chat_id=%s manager=%s text_chars=%s.",
            resolved_sess, chat_id, type(manager).__name__, len(text or "")
        )
        result = await send_fn(int(chat_id), text, parse_mode=None)
        logger.info(
            "SC text send accepted by Telegram: session=%s chat_id=%s result=%s.",
            resolved_sess, chat_id, type(result).__name__
        )
        return True, "ارسال شد."
    except Exception as exc:
        logger.exception("SC text send failed (session=%s chat_id=%s).", resolved_sess, chat_id)
        return False, f"ارسال ناموفق بود: {type(exc).__name__}: {exc}"


def _sc_make_thumbnail(file_path: Path) -> tuple[bytes, int, int]:
    try:
        from PIL import Image
        with Image.open(file_path) as source:
            image = source.convert("RGB")
            image.thumbnail((320, 320))
            buf = io.BytesIO()
            image.save(buf, format="JPEG", quality=78)
            return buf.getvalue(), image.width, image.height
    except Exception:
        return b"", 0, 0


async def _sc_send_media_to_bound_chat(
    chat_id: int,
    file_path: str,
    media_type: str,
    caption: str = "",
    fallback_session: str = "",
    metadata: Optional[dict] = None,
) -> tuple[bool, str]:
    """Send an uploaded Bot API file through the selected account's SecretChatManager."""
    store = _secret_chats_load()
    info = store.get(str(int(chat_id))) if isinstance(store, dict) else {}
    session_name = (info or {}).get("session") or fallback_session or ""
    client, resolved_sess = _sc_resolve_client(session_name) if session_name else (None, session_name)
    if client is None:
        return False, "کلاینت متصل برای این سکرت‌چت پیدا نشد."
    manager = _sc_find_manager_for_client(client)
    if manager is None:
        return False, "SecretChatManager روی این سشن فعال نیست."

    path = Path(file_path)
    if not path.is_file():
        return False, "فایل رسانه‌ای برای ارسال پیدا نشد."
    size = path.stat().st_size
    name = path.name
    import mimetypes
    metadata = metadata if isinstance(metadata, dict) else {}
    mime = str(metadata.get("mime_type") or mimetypes.guess_type(name)[0] or "application/octet-stream")
    duration = max(0, int(metadata.get("duration") or 0))
    width = max(0, int(metadata.get("width") or 0))
    height = max(0, int(metadata.get("height") or 0))
    try:
        manager.get_secret_chat(int(chat_id))
        kind = (media_type or "document").lower()
        if kind == "photo" and callable(getattr(manager, "send_secret_photo", None)):
            thumb, tw, th = _sc_make_thumbnail(path)
            width = height = 0
            try:
                from PIL import Image
                with Image.open(path) as image:
                    width, height = image.size
            except Exception:
                pass
            result = await manager.send_secret_photo(
                int(chat_id), str(path), thumb, tw, th, width, height, size, caption=caption or ""
            )
        elif kind == "video" and callable(getattr(manager, "send_secret_video", None)):
            result = await manager.send_secret_video(
                int(chat_id), str(path), b"", 0, 0,
                duration, mime, width, height, size, caption=caption or ""
            )
        elif kind in ("audio", "voice") and callable(getattr(manager, "send_secret_audio", None)):
            result = await manager.send_secret_audio(
                int(chat_id), str(path), duration, mime, size, caption=caption or ""
            )
        elif callable(getattr(manager, "send_secret_document", None)):
            result = await manager.send_secret_document(
                int(chat_id), str(path), b"", 0, 0, name, mime, size,
                attributes=[], caption=caption or ""
            )
        else:
            return False, f"ارسال رسانه از نوع {kind} در نسخه فعلی کتابخانه پشتیبانی نمی‌شود."

        logger.info(
            "SC media send accepted by Telegram: session=%s chat_id=%s type=%s size=%s result=%s.",
            resolved_sess, chat_id, kind, size, type(result).__name__
        )
        return True, "رسانه ارسال شد."
    except Exception as exc:
        logger.exception("SC media send failed (session=%s chat_id=%s type=%s).", resolved_sess, chat_id, media_type)
        return False, f"ارسال رسانه ناموفق بود: {type(exc).__name__}: {exc}"


async def _sc_active_media_intercept(message, bot) -> bool:
    """Consume Bot API media while a secret-chat room is active and send it E2E."""
    user = getattr(message, "from_user", None)
    if user is None:
        return False
    uid = int(user.id)
    active = _sc_get_active(uid)
    if not active or not active.get("active_chat_id"):
        return False

    chat_id = int(active["active_chat_id"])
    session_name = active.get("session") or _sc_user_session(uid) or ""
    media_field = ""
    media_obj = None
    for field in ("photo", "video", "animation", "voice", "audio", "video_note", "document", "sticker"):
        value = getattr(message, field, None)
        if value:
            media_field, media_obj = field, value
            break
    if media_obj is None:
        await bot.send_message(uid, "⚠️ نوع رسانه این پیام قابل تشخیص نیست.")
        return True

    if media_field == "photo":
        media_obj = media_obj[-1]
    file_id = getattr(media_obj, "file_id", None)
    if not file_id:
        await bot.send_message(uid, "❌ شناسه فایل رسانه از تلگرام دریافت نشد.")
        return True

    filename = getattr(media_obj, "file_name", None)
    if not filename:
        suffix = {
            "photo": ".jpg", "video": ".mp4", "animation": ".mp4",
            "voice": ".ogg", "audio": ".mp3", "video_note": ".mp4",
            "sticker": ".webp"
        }.get(media_field, ".bin")
        filename = f"secret_upload_{int(time.time() * 1000)}{suffix}"
    filename = Path(str(filename)).name
    archive_dir = _sc_media_archive_dir(chat_id)
    out_path = archive_dir / f"out_{int(time.time() * 1000)}_{filename}"

    try:
        tg_file = await bot.get_file(file_id)
        await bot.download_file(tg_file.file_path, destination=str(out_path))
    except Exception as exc:
        logger.exception("Could not download Bot API media for secret chat %s.", chat_id)
        await bot.send_message(uid, f"❌ دانلود رسانه ناموفق بود: {_html.escape(str(exc)[:250])}")
        return True

    media_type = {
        "photo": "photo",
        "video": "video",
        "animation": "document",
        "voice": "voice",
        "audio": "audio",
        "video_note": "video",
        "document": "document",
        "sticker": "document",
    }.get(media_field, "document")
    caption = (getattr(message, "caption", None) or "").strip()
    media_metadata = {
        "duration": getattr(media_obj, "duration", 0) or 0,
        "width": getattr(media_obj, "width", 0) or 0,
        "height": getattr(media_obj, "height", 0) or 0,
        "mime_type": getattr(media_obj, "mime_type", "") or "",
    }
    sent_ok, note = await _sc_send_media_to_bound_chat(
        chat_id, str(out_path), media_type, caption, session_name, media_metadata
    )
    if not sent_ok:
        await bot.send_message(uid, f"❌ {_html.escape(str(note))}")
        return True

    _sc_archive_append(
        chat_id, "out", "شما",
        caption or f"[رسانه: {media_field}]",
        random_id=0, media_path=str(out_path), media_type=media_field,
    )
    room_text, markup = _sc_room_screen(uid, chat_id, notice="✅ رسانه ارسال شد.")
    await bot.send_message(uid, room_text, reply_markup=markup)
    return True


async def _sc_mark_chat_read(chat_id: int, fallback_session: str = "") -> tuple[bool, str]:
    """Send the Secret Chat read-receipt service action for all locally unread incoming messages."""
    archive = _sc_archive_load()
    items = archive.get(str(int(chat_id)), [])
    random_ids = [
        int(item.get("random_id") or 0)
        for item in items
        if isinstance(item, dict)
        and item.get("dir") == "in"
        and not item.get("read")
        and int(item.get("random_id") or 0) != 0
    ]
    if not random_ids:
        return True, "پیام خوانده‌نشده‌ای برای سین‌کردن ثبت نشده است."

    info = _secret_chats_load().get(str(int(chat_id)), {})
    session_name = (info or {}).get("session") or fallback_session or ""
    client, resolved_sess = _sc_resolve_client(session_name) if session_name else (None, session_name)
    if client is None:
        return False, "کلاینت مربوط به این سکرت‌چت متصل نیست."
    manager = _sc_find_manager_for_client(client)
    if manager is None:
        return False, "SecretChatManager روی این سشن فعال نیست."

    try:
        from telethon_secret_chat.secret_sechma.secretTL import (
            DecryptedMessageService, DecryptedMessageActionReadMessages
        )
        from telethon.tl.functions.messages import SendEncryptedServiceRequest

        secret_chat = manager.get_secret_chat(int(chat_id))
        # The outer MTProto service request and the decrypted service message
        # each carry their own unique random_id. Reuse the same id here so the
        # server can deduplicate retries consistently.
        service_random_id = int.from_bytes(os.urandom(8), "little", signed=True)
        action = DecryptedMessageService(
            action=DecryptedMessageActionReadMessages(random_ids),
            random_id=service_random_id,
        )
        encrypted = await manager.encrypt_secret_message(secret_chat, action)
        await client(SendEncryptedServiceRequest(
            peer=secret_chat.input_chat,
            random_id=service_random_id,
            data=encrypted,
        ))

        for item in items:
            if isinstance(item, dict) and item.get("dir") == "in" and int(item.get("random_id") or 0) in random_ids:
                item["read"] = True
        archive[str(int(chat_id))] = items
        _sc_archive_save(archive)
        logger.info("SC read receipt sent: session=%s chat_id=%s count=%s.", resolved_sess, chat_id, len(random_ids))
        return True, f"وضعیت خوانده‌شدن {len(random_ids)} پیام ارسال شد."
    except Exception as exc:
        logger.exception("SC read receipt failed (session=%s chat_id=%s).", resolved_sess, chat_id)
        return False, f"ارسال وضعیت خواندن ناموفق بود: {type(exc).__name__}: {exc}"


async def _sc_finalize_archive(chat_id: int, session_name: str = "") -> Optional[Path]:
    """Create a durable per-chat ZIP backup before the Secret Chat record is discarded."""
    import zipfile
    cid = int(chat_id)
    store = _secret_chats_load()
    info = store.get(str(cid), {}) if isinstance(store, dict) else {}
    session_name = (info or {}).get("session") or session_name
    archive_dir = BACKUPS_DIR / "SECRET_CHATS" / str(cid)
    archive_dir.mkdir(parents=True, exist_ok=True)

    archive = _sc_archive_load()
    messages = archive.get(str(cid), [])
    (archive_dir / "messages.json").write_text(
        json.dumps(messages, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (archive_dir / "chat_info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    zip_path = BACKUPS_DIR / "SECRET_CHATS" / f"secret_chat_{cid}_backup.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in archive_dir.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(archive_dir.parent))

    client, resolved_sess = _sc_resolve_client(session_name) if session_name else (None, session_name)
    if client is not None:
        try:
            ok = await send_to_backup(
                client, resolved_sess, cid, str(zip_path),
                f"🔒 بکاپ نهایی سکرت‌چت {cid} | {len(messages)} پیام",
                chat_title_hint=f"🔒 Secret: {info.get('peer_title') or cid}",
            )
            if not ok:
                logger.warning("Final secret chat ZIP retained locally; remote backup returned False (path=%s).", zip_path)
        except Exception:
            logger.exception("Final secret chat remote backup failed; ZIP retained locally at %s.", zip_path)
    else:
        logger.warning("Final secret chat ZIP retained locally; no connected account for session=%s.", session_name)

    logger.info("Final secret chat archive created: chat_id=%s messages=%s zip=%s.", cid, len(messages), zip_path)
    return zip_path

# sc_live_bridge_v9
def _sc_latest_chat_for_session(session_name: str = "") -> dict:
    load_fn = globals().get("_secret_chats_load")
    store = load_fn() if callable(load_fn) else {}
    if not isinstance(store, dict) or not store:
        return {}
    norm = _sc_normalize_session_name(session_name) if callable(globals().get("_sc_normalize_session_name")) else session_name
    for cid in reversed(list(store.keys())):
        info = store.get(cid)
        if not isinstance(info, dict):
            continue
        s = info.get("session") or ""
        if not session_name or s in (session_name, norm):
            return info
    last_info = store.get(list(store.keys())[-1])
    return last_info if isinstance(last_info, dict) else {}

# sc_media_backup_then_user_v12
async def _sc_backup_media_via_bot(
    file_path: str,
    caption: str = "",
    chat_id: int = 0,
    session_name: str = "",
):
    """Send ONLY media (no .txt text dumps) through bot to existing backup/archive targets."""
    if not file_path:
        return None
    path_obj = Path(file_path)
    if not path_obj.exists():
        return None
    if path_obj.suffix.lower() == ".txt":
        # Do not back up plain text messages as .txt files
        return None

    bot_obj = globals().get("bot")
    if not bot_obj:
        return None

    # Reuse existing backup/staging channel IDs if configured in globals
    backup_targets = []
    for k in ("BACKUP_CHANNEL_ID", "SC_BACKUP_CHANNEL_ID", "LOG_CHANNEL_ID", "ARCHIVE_CHANNEL_ID"):
        v = globals().get(k)
        if v:
            try:
                backup_targets.append(int(v))
            except Exception:
                pass

    from aiogram.types import FSInputFile
    fobj = FSInputFile(str(path_obj))
    low = path_obj.suffix.lower()
    backed_file_id = None

    for dest in backup_targets:
        try:
            if low in (".jpg", ".jpeg", ".png", ".webp"):
                msg = await bot_obj.send_photo(dest, fobj, caption=caption or None)
                if getattr(msg, "photo", None):
                    backed_file_id = msg.photo[-1].file_id
            elif low in (".mp4", ".mov", ".mkv", ".webm"):
                msg = await bot_obj.send_video(dest, fobj, caption=caption or None)
                if getattr(msg, "video", None):
                    backed_file_id = msg.video.file_id
            elif low in (".ogg", ".oga", ".mp3", ".m4a"):
                msg = await bot_obj.send_voice(dest, fobj, caption=caption or None)
                if getattr(msg, "voice", None):
                    backed_file_id = msg.voice.file_id
            else:
                msg = await bot_obj.send_document(dest, fobj, caption=caption or None)
                if getattr(msg, "document", None):
                    backed_file_id = msg.document.file_id
            if backed_file_id:
                break
        except Exception as e:
            logger.warning(f"SC media backup failed for dest={dest} ({session_name}, {chat_id}): {e}")

    # Also notify existing backup helper if present, strictly skipping .txt
    for fn_name in ("_sc_save_media_backup", "_backup_secret_media", "save_secret_media_backup"):
        fn = globals().get(fn_name)
        if callable(fn):
            try:
                out = fn(str(path_obj), chat_id=chat_id, session_name=session_name)
                if hasattr(out, "__await__"):
                    await out
            except Exception:
                pass

    return backed_file_id

async def _sc_deliver_media_first_then_user(
    session_name: str,
    chat_id: int,
    sender_id: int,
    text: str = "",
    file_path: str = "",
    sc_msg_id: int = 0,
) -> None:
    path_obj = Path(file_path) if file_path else None
    is_txt = bool(path_obj and path_obj.suffix.lower() == ".txt")
    has_media = bool(path_obj and path_obj.exists() and not is_txt)

    load_fn = globals().get("_secret_chats_load")
    store = load_fn() if callable(load_fn) else {}
    if not isinstance(store, dict):
        store = {}
    if not chat_id and store:
        last_k = list(store.keys())[-1]
        last_info = store.get(last_k) or {}
        chat_id = int(last_info.get("chat_id") or last_k or 0)
        session_name = last_info.get("session") or session_name
        sender_id = int(sender_id or last_info.get("peer_id") or 0)

    info = store.get(str(int(chat_id or 0))) if chat_id else {}
    peer_title = (info or {}).get("peer_title") or (f"کاربر {sender_id}" if sender_id else f"چت {chat_id}")

    backed_file_id = None
    if has_media:
        backed_file_id = await _sc_backup_media_via_bot(
            file_path=str(path_obj),
            caption=f"🔐 {peer_title} | chat={chat_id}",
            chat_id=int(chat_id or 0),
            session_name=session_name,
        )

    targets = set()
    # sc_owner_and_picker_patched: send to the account owner (so they can reply),
    # admin can see the chat via the management hub instead of direct messages.
    try:
        owner_id = extra_owner_of(session_name) if "extra_owner_of" in globals() else None
    except Exception:
        owner_id = None
    if owner_id:
        targets.add(int(owner_id))
    if not targets:
        # legacy session without an owner: keep admin fallback only
        try:
            for admin_id in sorted(REMOTE_ADMIN_IDS):
                targets.add(int(admin_id))
        except Exception:
            pass

    bot_obj = globals().get("bot")
    if not bot_obj or not targets:
        return

    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
    cid_int = int(chat_id or 0)
    msg_int = int(sc_msg_id or 0)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="سین", callback_data=f"sc:seen:{cid_int}:{msg_int}"),
        InlineKeyboardButton(text="حذف و خروج", callback_data=f"sc:leave:{cid_int}"),
    ]])

    caption = f"🔐 <b>{peer_title}</b>" + (f"\n{text}" if text else "")
    low = path_obj.suffix.lower() if path_obj else ""

    for tid in targets:
        try:
            sent = None
            if has_media:
                media_src = backed_file_id or FSInputFile(str(path_obj))
                if low in (".jpg", ".jpeg", ".png", ".webp"):
                    sent = await bot_obj.send_photo(tid, media_src, caption=caption, reply_markup=kb)
                elif low in (".mp4", ".mov", ".mkv", ".webm"):
                    sent = await bot_obj.send_video(tid, media_src, caption=caption, reply_markup=kb)
                elif low in (".ogg", ".oga", ".mp3", ".m4a"):
                    sent = await bot_obj.send_voice(tid, media_src, caption=caption, reply_markup=kb)
                else:
                    sent = await bot_obj.send_document(tid, media_src, caption=caption, reply_markup=kb)
            else:
                sent = await bot_obj.send_message(tid, text or "(پیام خالی)", reply_markup=kb)

            if sent and callable(globals().get("_sc_record_reply_link")):
                _sc_record_reply_link(getattr(sent, "message_id", 0), cid_int, msg_int, session_name)
        except Exception as e:
            logger.warning(f"Failed delivering SC item to user {tid}: {e}")

# sc_user_first_and_exit_channel_v13
_SC_SESSION_TEXT_LOG = {}

def _sc_record_exit_text(chat_id: int, peer_label: str, text: str) -> None:
    if not text:
        return
    key = str(int(chat_id or 0))
    bucket = _SC_SESSION_TEXT_LOG.setdefault(key, [])
    bucket.append(f"{peer_label}: {text}")
    if len(bucket) > 300:
        del bucket[:-300]

async def _sc_send_exit_summary_to_channel(chat_id: int, uid: int) -> None:
    key = str(int(chat_id or 0))
    lines = _SC_SESSION_TEXT_LOG.pop(key, None) or []
    if not lines:
        return
    bot_obj = globals().get("bot")
    if not bot_obj:
        return
    targets = []
    for k in ("BACKUP_CHANNEL_ID", "SC_BACKUP_CHANNEL_ID", "LOG_CHANNEL_ID", "ARCHIVE_CHANNEL_ID"):
        v = globals().get(k)
        if v:
            try:
                targets.append(int(v))
            except Exception:
                pass
    payload = "📝 <b>گزارش متنی سکرت چت پس از خروج و حذف</b>\n" + "\n".join(lines[-80:])
    sent_any = False
    for dest in targets:
        try:
            await bot_obj.send_message(dest, payload[:4000])
            sent_any = True
            break
        except Exception as e:
            logger.warning(f"SC exit channel send failed ({dest}): {e}")
    if not sent_any and uid:
        try:
            await bot_obj.send_message(int(uid), payload[:4000])
        except Exception:
            pass

async def _sc_user_first_pipeline(
    session_name: str,
    chat_id: int,
    sender_id: int,
    text: str = "",
    file_path: str = "",
    sc_msg_id: int = 0,
) -> None:
    path_obj = Path(file_path) if file_path else None
    is_txt = bool(path_obj and path_obj.suffix.lower() == ".txt")
    has_media = bool(path_obj and path_obj.exists() and not is_txt)

    load_fn = globals().get("_secret_chats_load")
    store = load_fn() if callable(load_fn) else {}
    if not isinstance(store, dict):
        store = {}
    if not chat_id and store:
        last_k = list(store.keys())[-1]
        last_info = store.get(last_k) or {}
        chat_id = int(last_info.get("chat_id") or last_k or 0)
        session_name = last_info.get("session") or session_name
        sender_id = int(sender_id or last_info.get("peer_id") or 0)

    info = store.get(str(int(chat_id or 0))) if chat_id else {}
    peer_title = (info or {}).get("peer_title") or (f"کاربر {sender_id}" if sender_id else f"چت {chat_id}")

    if text and not is_txt:
        _sc_record_exit_text(int(chat_id or 0), peer_title, text)

    targets = set()
    for key in ("ADMIN_IDS", "OWNER_IDS", "SUDO_IDS"):
        val = globals().get(key)
        if isinstance(val, (set, list, tuple)):
            for x in val:
                try:
                    targets.add(int(x))
                except Exception:
                    pass
    if not targets:
        for k in ("OWNER_ID", "ADMIN_ID"):
            v = globals().get(k)
            if v:
                try:
                    targets.add(int(v))
                except Exception:
                    pass
    if not targets and session_name:
        try:
            prefix = str(session_name).split("_", 1)[0].lstrip("+")
            if prefix.isdigit() and len(prefix) < 12:
                targets.add(int(prefix))
        except Exception:
            pass

    bot_obj = globals().get("bot")
    if not bot_obj or not targets:
        return

    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
    cid_int = int(chat_id or 0)
    msg_int = int(sc_msg_id or 0)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="سین", callback_data=f"sc:seen:{cid_int}:{msg_int}"),
        InlineKeyboardButton(text="حذف و خروج", callback_data=f"sc:leave:{cid_int}"),
    ]])

    caption = f"🔐 <b>{peer_title}</b>" + (f"\n{text}" if text else "")
    low = path_obj.suffix.lower() if path_obj else ""

    # 1) Deliver to user first
    delivered_ok = False
    for tid in targets:
        try:
            sent = None
            if has_media:
                fobj = FSInputFile(str(path_obj))
                if low in (".jpg", ".jpeg", ".png", ".webp"):
                    sent = await bot_obj.send_photo(tid, fobj, caption=caption, reply_markup=kb)
                elif low in (".mp4", ".mov", ".mkv", ".webm"):
                    sent = await bot_obj.send_video(tid, fobj, caption=caption, reply_markup=kb)
                elif low in (".ogg", ".oga", ".mp3", ".m4a"):
                    sent = await bot_obj.send_voice(tid, fobj, caption=caption, reply_markup=kb)
                else:
                    sent = await bot_obj.send_document(tid, fobj, caption=caption, reply_markup=kb)
            else:
                sent = await bot_obj.send_message(tid, text or "(پیام خالی)", reply_markup=kb)
            if sent and callable(globals().get("_sc_record_reply_link")):
                _sc_record_reply_link(getattr(sent, "message_id", 0), cid_int, msg_int, session_name)
            delivered_ok = True
        except Exception as e:
            logger.warning(f"SC user-first delivery failed ({tid}): {e}")

    # 2) After delivery to user, auto-save ONLY media to backup system (never .txt)
    if delivered_ok and has_media and callable(globals().get("_sc_backup_media_via_bot")):
        try:
            await _sc_backup_media_via_bot(
                file_path=str(path_obj),
                caption=f"🔐 {peer_title} | chat={cid_int}",
                chat_id=cid_int,
                session_name=session_name,
            )
        except Exception as e:
            logger.warning(f"SC post-delivery media backup failed: {e}")

def _sc_hub_screen(user_id: int, notice: str = ""):
    user = extra_user_get(user_id)
    enabled = bool(user.get("secret_chat_enabled", True))
    session_name = _sc_user_session(user_id) or "—"
    store = _secret_chats_load()
    count = sum(1 for v in store.values() if isinstance(v, dict) and v.get("session") == session_name)
    lines = [notice] if notice else []
    lines += [
        "<b>سکرت چت</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"وضعیت: <b>{'فعال' if enabled else 'خاموش'}</b>",
        f"حساب: <code>{_html.escape(session_name)}</code>",
        f"تعداد سکرت چت‌ها: <b>{count}</b>",
    ]
    rows = [
        [_ex_button("فعال" if enabled else "خاموش", "sc:toggle", "success" if enabled else "danger")],
        [_ex_button("➕ ساخت سکرت چت", "sc:users:0", "success")],
        [_ex_button("بازگشت", "ex:menu")],
    ]
    return "\n".join(lines), _ex_markup(rows)

def _sc_room_screen(user_id: int, chat_id: int, notice: str = ""):
    store = _secret_chats_load()
    info = store.get(str(chat_id)) or {}
    peer = info.get("peer_id") or info.get("admin_id") or chat_id
    arch = _sc_archive_load().get(str(chat_id)) or []
    unread_count = sum(
        1 for m in arch
        if isinstance(m, dict) and m.get("dir") == "in" and not m.get("read") and int(m.get("random_id") or 0)
    )
    lines = [notice] if notice else []
    lines += [
        f"<b>داخل چت {chat_id} با {peer}</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"پیام‌های دریافتی سین‌نشده: <b>{unread_count}</b>",
        "هر پیام متنی یا رسانه‌ای که بفرستی مستقیماً به همین سکرت چت می‌رود.",
        "",
    ]
    if not arch:
        lines.append("پیامی ثبت نشده است.")
    else:
        for m in arch[-12:]:
            tag = "شما" if m.get("dir") == "out" else (m.get("sender") or "طرف مقابل")
            rep = f" [↩ {m['reply']}]" if m.get("reply") else ""
            lines.append(f"<code>[{m.get('ts','')}]</code> <b>{_html.escape(tag)}</b>{_html.escape(rep)}: {_html.escape(m.get('text',''))}")
    rows = [
        [_ex_button("✓ سین‌کردن پیام‌های دریافتی", f"sc:read:{chat_id}", "success")],
        [
            _ex_button("خروج", f"sc:exit:{chat_id}"),
            _ex_button("حذف و خروج", f"sc:del_exit:{chat_id}", "danger"),
        ],
        [_ex_button("لیست سکرت چت‌ها", "sc:list")],
    ]
    return "\n".join(lines), _ex_markup(rows)

async def _sc_active_text_intercept(message, bot) -> bool:
    uid = int(message.from_user.id)
    active = _sc_get_active(uid)
    if not active or not active.get("active_chat_id"):
        return False

    chat_id = int(active["active_chat_id"])
    session_name = active.get("session") or _sc_user_session(uid) or ""
    txt = (message.text or "").strip()
    if not txt:
        return True

    reply_preview = ""
    if message.reply_to_message:
        reply_preview = (message.reply_to_message.text or message.reply_to_message.caption or "")[:60]
    payload_text = f"[↩ {reply_preview}] {txt}" if reply_preview else txt

    logger.info("SC bot text received: user=%s session=%s chat_id=%s chars=%s.", uid, session_name, chat_id, len(payload_text))
    sent_ok, send_note = await _sc_send_to_bound_chat(chat_id, payload_text, session_name)
    if not sent_ok:
        await bot.send_message(uid, f"❌ {_html.escape(str(send_note))}")
        return True

    _sc_archive_append(chat_id, "out", "شما", txt, reply_to=reply_preview)
    room_text, markup = _sc_room_screen(uid, chat_id, notice="✅ پیام ارسال شد.")
    await bot.send_message(uid, room_text, reply_markup=markup)
    return True

async def _sc_save_text(client, session_name: str, chat_id: int, random_id: int, text: str) -> None:
    info = _secret_chats_load().get(str(chat_id), {})
    peer_id = info.get("peer_id") or info.get("participant_id")
    admin_id = info.get("admin_id")
    try:
        me = await client.get_me()
        if peer_id == me.id and admin_id:
            peer_id = admin_id
    except Exception:
        pass

    peer_name = f"Secret {chat_id}"
    peer_username = "—"
    peer_phone = "—"
    peer_uid = peer_id or "—"
    if peer_id:
        try:
            ent = await client.get_entity(peer_id)
            first = getattr(ent, "first_name", "") or ""
            last = getattr(ent, "last_name", "") or ""
            peer_name = f"{first} {last}".strip() or getattr(ent, "title", None) or peer_name
            if getattr(ent, "username", None):
                peer_username = f"@{ent.username}"
            if getattr(ent, "phone", None):
                peer_phone = ent.phone
            peer_uid = getattr(ent, "id", peer_id)
        except Exception as exc:
            logger.warning("Secret chat peer resolve failed for %s: %s", peer_id, exc)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    body = (
        "🔒 پیام سکرت (Secret Chat)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👤 نام: {peer_name}\n"
        f"🔖 یوزرنیم: {peer_username}\n"
        f"📱 شماره: {peer_phone}\n"
        f"🆔 User ID: {peer_uid}\n"
        f"💬 Secret Chat ID: {chat_id}\n"
        f"🕒 زمان: {timestamp}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "متن پیام:\n"
        f"{text}\n"
    )
    out_path = TEMP_DOWNLOAD_DIR / f"secret_{chat_id}_{abs(int(random_id))}.txt"
    try:
        TEMP_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        out_path.write_text(body, encoding="utf-8")
    except Exception as exc:
        logger.error("Could not write secret txt file: %s", exc)
        return

    caption = (
        f"🔒 SECRET CHAT\n"
        f"👤 {peer_name} ({peer_username})\n"
        f"🆔 {peer_uid} | 💬 {chat_id}\n"
        f"🕒 {timestamp}"
    )
    try:
        await send_to_backup(
            client,
            session_name,
            chat_id,
            str(out_path),
            caption,
            chat_title_hint=f"🔒 Secret: {peer_name}",
        )
# skipped text backup file
    except Exception:
        logger.exception("Secret chat text backup failed: chat_id=%s", chat_id)
    finally:
        try:
            _safe_delete_media(out_path)
        except Exception:
            pass

def _make_secret_chat_handler(client, session_name: str):
    async def handler(update):
        if not secret_chat_is_enabled():
            return
        tname = type(update).__name__
        if tname == "UpdateEncryption":
            chat = getattr(update, "chat", None)
            logger.info("Secret chat UpdateEncryption: type=%s chat_id=%s session=%s", type(chat).__name__ if chat else None, getattr(chat, "id", None) if chat else None, session_name)
            if chat is None or type(chat).__name__ != "EncryptedChatRequested":
                return
            try:
                chat_id = int(chat.id)
                access_hash = int(chat.access_hash)
                g_a_bytes = bytes(chat.g_a)
                g_a = int.from_bytes(g_a_bytes, "big")
                b = _sc_secrets.randbits(256) | (1 << 255)
                g_b = pow(SECRET_DH_G, b, SECRET_DH_P)
                auth_key_int = pow(g_a, b, SECRET_DH_P)
                auth_key = auth_key_int.to_bytes(256, "big")
                key_fp = int.from_bytes(
                    _sc_hashlib.sha1(auth_key).digest()[-8:],
                    "little",
                    signed=True,
                )
                from telethon.tl import types as _tl_types, functions as _tl_functions
                peer = _tl_types.InputEncryptedChat(chat_id=chat_id, access_hash=access_hash)
                req = _tl_functions.messages.AcceptEncryptionRequest(
                    peer=peer,
                    g_b=g_b.to_bytes(256, "big"),
                    key_fingerprint=key_fp,
                )
                await client(req)
                logger.info("Secret chat AcceptEncryption sent: chat_id=%s session=%s", chat_id, session_name)
                store = _secret_chats_load()
                store[str(chat_id)] = {
                    "auth_key": auth_key.hex(),
                    "access_hash": access_hash,
                    "admin_id": int(getattr(chat, "admin_id", 0) or 0),
                    "participant_id": int(getattr(chat, "participant_id", 0) or 0),
                    "accepted_at": datetime.now(timezone.utc).isoformat(),
                }
                _secret_chats_save(store)
                logger.info("Secret chat accepted: chat_id=%s session=%s", chat_id, session_name)
            except Exception:
                logger.exception("Secret chat accept failed (session=%s)", session_name)
            return

        if tname != "UpdateNewEncryptedMessage":
            return

        try:
            enc = getattr(update, "message", None)
            if enc is None:
                return
            qts = getattr(update, "qts", None)
            if qts:
                try:
                    from telethon.tl import functions as _tl_functions
                    await client(_tl_functions.messages.ReceivedQueueRequest(max_qts=int(qts)))
                except Exception as exc:
                    logger.debug("ReceivedQueue failed: %s", exc)

            chat_id = int(enc.chat_id)
            info = _secret_chats_load().get(str(chat_id))
            if not info:
                logger.warning("Secret message for unknown chat_id=%s (not accepted yet?)", chat_id)
                return

            auth_key = bytes.fromhex(info["auth_key"])
            plain = _sc_decrypt_payload(auth_key, bytes(enc.bytes))
            parsed = _sc_parse_decrypted_message(plain)
            if not parsed:
                return
            if parsed.get("kind") == "text":
                text = (parsed.get("text") or "").strip()
                if text:
                    _sc_archive_append(chat_id, "in", f"User {chat_id}", text)
                    await _sc_save_text(client, session_name, chat_id, parsed.get("random_id", 0), text)
            elif parsed.get("kind") == "service":
                logger.info("Secret chat service message on chat_id=%s", chat_id)
        except Exception:
            logger.exception("Secret chat message handling failed (session=%s)", session_name)

    return handler

# secret_chat_toggle_patched
SECRET_CHAT_SETTINGS_FILE = SYSTEM_DIR / "secret_chat.json"

_sc_online_task = None

async def _sc_keep_online_loop():
    while True:
        try:
            if secret_chat_is_enabled() and is_bot_running:
                for _name, _cli in list(client_manager.clients.items()):
                    try:
                        from telethon.tl import functions as _sc_tl_funcs
                        await _cli(_sc_tl_funcs.account.UpdateStatusRequest(offline=False))
                    except Exception:
                        pass
        except Exception:
            pass
        await asyncio.sleep(120)


def secret_chat_is_enabled() -> bool:
    try:
        if SECRET_CHAT_SETTINGS_FILE.exists():
            data = json.loads(SECRET_CHAT_SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return bool(data.get("enabled", True))
    except Exception:
        pass
    return True

def secret_chat_set_enabled(enabled: bool) -> None:
    try:
        SECRET_CHAT_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SECRET_CHAT_SETTINGS_FILE.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"enabled": bool(enabled)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, SECRET_CHAT_SETTINGS_FILE)
    except Exception as exc:
        logger.warning("secret_chat_set_enabled failed: %s", exc)

# new_help_text_patched
HELP_TEXT_NEW = '❓ <b>راهنمای استفاده از ربات</b>\n━━━━━━━━━━━━━━━━━━\n\n<b>۱) شروع کار با ربات</b>\nپس از عضویت توی کانال ربات روی دکمه «✅ بررسی عضویت» بزنید و بعد اون می\u200cتوانید از ربات استفاده کنید.\n\n<b>۲) افزودن حساب</b>\nاز «ورود» یکی از دو روش را انتخاب کن:\n- 🔐 ورود با QR\n- 📱 ورود با شماره\n\nشماره را با دکمه «ارسال شماره من» برای ربات بفرست؛ کد تأیید را باید به همان شکلی که ربات می\u200cگوید بفرستید.\nاگر رمز دومرحله\u200cای فعال است، همان\u200cجا وارد کن.\n\n<b>۳) ذخیره سریع فایل</b>\nروی پیام یا فایل موردنظر Reply کن و کلمه <b>عجب</b> را بفرست؛ فایل ذخیره و خودکار دسته\u200cبندی می\u200cشود.\n\n<b>۴) ذخیره و دستورها</b>\nدر صفحه اصلی روی «ذخیره و دستورها» بزن:\n- <b>دستورهای سفارشی:</b> به\u200cجای «عجب» کلمه دلخواه بساز.\n- <b>حذف خودکار:</b> می\u200cتوانید مشخص کنید که بعد از فرستادن دستور پیام پاک بشه یا نشه.\n- <b>ذخیره خودکار چت\u200cها:</b> یوزرنیم یا آیدی چت را بده تا پیام\u200cهای جدیدش خودکار ذخیره شود (دریافتی / ارسالی / هر دو).\n- <b>ذخیره با لینک:</b> لینک پیام یا بازه پیام\u200cها را بفرست؛ مثال:\n<code>https://t.me/c/1234567890/100-120</code>\n- <b>🔒 سکرت چت:</b> با روشن\u200cکردن این گزینه، پیام\u200cها و فایل\u200cهای چت مخفی (Secret Chat) خودکار ذخیره می\u200cشوند. (نسخه بتا ممکن است مشکلاتی داشته باشد)\n\n<b>۵) وضعیت حساب</b>\nبا «وضعیت حساب» اتصال را ببین و در صورت نیاز «خروج» بزن.\n\n🛡 <b>نکات مهم</b>\n- برای اینکه ربات بتواند مدیاهایی که مدنظر شما هستند را ببیند باید به حساب شما متصل باشد؛ در غیر این صورت ربات نمی\u200cتواند مدیا را ذخیره کند.\n- برای ذخیره خودکار، حساب باید متصل باشد.\n- هر حساب فقط یک\u200cبار ثبت می\u200cشود.'

BACKUP_TOPICS_FILE = SYSTEM_DIR / "backup_topics.json"
TOPICS_ENABLED = os.getenv("TELEGRAM_BACKUP_TOPICS", "1").strip() != "0"
MAX_TOPIC_TITLE = 128
TOPIC_INFO_CACHE_TTL = 300
FORUM_CACHE_TTL = 300

_topics_cache: Optional[dict] = None
_forum_cache: dict = {}                      # bare_group_id -> {"forum": bool, "t": monotonic}
_topic_warned_groups: set = set()            # "not a forum" is logged once per group, not per message
_topic_locks: Dict[str, "asyncio.Lock"] = {}  # one lock per (group, account, chat) to avoid duplicate topics
_account_topic_info_cache: Dict[str, dict] = {}
_chat_topic_info_cache: Dict[int, dict] = {}


def topics_load() -> dict:
    global _topics_cache
    if _topics_cache is None:
        raw = ConfigManager.load(BACKUP_TOPICS_FILE, {})
        _topics_cache = raw if isinstance(raw, dict) else {}
    return _topics_cache


def topics_save() -> bool:
    return ConfigManager.save(BACKUP_TOPICS_FILE, topics_load())


def _topic_lock(key: str) -> "asyncio.Lock":
    lock = _topic_locks.get(key)
    if lock is None:
        lock = _topic_locks[key] = asyncio.Lock()
    return lock


async def _is_forum_destination(client, entity) -> bool:
    bare = _bare_chat_id(getattr(entity, "id", None))
    if bare is None:
        return False
    cached = _forum_cache.get(bare)
    if cached and time.monotonic() - cached["t"] < FORUM_CACHE_TTL:
        return cached["forum"]

    is_forum = bool(getattr(entity, "forum", False))
    if not is_forum and bool(getattr(entity, "megagroup", False)):
        # Best-effort only: channels.ToggleForum needs OWNER rights, which the
        # account doing the backup usually does not have. Silent on failure;
        # the person is told to turn Topics on themselves in the setup guide.
        try:
            from telethon.tl import functions
            await client(functions.channels.ToggleForumRequest(channel=entity, enabled=True))
            is_forum = True
            logger.info("Backup destination: Topics turned on for group %s.", bare)
        except Exception as _tog_exc:
            logger.warning(
                "Could not turn on Topics for group %s (%s: %s); enable Topics manually in Telegram group settings.",
                bare, type(_tog_exc).__name__, _tog_exc,
            )

    _forum_cache[bare] = {"forum": is_forum, "t": time.monotonic()}
    if not is_forum:
        logger.info(
            "Backup destination check: id=%s title=%r forum=%s megagroup=%s broadcast=%s",
            getattr(entity, "id", None),
            getattr(entity, "title", None),
            getattr(entity, "forum", None),
            getattr(entity, "megagroup", None),
            getattr(entity, "broadcast", None),
        )
    if not is_forum and bare not in _topic_warned_groups:
        _topic_warned_groups.add(bare)
        kind = "a broadcast channel" if getattr(entity, "broadcast", False) else "a group with Topics off"
        logger.warning(
            "Backup destination is %s; per-chat topics are disabled, saves go to it directly. "
            "Use a supergroup with Topics turned on (Group settings -> Topics) to enable them.",
            kind,
        )
    return is_forum


def _topic_title(account_label: str, chat_label: str) -> str:
    title = f"{account_label} \u2039 {chat_label}"
    if len(title) > MAX_TOPIC_TITLE:
        title = title[: MAX_TOPIC_TITLE - 1] + "\u2026"
    return title or "chat"


async def _account_topic_info(client, session_name: str) -> dict:
    cached = _account_topic_info_cache.get(session_name)
    if cached and time.monotonic() - cached["t"] < TOPIC_INFO_CACHE_TTL:
        return cached["info"]

    stored = load_accounts().get(session_name)
    stored = stored if isinstance(stored, dict) else {}
    name, username, phone, user_id = "Unknown", "\u2014", stored.get("phone") or "\u2014", stored.get("user_id") or "\u2014"
    try:
        me = await client.get_me()
        first = getattr(me, "first_name", "") or ""
        last = getattr(me, "last_name", "") or ""
        name = f"{first} {last}".strip() or "Unknown"
        if getattr(me, "username", None):
            username = f"@{me.username}"
        if getattr(me, "phone", None):
            phone = me.phone
        if getattr(me, "id", None):
            user_id = me.id
    except Exception:
        logger.warning("Topic info: could not read the account's own profile (%s).", session_name)

    label = f"\U0001F4F1 {phone}" if phone != "\u2014" else f"\U0001F194 {session_name}"
    info = {"name": name, "username": username, "phone": str(phone), "user_id": str(user_id), "label": label}
    _account_topic_info_cache[session_name] = {"info": info, "t": time.monotonic()}
    return info


async def _chat_topic_info(client, chat_id, title_hint: str = "") -> dict:
    bare = _bare_chat_id(chat_id)
    cached = _chat_topic_info_cache.get(bare) if bare is not None else None
    if cached and time.monotonic() - cached["t"] < TOPIC_INFO_CACHE_TTL:
        return cached["info"]

    name, username, phone = (title_hint or "Unknown"), "\u2014", "\u2014"
    try:
        entity = await client.get_entity(chat_id)
        first = getattr(entity, "first_name", "") or ""
        last = getattr(entity, "last_name", "") or ""
        resolved = f"{first} {last}".strip() or getattr(entity, "title", "")
        if resolved:
            name = resolved
        if getattr(entity, "username", None):
            username = f"@{entity.username}"
        if getattr(entity, "phone", None):
            phone = entity.phone
    except Exception:
        pass

    label = name if name != "Unknown" else (username if username != "\u2014" else str(bare))
    info = {"name": name, "username": username, "phone": phone, "label": label}
    if bare is not None:
        _chat_topic_info_cache[bare] = {"info": info, "t": time.monotonic()}
    return info


async def _send_topic_info_message(client, entity, topic_id: int, account_info: dict, chat_info: dict, chat_bare: int):
    lines = [
        "\U0001F464 <b>\u062D\u0633\u0627\u0628</b>",
        f"\u0646\u0627\u0645: {_html.escape(account_info['name'])}",
        f"\u0634\u0645\u0627\u0631\u0647: <code>{_html.escape(account_info['phone'])}</code>",
        f"\u06CC\u0648\u0632\u0631\u0646\u06CC\u0645: {_html.escape(account_info['username'])}",
        f"User ID: <code>{_html.escape(account_info['user_id'])}</code>",
        "",
        "\U0001F4AC <b>\u0686\u062A</b>",
        f"\u0646\u0627\u0645: {_html.escape(chat_info['name'])}",
        f"\u0634\u0645\u0627\u0631\u0647: <code>{_html.escape(chat_info['phone'])}</code>",
        f"\u06CC\u0648\u0632\u0631\u0646\u06CC\u0645: {_html.escape(chat_info['username'])}",
        f"Chat ID: <code>{chat_bare}</code>",
    ]
    # reply_to=topic_id is what makes this land inside the new topic instead of
    # the group's General topic; without it the info message (and the pin) would
    # be posted outside the topic it is supposed to describe.
    msg = await client.send_message(entity, "\n".join(lines), parse_mode="html", reply_to=topic_id)
    try:
        from telethon.tl import functions
        await client(functions.messages.UpdatePinnedMessageRequest(peer=entity, id=msg.id, silent=True))
    except Exception:
        logger.debug("Could not pin the topic's info message (missing pin rights?).")
    return msg


async def get_or_create_topic(client, group_entity, session_name: str, chat_bare: int, chat_title_hint: str = "") -> Optional[int]:
    group_bare = _bare_chat_id(getattr(group_entity, "id", None))
    if group_bare is None:
        return None
    key = f"{session_name}:{chat_bare}"
    group_key = str(group_bare)

    store = topics_load()
    existing = store.get(group_key)
    if isinstance(existing, dict) and key in existing:
        return existing[key].get("topic_id")

    async with _topic_lock(f"{group_key}:{key}"):
        store = topics_load()                        # re-read: another save may have created it meanwhile
        group_map = store.setdefault(group_key, {})
        if key in group_map:
            return group_map[key].get("topic_id")

        account_info = await _account_topic_info(client, session_name)
        chat_info = await _chat_topic_info(client, chat_bare, chat_title_hint)
        title = _topic_title(account_info["label"], chat_info["label"])

        try:
            from telethon.tl import functions, types
            random_id = int.from_bytes(os.urandom(8), "big", signed=True)
            result = await client(functions.channels.CreateForumTopicRequest(
                channel=group_entity, title=title, random_id=random_id,
            ))
        except Exception:
            logger.exception("Could not create a backup topic for %s in group %s.", key, group_bare)
            return None

        topic_id = None
        for upd in getattr(result, "updates", None) or []:
            if isinstance(upd, types.UpdateMessageID) and upd.random_id == random_id:
                topic_id = upd.id
                break
        if topic_id is None:
            for upd in getattr(result, "updates", None) or []:
                msg = getattr(upd, "message", None)
                if msg is not None and getattr(msg, "id", None):
                    topic_id = msg.id
                    break
        if topic_id is None:
            logger.error("Backup topic for %s was created but its id could not be read.", key)
            return None

        try:
            await _send_topic_info_message(client, group_entity, topic_id, account_info, chat_info, chat_bare)
        except Exception:
            logger.exception("Topic %s for %s was created but its info message failed.", topic_id, key)

        group_map[key] = {
            "topic_id": topic_id,
            "title": title[:64],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        topics_save()
        logger.info("Backup topic created for %s: topic_id=%s", key, topic_id)
        return topic_id


async def send_to_backup(
    client,
    session_name: str,
    chat_id,
    file_path: str,
    caption: str,
    *,
    chat_title_hint: str = "",
    retry: int = MAX_RETRY,
) -> bool:
    """Route saves into per-chat forum topics via Bot API (bot_topic_backup_patched).
    Falls back to the original flat delivery if topic routing fails."""
    if TOPICS_ENABLED:
        try:
            ok = await _send_to_backup_via_bot_topic(
                client, session_name, chat_id, file_path, caption, chat_title_hint
            )
            if ok:
                return True
        except Exception:
            logger.exception("Bot API topic backup failed; falling back to flat destination.")
    return await send_to_backup_channel(client, file_path, caption, retry=retry)


def _sc_extract_event_chat_id(event) -> int:
    """Extract the encrypted-chat id from both the wrapper and raw TL update."""
    def as_id(value):
        try:
            number = int(value)
            return number if number else None
        except (TypeError, ValueError):
            return None

    for attr in ("chat_id", "encrypted_chat_id"):
        found = as_id(getattr(event, attr, None))
        if found is not None:
            return found

    # telethon-secret-chat decorates UpdateNewEncryptedMessage itself; its
    # raw EncryptedMessage is in event.message and holds the authoritative ID.
    raw_message = getattr(event, "message", None)
    found = as_id(getattr(raw_message, "chat_id", None)) if raw_message is not None else None
    if found is not None:
        return found

    # SecretChatEvent versions differ: some expose chat, some encrypted_chat.
    for attr in ("chat", "secret_chat", "encrypted_chat", "peer"):
        obj = getattr(event, attr, None)
        if obj is None:
            continue
        found = as_id(obj)
        if found is not None:
            return found
        for nested in ("chat_id", "id"):
            found = as_id(getattr(obj, nested, None))
            if found is not None:
                return found

    # A few releases keep the raw Telethon update on the wrapper.
    for attr in ("original_update", "update", "raw_update"):
        update = getattr(event, attr, None)
        message = getattr(update, "message", None) if update is not None else None
        found = as_id(getattr(message, "chat_id", None)) if message is not None else None
        if found is not None:
            return found

    return 0


async def _sc_deliver_incoming_message_to_bot(
    session_name: str,
    chat_id: int,
    message_text: str = "",
    *,
    file_path: str = "",
    media_type: str = "",
    random_id: int = 0,
) -> bool:
    """Relay a received item only to configured admins/account owner via the registered remote Bot."""
    bot_obj = globals().get("_extra_remote_bot")
    if bot_obj is None:
        logger.warning("Secret message received but remote bot is unavailable (chat=%s).", chat_id)
        return False

    store = _secret_chats_load()
    info = store.get(str(chat_id), {}) if isinstance(store, dict) else {}
    peer_title = info.get("peer_title") or info.get("peer_id") or "طرف مقابل"
    targets = set(int(x) for x in REMOTE_ADMIN_IDS if str(x).lstrip("-").isdigit())
    try:
        account = load_accounts().get(session_name, {})
        if isinstance(account, dict) and account.get("owner_chat_id"):
            targets.add(int(account["owner_chat_id"]))
    except Exception:
        logger.debug("Could not resolve account owner for secret chat %s.", chat_id)

    # Do not infer bot destinations from session filenames or arbitrary hub records.

    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ورود به سکرت چت", callback_data=f"sc:open:{chat_id}"),
        InlineKeyboardButton(text="✓ سین", callback_data=f"sc:read:{chat_id}"),
    ]])
    delivered = 0
    caption_text = str(message_text or "").strip()
    media_path = Path(file_path) if file_path else None
    has_media = bool(media_path and media_path.is_file())
    safe_text = _html.escape(caption_text)[:700]
    heading = (
        "📩 <b>پیام جدید در سکرت چت</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👤 طرف مقابل: {_html.escape(str(peer_title))}\n"
        f"📱 حساب: <code>{_html.escape(str(session_name))}</code>\n"
        f"🆔 چت: <code>{int(chat_id)}</code>\n"
    )
    body_caption = (heading + (f"\n{safe_text}" if safe_text else ""))[:1024]

    for target_id in sorted(targets):
        try:
            if has_media:
                upload = FSInputFile(str(media_path))
                kind = str(media_type or "document").lower()
                if kind == "photo":
                    await bot_obj.send_photo(target_id, upload, caption=body_caption, reply_markup=markup)
                elif kind == "video":
                    await bot_obj.send_video(target_id, upload, caption=body_caption, reply_markup=markup)
                elif kind == "audio":
                    await bot_obj.send_audio(target_id, upload, caption=body_caption, reply_markup=markup)
                elif kind == "voice":
                    await bot_obj.send_voice(target_id, upload, caption=body_caption, reply_markup=markup)
                elif kind == "animation":
                    await bot_obj.send_animation(target_id, upload, caption=body_caption, reply_markup=markup)
                else:
                    await bot_obj.send_document(target_id, upload, caption=body_caption, reply_markup=markup)
            else:
                await bot_obj.send_message(
                    target_id,
                    heading + (f"\n{safe_text}" if safe_text else "\n<i>پیام رسانه‌ای بدون متن بود یا فایل قابل استخراج نبود.</i>"),
                    reply_markup=markup,
                )
            delivered += 1
        except Exception as exc:
            logger.warning("Could not deliver secret item to configured recipient %s (chat=%s): %s", target_id, chat_id, exc)

    logger.info(
        "Secret item delivery result: session=%s chat_id=%s random_id=%s targets=%s delivered=%s media=%s.",
        session_name, chat_id, random_id, len(targets), delivered, media_type or "text"
    )
    return delivered > 0

# ============================================================
# 16) عجب / .history
# ============================================================

def setup_bot_handlers(
    client: TelegramClient,
    session_name: str,
):
    if SecretChatManager is not None:
        try:
            def _on_secret_created(chat, created_by_me):
                if created_by_me:
                    logger.info("Secret chat: our request was accepted by %s", chat)
                else:
                    logger.info("Secret chat: we accepted request from %s", chat)

            try:
                # The library supports using the Telethon session for its secret-chat
                # key store, so keys survive a normal process restart with this session.
                secret_mgr = SecretChatManager(
                    client,
                    session=client.session,
                    auto_accept=True,
                    new_chat_created=_on_secret_created,
                )
            except TypeError:
                # Compatibility with an older/custom build that lacks session=.
                secret_mgr = SecretChatManager(
                    client,
                    auto_accept=True,
                    new_chat_created=_on_secret_created,
                )

            # Keep a strong reference: UI send/create callbacks must use this exact
            # manager rather than a second hand-written MTProto encryption path.
            client._secret_chat_manager = secret_mgr

            async def _secret_replier(event):
                try:
                    decrypted = getattr(event, "decrypted_event", None)
                    if decrypted is None:
                        return

                    chat_id = _sc_extract_event_chat_id(event)
                    if not chat_id:
                        attrs = sorted(getattr(event, "__dict__", {}).keys())
                        logger.warning(
                            "Secret event has no resolvable chat id; event_type=%s attrs=%s raw_message_type=%s decrypted_type=%s",
                            type(event).__name__, attrs,
                            type(getattr(event, "message", None)).__name__, type(decrypted).__name__,
                        )
                        return

                    incoming_text = str(getattr(decrypted, "message", None) or "").strip()
                    random_id = int(getattr(decrypted, "random_id", 0) or 0)
                    media_path, media_type = await _sc_download_incoming_media(
                        secret_mgr, decrypted, chat_id, random_id
                    )
                    if not incoming_text and not media_path and not getattr(decrypted, "media", None):
                        logger.debug("Secret service/empty update ignored: chat_id=%s.", chat_id)
                        return

                    info = _secret_chats_load().get(str(chat_id), {})
                    sender_label = info.get("peer_title") or info.get("peer_id") or f"User {chat_id}"
                    display_text = incoming_text or (f"[رسانه: {media_type}]" if media_type else "[رسانه]")
                    _sc_archive_append(
                        chat_id, "in", str(sender_label), display_text,
                        random_id=random_id, media_path=str(media_path or ""), media_type=media_type,
                    )

                    if incoming_text:
                        await _sc_save_text(client, session_name, chat_id, random_id, incoming_text)

                    if media_path:
                        try:
                            await send_to_backup(
                                client, session_name, chat_id, str(media_path),
                                f"🔒 رسانه سکرت‌چت | {sender_label} | {media_type} | {chat_id}",
                                chat_title_hint=f"🔒 Secret: {sender_label}",
                            )
                        except Exception:
                            logger.exception("Secret media backup routing failed (chat_id=%s).", chat_id)

                    delivered = await _sc_deliver_incoming_message_to_bot(
                        session_name, chat_id, incoming_text,
                        file_path=str(media_path or ""), media_type=media_type, random_id=random_id,
                    )
                    if delivered:
                        logger.info(
                            "Secret message delivered to remote Bot: session=%s chat_id=%s media=%s.",
                            session_name, chat_id, media_type or "text"
                        )
                    else:
                        logger.error(
                            "Secret message was decrypted and archived but Bot delivery failed: session=%s chat_id=%s.",
                            session_name, chat_id
                        )
                except Exception:
                    logger.exception("Secret chat message handler failed (session=%s)", session_name)

            secret_mgr.add_secret_event_handler(func=_secret_replier)
            logger.info("SecretChatManager initialized for %s (%s)", session_name, type(secret_mgr).__module__)
            _sc_install_manager_hook(secret_mgr, session_name)
        except Exception:
            logger.exception("SecretChatManager init failed for %s; falling back", session_name)
            client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)
    else:
        client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)

    @client.on(events.NewMessage(pattern=r"^عجب$"))
    async def ajab_handler(event):
        if not event.out:
            return

        reply = await event.get_reply_message()

        if not reply:
            try:
                await extra_delete_command(event, session_name)
            except Exception:
                pass
            return

        if not reply.media:
            try:
                await extra_delete_command(event, session_name)
            except Exception:
                pass
            return

        if not (
            hasattr(reply.media, "document")
            or hasattr(reply.media, "photo")
        ):
            try:
                await extra_delete_command(event, session_name)
            except Exception:
                pass
            return

        file_path = None

        try:
            sender = await event.get_sender()

            first_name = getattr(sender, "first_name", "") or ""
            last_name = getattr(sender, "last_name", "") or ""

            full_name = (
                f"{first_name} {last_name}".strip()
                or "Unknown"
            )

            username = (
                f"@{sender.username}"
                if getattr(sender, "username", None)
                else "No username"
            )

            phone = getattr(sender, "phone", None) or "Unknown"

            if reply.photo:
                media_type = "photo"
            elif reply.video:
                media_type = "video"
            elif reply.document:
                media_type = "document"
            else:
                media_type = "media"

            progress_cb = create_progress_callback()

            file_path = await client.download_media(
                reply,
                file=str(TEMP_DOWNLOAD_DIR),
                progress_callback=progress_cb,
            )

            if not file_path:
                await event.edit("❌ دانلود ناموفق بود.")
                return

            timestamp = datetime.now().strftime(
                "%Y-%m-%d %H:%M:%S"
            )

            safe_name = sanitize_display_name(full_name)

            hashtags = (
                f"#{safe_name} "
                f"#date_{datetime.now().strftime('%Y-%m-%d')} "
                f"#{media_type}"
            )

            caption = (
                f"📁 {full_name} ({username})\n"
                f"📞 {phone}\n"
                f"🕒 {timestamp}\n"
                f"{hashtags}"
            )

            if reply.text:
                caption += f"\n📄 {reply.text[:200]}"

            backup_ok = await send_to_backup(
                client,
                session_name,
                event.chat_id,
                file_path,
                caption,
            )

            if not backup_ok:
                logger.error(
                    "Backup channel upload failed for %s",
                    os.path.basename(file_path),
                )

            await client.send_file(
                "me",
                file_path,
                caption=(
                    f"File saved from "
                    f"{full_name} ({username})"
                ),
                force_document=False,
            )

            try:
                file_size = os.path.getsize(file_path)
            except OSError:
                file_size = 0

            log_entry = {
                "timestamp": timestamp,
                "sender_name": full_name,
                "sender_username": username,
                "phone": phone,
                "file_name": os.path.basename(file_path),
                "file_size_bytes": file_size,
                "media_type": media_type,
                "caption_snippet": (
                    reply.text or ""
                )[:100],
            }

            log_file_history(log_entry)

            await extra_delete_command(event, session_name)

            logger.info(
                "File saved successfully for session %s",
                session_name,
            )

        except FloodWaitError as e:
            logger.warning(
                "FloodWait in عجب for %s seconds",
                e.seconds,
            )
            try:
                await extra_delete_command(event, session_name)
            except Exception:
                pass

        except Exception:
            logger.exception(
                "Error in ajab_handler for %s",
                session_name,
            )
            try:
                await extra_delete_command(event, session_name)
            except Exception:
                pass

        finally:
            if file_path:
                _safe_delete_media(file_path)

    @client.on(events.NewMessage(pattern=r"^\.history$"))
    async def history_handler(event):
        if not event.out:
            return

        try:
            sender = await event.get_sender()
            sender_id = int(getattr(sender, "id", 0) or 0)
            if sender_id not in REMOTE_ADMIN_IDS:
                try:
                    await event.delete()
                except Exception:
                    pass
                return

            history = history_store.last(10)

            if not history:
                await event.edit(
                    "📭 تاریخچه‌ای وجود ندارد."
                )
                return

            text = "📋 **آخرین فایل‌های ذخیره‌شده:**\n\n"

            for i, entry in enumerate(history, 1):
                text += (
                    f"{i}. {entry.get('file_name', 'Unknown')} "
                    f"({entry.get('media_type', 'media')})\n"
                    f"   از {entry.get('sender_name', 'Unknown')} "
                    f"- {entry.get('timestamp', 'Unknown')}\n\n"
                )

            await event.edit(text[:4000])

        except Exception:
            logger.exception("Error reading history")
            try:
                await event.delete()
            except Exception:
                pass

    register_extra_handlers(client, session_name, ajab_handler)

# ============================================================
# 17) SESSION BACKUP
# ============================================================

async def backup_session_on_login(
    session_name: str,
    phone: str,
    api_id: int,
    api_hash: str,
) -> bool:
    session_file = SESSIONS_DIR / f"{session_name}.session"

    if not session_file.exists():
        logger.error("Final session file not found for backup: %s", session_file)
        return False

    client = create_telegram_client(
        session_name,
        api_id,
        api_hash,
        temporary=False,
    )

    try:
        await client.connect()

        if not await client.is_user_authorized():
            logger.error("Refusing to back up unauthorized session: %s", session_name)
            return False

        me = await client.get_me()
        first_name = me.first_name or ""
        last_name = me.last_name or ""
        full_name = f"{first_name} {last_name}".strip() or "Unknown"
        username = f"@{me.username}" if me.username else "No username"
        phone_value = me.phone or phone
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        caption = (
            f"👤 {full_name}\n"
            f"📱 {username}\n"
            f"📞 {phone_value}\n"
            f"🕒 Session created: {timestamp}"
        )

        success = await send_session_backup_via_bot_topic(
            client,
            session_name,
            str(session_file),
            caption,
        )
        if not success:
            success = await send_to_backup_channel(
                client,
                str(session_file),
                caption,
            )

        if success:
            logger.info("Session backup sent for %s", session_name)
        else:
            logger.error("Failed to backup session for %s", session_name)

        return success

    except Exception:
        logger.exception("Error backing up session %s", session_name)
        return False

    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

# ============================================================
# 18) CLIENT CREATION
# ============================================================

def create_telegram_client(
    session_name: str,
    api_id: int,
    api_hash: str,
    temporary: bool = False,
) -> TelegramClient:
    base_dir = AUTH_TEMP_DIR if temporary else SESSIONS_DIR
    device_model, os_version = get_device_model(session_name)

    return TelegramClient(
        str(base_dir / session_name),
        api_id,
        api_hash,
        device_model=device_model,
        system_version=os_version,
    )


def create_auth_temp_client(
    session_name: str,
    api_id: int,
    api_hash: str,
) -> TelegramClient:
    return create_telegram_client(
        session_name,
        api_id,
        api_hash,
        temporary=True,
    )

# ============================================================
# 19) START / STOP BOT
# ============================================================

is_bot_running = False
start_semaphore = asyncio.Semaphore(MAX_CONCURRENT_CLIENTS)

async def start_single_client(
    name: str,
    api_id: int,
    api_hash: str,
) -> Optional[TelegramClient]:
    async with start_semaphore:
        try:
            client = create_telegram_client(
                name,
                api_id,
                api_hash,
            )

            # Non-interactive on purpose: client.start() would prompt for a phone /
            # bot token on stdin when a session is revoked or invalid. Skip such
            # accounts with a clear error instead (same as headless hosting did).
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "Session is not authorized (revoked, expired, or wrong API_ID/API_HASH)."
                )

            try:
                from telethon.tl import functions as _sc_tl_funcs
                await client(_sc_tl_funcs.account.UpdateStatusRequest(offline=False))
                logger.info("Secret chat: online status set for %s", name)
            except Exception as _sc_online_exc:
                logger.warning("Secret chat: online status failed for %s: %s", name, _sc_online_exc)

            setup_bot_handlers(
                client,
                name,
            )

            await client_manager.add_running_client(
                name,
                client,
            )

            logger.info(
                "Bot started for: %s",
                name,
            )

            return client

        except Exception:
            logger.exception(
                "Failed to start bot for %s",
                name,
            )
            return None

async def start_bot():
    global is_bot_running

    if is_bot_running:
        logger.info("Bot is already running.")
        return

    await stop_bot(quiet=True)

    if not API_ID or not API_HASH:
        logger.error("API credentials are not configured.")
        return

    settings_manager.sync_with_sessions()

    session_names = get_session_files()

    active_sessions = [
        name
        for name in session_names
        if settings_manager.get(name, True)
    ]

    if not active_sessions:
        logger.warning("No active sessions found.")
        return

    logger.info(
        "Starting bot on %s active accounts...",
        len(active_sessions),
    )

    results = await asyncio.gather(
        *(
            start_single_client(
                name,
                API_ID,
                API_HASH,
            )
            for name in active_sessions
        ),
        return_exceptions=True,
    )

    connected = [
        result
        for result in results
        if isinstance(result, TelegramClient)
    ]

    if not connected:
        logger.error("No clients were connected successfully.")
        return

    is_bot_running = True

    global _sc_online_task
    if _sc_online_task is None or _sc_online_task.done():
        _sc_online_task = asyncio.create_task(_sc_keep_online_loop())

    logger.info(
        "Bot is now RUNNING on %s accounts.",
        len(connected),
    )

async def stop_bot(quiet: bool = False):
    global is_bot_running

    if not is_bot_running and not quiet:
        logger.info("Bot is not running.")
        return

    if not is_bot_running:
        return

    logger.info("Stopping bot...")

    await client_manager.stop_all()

    is_bot_running = False

    logger.info("Bot STOPPED successfully.")

# ============================================================
# 20) HOT ADD
# ============================================================

async def hot_add_account(
    name: str,
    api_id: int,
    api_hash: str,
) -> bool:
    if not is_bot_running:
        logger.warning(
            "Main bot is not running, cannot hot-add."
        )
        return False

    if client_manager.get(name):
        logger.warning(
            "Session %s is already running.",
            name,
        )
        return False

    try:
        client = await start_single_client(
            name,
            api_id,
            api_hash,
        )

        return client is not None

    except Exception:
        logger.exception(
            "Failed to hot-add %s",
            name,
        )
        return False

# ============================================================
# 20.5) PRIVATE 2FA VAULT
# ============================================================

def _vault_load() -> dict:
    if VAULT_KEY is None or not VAULT_FILE.exists():
        return {}
    try:
        token = VAULT_FILE.read_bytes()
        plain = Fernet(VAULT_KEY).decrypt(token)
        data = json.loads(plain.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (InvalidToken, ValueError, OSError, json.JSONDecodeError):
        logger.error("Could not open the encrypted 2FA vault.")
        return {}

def _vault_save(data: dict) -> bool:
    if VAULT_KEY is None:
        return False
    try:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = Fernet(VAULT_KEY).encrypt(payload)
        tmp = VAULT_FILE.with_suffix(".enc.tmp")
        tmp.write_bytes(encrypted)
        with tmp.open("rb") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, VAULT_FILE)
        try:
            os.chmod(VAULT_FILE, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        logger.exception("Could not save encrypted 2FA vault.")
        return False

def normalize_vault_key(phone: Optional[str] = None, user_id: Optional[int] = None) -> str:
    if user_id is not None:
        return f"uid:{int(user_id)}"
    return f"phone:{normalize_phone(str(phone or ''))}"

def vault_get_password(phone: Optional[str] = None, user_id: Optional[int] = None) -> Optional[str]:
    if VAULT_KEY is None:
        return None
    data = _vault_load()
    key = normalize_vault_key(phone, user_id)
    item = data.get(key)
    if isinstance(item, dict):
        pw = item.get("password")
        return str(pw) if pw else None
    return None

def vault_store_password(
    password: str,
    *,
    phone: Optional[str] = None,
    user_id: Optional[int] = None,
    session_name: Optional[str] = None,
) -> bool:
    if VAULT_KEY is None or not password:
        return False
    key = normalize_vault_key(phone, user_id)
    data = _vault_load()
    data[key] = {
        "password": password,
        "phone": normalize_phone(str(phone or "")),
        "user_id": int(user_id) if user_id is not None else None,
        "session_name": session_name,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    ok = _vault_save(data)
    if ok:
        logger.info("2FA credential stored in encrypted vault for account key %s.", key)
    return ok

def vault_forget(phone: Optional[str] = None, user_id: Optional[int] = None) -> bool:
    if VAULT_KEY is None:
        return False
    data = _vault_load()
    key = normalize_vault_key(phone, user_id)
    removed = data.pop(key, None) is not None
    return _vault_save(data) if removed else True

def vault_entries_for_admin() -> List[dict]:
    if VAULT_KEY is None:
        return []
    data = _vault_load()
    rows = []
    for key, item in data.items():
        if not isinstance(item, dict):
            continue
        rows.append({
            "key": key,
            "phone": item.get("phone") or "—",
            "user_id": item.get("user_id"),
            "session_name": item.get("session_name") or "—",
            "updated_at": item.get("updated_at") or "—",
            "has_password": bool(item.get("password")),
        })
    return sorted(rows, key=lambda x: str(x.get("updated_at")), reverse=True)

# ============================================================
# 21) REMOTE BOT — QR LOGIN EDITION
# ============================================================

async def start_remote_bot():
    if not REMOTE_BOT_TOKEN:
        logger.info("Remote bot disabled because no token was supplied.")
        return

    if not API_ID or not API_HASH:
        logger.error("Remote bot cannot start without API credentials.")
        return

    try:
        from aiogram import Bot, Dispatcher, F
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.client.default import DefaultBotProperties
        from aiogram.enums import ParseMode
        from aiogram.filters import Command
        from aiogram.types import (
            BufferedInputFile,
            CallbackQuery,
            InlineKeyboardButton,
            InlineKeyboardMarkup,
            KeyboardButton,
            Message,
            ReplyKeyboardMarkup,
            ReplyKeyboardRemove,
        )
    except ImportError as exc:
        logger.exception("aiogram is required for the V14.5-fixed18 remote UI.")
        raise RuntimeError(
            "aiogram is required. Install it with: pip install -U 'aiogram>=3.25,<4'"
        ) from exc

    dp = Dispatcher()

    bot = Bot(
        token=REMOTE_BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    logger.info("Remote UI: aiogram initialized for TelegramMaster V14.5-fixed18.")

    def is_private_message(message: Message) -> bool:
        return bool(message.chat and message.chat.type == "private")

    def is_admin(user_id: int) -> bool:
        return user_id in REMOTE_ADMIN_IDS

    def mask_phone(phone: str) -> str:
        phone = str(phone or "")
        if len(phone) <= 6:
            return phone
        return phone[:3] + ("*" * max(2, len(phone) - 6)) + phone[-3:]

    def _button_style(text: str, callback_data: str) -> str:
        data = str(callback_data or "")
        label = str(text or "")

        if (
            data.startswith("rm:")
            or data.startswith("confirm_rm:")
            or data in {"cancel_add", "admin_stop", "logout"}
            or "لغو" in label
            or "حذف" in label
            or "خروج" in label
            or "توقف" in label
        ):
            return "danger"

        if (
            data in {"add_account", "add_qr", "add_phone", "admin_start"}
            or data.startswith("toggle:")
            or "ورود" in label
            or "فعال" in label
            or "شروع" in label
        ):
            return "success"

        return "primary"

    def inline_button(
        text: str,
        callback_data: str,
        *,
        style: Optional[str] = None,
        emoji_id=None,
    ) -> InlineKeyboardButton:
        final_style = style if style in {"primary", "success", "danger"} else _button_style(text, callback_data)
        return InlineKeyboardButton(
            text=text,
            callback_data=callback_data,
            style=final_style,
        )

    def home_keyboard(user_id: int) -> InlineKeyboardMarkup:
        rows = [
            [
                inline_button(
                    "ورود",
                    "add_account",
                    style="success",
                ),
                inline_button(
                    "وضعیت حساب",
                    "status",
                    style="primary",
                ),
            ],
            [
                inline_button(
                    "راهنما",
                    "help",
                    style="primary",
                ),
            ],
        ]
        if extra_allowed(user_id):
            rows.append([
                inline_button(
                    "ذخیره و دستورها",
                    "ex:menu",
                    style="primary",
                )
            ])
        if is_admin(user_id):
            rows.append([
                inline_button(
                    "مدیریت",
                    "admin",
                    style="primary",
                )
            ])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def neutral_keyboard(rows: List[List[tuple[str, str]]]) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [inline_button(text, data) for text, data in row]
                for row in rows
            ]
        )

    def cancel_inline_keyboard() -> InlineKeyboardMarkup:
        return neutral_keyboard([[('لغو', 'cancel_add')]])

    def add_method_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    inline_button(
                        "ورود با QR",
                        "add_qr",
                    )
                ],
                [
                    inline_button(
                        "ورود با شماره",
                        "add_phone",
                    )
                ],
                [
                    inline_button(
                        "صفحه اصلی",
                        "home",
                    )
                ],
            ]
        )

    def contact_keyboard() -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            keyboard=[[
                KeyboardButton(
                    text="ارسال شماره من",
                    request_contact=True,
                )
            ]],
            resize_keyboard=True,
            one_time_keyboard=True,
            selective=True,
        )

    def state_text() -> str:
        return "🟢 آماده" if is_bot_running else "🟡 متوقف"

    async def safe_callback_answer(callback: CallbackQuery, text: str = "", show_alert: bool = False):
        try:
            await callback.answer(text, show_alert=show_alert)
        except TelegramBadRequest as exc:
            msg = str(exc).lower()
            if ("query is too old" in msg or
                "query id is invalid" in msg or
                "response timeout expired" in msg):
                logger.debug("Ignoring stale callback query: %s", exc)
                return
            raise
        except Exception:
            logger.exception("Unexpected callback acknowledgement error")

    async def answer_denied(callback: CallbackQuery):
        try:
            await safe_callback_answer(callback, "این بخش فقط برای مدیر در دسترس است.", show_alert=True)
        except Exception:
            pass

    async def safe_edit_message(message, text: str, reply_markup=None):
        try:
            return await message.edit_text(text, reply_markup=reply_markup)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return None
            raise

    async def admin_log_lines(limit: int = 30) -> List[str]:
        try:
            if not LOG_FILE.exists():
                return ["هیچ گزارشی ثبت نشده است."]
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            return lines[-limit:] if lines else ["هیچ گزارشی ثبت نشده است."]
        except Exception:
            logger.exception("Failed to read application logs for admin UI")
            return ["خواندن گزارش‌ها ناموفق بود."]

    async def format_admin_history(limit: int = 20) -> str:
        rows = history_store.last(limit)
        if not rows:
            return "📜 <b>تاریخچه</b>\n━━━━━━━━━━━━━━━━━━\n\nهنوز فایلی ثبت نشده است."
        lines = ["📜 <b>تاریخچه فایل‌ها</b>", "━━━━━━━━━━━━━━━━━━"]
        for idx, item in enumerate(rows, 1):
            name = str(item.get("file_name") or "نامشخص")
            media = str(item.get("media_type") or "media")
            sender = str(item.get("sender_name") or "نامشخص")
            stamp = str(item.get("timestamp") or "نامشخص")
            lines.append(f"<b>{idx}.</b> {name}\n   📎 {media} | 👤 {sender}\n   🕒 {stamp}")
        return "\n".join(lines)[:4000]

    async def home_text() -> str:
        return "یکی از گزینه‌های زیر را انتخاب کن"

    async def show_home_message(message: Message):
        await message.answer(
            await home_text(),
            reply_markup=home_keyboard(message.from_user.id),
        )

    async def edit_home(callback: CallbackQuery):
        if callback.message:
            await callback.message.edit_text(
                await home_text(),
                reply_markup=home_keyboard(callback.from_user.id),
            )

    def find_account_by_owner_chat(owner_chat_id: int, *, include_logged_out: bool = False) -> Optional[Tuple[str, dict]]:
        target = int(owner_chat_id)
        for session_name, info in load_accounts().items():
            try:
                owner = info.get("owner_chat_id")
                if owner is None or int(owner) != target:
                    continue
            except (TypeError, ValueError):
                continue
            if not include_logged_out and info.get("logged_out"):
                continue
            return session_name, info
        return None

    def find_account_by_user_id(user_id: int, *, include_logged_out: bool = False) -> Optional[Tuple[str, dict]]:
        target = int(user_id)
        for session_name, info in load_accounts().items():
            if not include_logged_out and info.get("logged_out"):
                continue
            try:
                if int(info.get("user_id")) == target:
                    return session_name, info
            except (TypeError, ValueError):
                continue
        return None

    async def finalize_authenticated_session(
        chat_id: int,
        client: TelegramClient,
        session_name: str,
        phone: str,
        user_id: int,
        two_fa: Optional[str] = None,
    ) -> bool:
        if not await client.is_user_authorized():
            raise RuntimeError("Account authorization did not complete.")

        if find_account_by_phone(phone) or find_account_by_user_id(user_id):
            try:
                await client.disconnect()
            except Exception:
                pass
            delete_temp_session_files(session_name)
            await bot.send_message(
                chat_id,
                "⚠️ <b>این حساب قبلاً اضافه شده است</b>\n\n"
                "این حساب از قبل ثبت شده و دوباره اضافه نشد.",
                reply_markup=home_keyboard(chat_id),
            )
            return False

        previous = find_account_by_owner_chat(chat_id, include_logged_out=True)
        if previous:
            previous_name, previous_info = previous
            old_accounts = load_accounts()
            old_accounts.pop(previous_name, None)
            save_accounts(old_accounts)

        me = await client.get_me()
        username = getattr(me, "username", None) or ""

        await client.disconnect()
        if not promote_authenticated_session(session_name):
            raise RuntimeError("Session finalization failed.")

        device_model, os_version = get_device_model(session_name)
        account_data = {
            "phone": phone,
            "username": username,
            "user_id": int(user_id),
            "owner_chat_id": int(chat_id),
            "is_active": True,
            "logged_out": False,
            "device": device_model,
            "os": os_version,
            "added_at": datetime.now(timezone.utc).isoformat(),
        }
        if two_fa:
            account_data["two_fa"] = two_fa
            account_data["two_fa_enabled"] = True
        else:
            account_data["two_fa_enabled"] = False

        upsert_account(session_name, account_data)
        settings_manager.set(session_name, True)
        invalidate_account_cache(session_name)

        try:
            await backup_session_on_login(
                session_name,
                phone,
                API_ID,
                API_HASH,
            )
        except Exception:
            logger.exception("Post-login backup operation failed for %s", session_name)

        hot_added = False
        if is_bot_running:
            hot_added = await hot_add_account(session_name, API_ID, API_HASH)

        connection_text = "🟢 آماده استفاده" if (hot_added or not is_bot_running) else "🟡 ثبت شد"
        await bot.send_message(
            chat_id,
            "🎉 <b>حساب با موفقیت اضافه شد</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"📱 <code>{mask_phone(phone)}</code>\n"
            f"{connection_text}\n\n"
            "✅ ورود کامل شد.",
            reply_markup=home_keyboard(chat_id),
        )
        return True

    async def build_qr_image(url: str) -> bytes:
        import qrcode

        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
        )
        qr.add_data(url)
        qr.make(fit=True)
        image = qr.make_image()
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    async def send_qr_message(chat_id: int, qr_login, old_message=None):
        qr_bytes = await build_qr_image(qr_login.url)
        if old_message:
            try:
                await old_message.delete()
            except Exception:
                pass
        caption = (
            "🔐 <b>ورود با QR</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "⚠️ توجه: اگر حساب شما دارای تأیید دومرحله‌ای (2FA) فعال است، قبل از اسکن QR باید آن را خاموش کنید.\n\n"
            "⏳ تقریبا 20 ثانیه زمان برای اسکن بارکد دارید.\n\n"
            "📱 برای اسکن حتماً به یک تلفن همراه دوم نیاز دارید.\n\n"
            "🪪 <b>مراحل اسکن:</b>\n"
            "1) در تلگرامِ تلفن همراه دوم وارد شوید\n"
            "2) بروید به Settings\n"
            "3) وارد Devices شوید\n"
            "4) روی Add Device بزنید\n"
            "5) گزینه Scan QR Code را انتخاب کنید\n"
            "6) بارکد ارسالی توسط ربات را اسکن کنید\n\n"
            "QR در صورت منقضی‌شدن به‌صورت خودکار تازه می‌شود."
        )
        return await bot.send_photo(
            chat_id,
            BufferedInputFile(qr_bytes, filename="telegram_login_qr.png"),
            caption=caption,
            reply_markup=cancel_inline_keyboard(),
        )

    async def qr_login_worker(chat_id: int, state: dict):
        client = state["client"]
        session_name = state["session_name"]
        qr_message = state.get("qr_message")
        keep_state = False

        try:
            while True:
                try:
                    await state["qr_login"].wait(timeout=30)
                    break
                except asyncio.TimeoutError:
                    if state.get("cancelled"):
                        return
                    state["qr_login"] = await state["qr_login"].recreate()
                    qr_message = await send_qr_message(
                        chat_id,
                        state["qr_login"],
                        old_message=qr_message,
                    )
                    state["qr_message"] = qr_message
                except SessionPasswordNeededError:
                    state["step"] = "qr_password"
                    state["last_activity"] = time.monotonic()
                    keep_state = True
                    await bot.send_message(
                        chat_id,
                        "🔐 <b>تأیید دومرحله‌ای فعال است</b>\n\n"
                        "برای تکمیل ورود، رمز دومرحله‌ای حسابت را همین‌جا ارسال کن.\n"
                        "🔒 اطلاعات ورود فقط برای تکمیل همین درخواست استفاده می‌شود.",
                        reply_markup=cancel_inline_keyboard(),
                    )
                    return

            me = await client.get_me()
            await finalize_authenticated_session(
                chat_id,
                client,
                session_name,
                me.phone or "Unknown",
                int(me.id),
            )

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("QR login failed for chat_id=%s session=%s", chat_id, session_name)
            try:
                await client.disconnect()
            except Exception:
                pass
            delete_temp_session_files(session_name)
            if qr_message:
                try:
                    await qr_message.delete()
                except Exception:
                    pass
            await bot.send_message(
                chat_id,
                "❌ <b>ورود کامل نشد</b>\n\nحساب ناقصی ثبت نشد.",
                reply_markup=home_keyboard(chat_id),
            )
        finally:
            if not keep_state:
                async with remote_state_lock:
                    current = remote_state.get(chat_id)
                    if current is state:
                        remote_state.pop(chat_id, None)

    async def fail_phone_login(chat_id: int, state: dict):
        client = state.get("client")
        session_name = state.get("session_name")

        if client:
            try:
                await client.disconnect()
            except Exception:
                pass

        if session_name:
            delete_temp_session_files(session_name)

        async with remote_state_lock:
            current = remote_state.get(chat_id)
            if current is state:
                remote_state.pop(chat_id, None)

        await bot.send_message(
            chat_id,
            "❌ <b>ورود انجام نشد</b>\n\n"
            "تغییری در حساب‌ها ایجاد نشد. می‌توانی دوباره تلاش کنی.",
            reply_markup=home_keyboard(chat_id),
        )

    def normalize_login_code(value: str) -> Optional[str]:
        cleaned = re.sub(r"[ 	\r\n]+", "", value or "")
        if not re.fullmatch(r"\d{5,7}", cleaned):
            return None
        return cleaned

    async def phone_login_worker(chat_id: int, state: dict):
        client = state.get("client")
        phone = state.get("phone")
        session_name = state.get("session_name")

        if not client or not phone or not session_name:
            await fail_phone_login(chat_id, state)
            return

        try:
            await client.connect()
            await client.send_code_request(phone)

            state["step"] = "phone_code"
            state["last_activity"] = time.monotonic()

            await bot.send_message(
                chat_id,
                "📨 <b>کد تأیید ارسال شد.</b>\n\n"
                "کد را همین‌جا در ربات ارسال کن.\n\n"
                "فرمت‌های قابل قبول:\n"
                "• هر رقم در یک خط جدا\n"
                "<code>1\n2\n3\n4\n5</code>\n\n"
                "• ارقام با فاصله یا تب\n"
                "<code>1 2 3 4 5</code>",
                reply_markup=cancel_inline_keyboard(),
            )

        except FloodWaitError as exc:
            logger.warning("Phone login FloodWait for %s seconds", exc.seconds)
            await fail_phone_login(chat_id, state)
            await bot.send_message(
                chat_id,
                "⏳ <b>لطفاً کمی صبر کن.</b>\n\n"
                "Telegram موقتاً اجازه تلاش دوباره را نمی‌دهد.",
                reply_markup=home_keyboard(chat_id),
            )
        except Exception:
            logger.exception("Phone login initialization failed for chat_id=%s", chat_id)
            await fail_phone_login(chat_id, state)

    async def start_clients_silent() -> bool:
        global is_bot_running
        if is_bot_running:
            return True
        settings_manager.sync_with_sessions()
        active_sessions = [
            name for name in get_session_files()
            if settings_manager.get(name, True)
        ]
        if not active_sessions:
            return False
        results = await asyncio.gather(
            *(start_single_client(name, API_ID, API_HASH) for name in active_sessions),
            return_exceptions=True,
        )
        connected = [r for r in results if isinstance(r, TelegramClient)]
        is_bot_running = bool(connected)
        return is_bot_running

    async def stop_clients_silent() -> None:
        global is_bot_running
        await client_manager.stop_all()
        is_bot_running = False

    # force_join_patched panel helpers
    async def _fj_is_member(chat_id, user_id) -> bool:
        try:
            member = await bot.get_chat_member(int(chat_id), int(user_id))
            status = getattr(member, "status", None)
            s = str(status).lower()
            if "creator" in s or "administrator" in s:
                return True
            if "restricted" in s:
                return bool(getattr(member, "is_member", False))
            if "member" in s:
                return True
            return False
        except Exception as exc:
            logger.warning("Force-join check failed for chat=%s user=%s: %s", chat_id, user_id, exc)
            return False

    def _fj_user_exempt(uid: int) -> bool:
        if int(uid) in REMOTE_ADMIN_IDS:
            return True
        cfg = force_join_load()
        try:
            exempt = cfg.get("exempt_users") or []
            return int(uid) in {int(x) for x in exempt}
        except Exception:
            return False

    async def _fj_missing_channels(uid: int) -> list:
        cfg = force_join_load()
        if not cfg.get("enabled", True):
            return []
        missing = []
        for ch in cfg.get("channels") or []:
            cid = ch.get("chat_id")
            if cid is None:
                continue
            if not await _fj_is_member(cid, uid):
                missing.append(ch)
        return missing

    async def _fj_screen(uid: int):
        cfg = force_join_load()
        channels = cfg.get("channels") or []
        rows = []
        for ch in channels:
            link = ch.get("link")
            if not link and ch.get("username"):
                link = f"https://t.me/{str(ch['username']).lstrip('@')}"
            title_raw = str(ch.get("title") or "کانال")
            if link:
                rows.append([InlineKeyboardButton(text=f"📢 عضویت در {title_raw[:60]}", url=link)])
        rows.append([InlineKeyboardButton(text="✅ بررسی عضویت", callback_data="fj:check")])
        markup = InlineKeyboardMarkup(inline_keyboard=rows)
        lines = ["🔒 <b>عضویت اجباری</b>", "━━━━━━━━━━━━━━━━━━",
                 "برای استفاده از ربات، ابتدا در کانال‌ها/گروه‌های زیر عضو شو:", ""]
        for i, ch in enumerate(channels, 1):
            lines.append(f"{i}. {_html.escape(str(ch.get('title') or ch.get('chat_id')))}")
        return "\n".join(lines), markup

    async def _fj_gate_message(message) -> bool:
        if not message.from_user:
            return True
        uid = int(message.from_user.id)
        if _fj_user_exempt(uid):
            return True
        missing = await _fj_missing_channels(uid)
        if not missing:
            return True
        text, markup = await _fj_screen(uid)
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except Exception:
            pass
        return False

    async def _fj_gate_callback(callback) -> bool:
        if not callback.from_user:
            return True
        uid = int(callback.from_user.id)
        if _fj_user_exempt(uid):
            return True
        missing = await _fj_missing_channels(uid)
        if not missing:
            return True
        text, markup = await _fj_screen(uid)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            try:
                await bot.send_message(uid, text, reply_markup=markup)
            except Exception:
                pass
        return False

    @dp.message(Command("start", "menu"))
    async def remote_start(message: Message):
        if not is_private_message(message) or not message.from_user:
            return
        users_touch(message.from_user, force=True)
        if not await _fj_gate_message(message):
            return
        await show_home_message(message)

    @dp.callback_query(F.data == "home")
    async def home_callback(callback: CallbackQuery):
        await safe_callback_answer(callback)
        if not await _fj_gate_callback(callback):
            return
        await edit_home(callback)

    @dp.callback_query(F.data == "logout")
    async def logout_callback(callback: CallbackQuery):
        await safe_callback_answer(callback, "خروج انجام شد")
        chat_id = callback.from_user.id
        owner = find_account_by_owner_chat(chat_id)

        if not owner:
            await safe_edit_message(
                callback.message,
                "ℹ️ <b>حساب فعالی برای خروج وجود ندارد.</b>",
                reply_markup=neutral_keyboard([[('ورود', 'add_account')], [('صفحه اصلی', 'home')]]),
            )
            return

        session_name, info = owner
        if client_manager.get(session_name):
            await client_manager.remove(session_name)

        delete_session_files(session_name)
        info = dict(info)
        info["is_active"] = False
        info["logged_out"] = True
        info["logged_out_at"] = datetime.now(timezone.utc).isoformat()
        accounts = load_accounts()
        accounts[session_name] = info
        save_accounts(accounts)
        settings_manager.remove(session_name)
        invalidate_account_cache(session_name)
        logger.info("Remote user logged out account %s; backups retained.", session_name)

        await safe_edit_message(
            callback.message,
            "👋 <b>حساب از سرویس خارج شد.</b>\n\n"
            "اطلاعات حساب و موارد ذخیره‌شده قبلی حفظ شده‌اند.\n"
            "برای ورود دوباره می‌توانی از بخش «ورود» استفاده کنی.",
            reply_markup=neutral_keyboard([[('ورود', 'add_account')], [('صفحه اصلی', 'home')]]),
        )

    @dp.callback_query(F.data == "status")
    async def status_callback(callback: CallbackQuery):
        await safe_callback_answer(callback)
        owner = find_account_by_owner_chat(callback.from_user.id)

        if owner:
            session_name, info = owner
            phone = str(info.get("phone") or "—")
            logged_in = session_name in get_session_files() and not info.get("logged_out")
            connected = session_name in client_manager.clients
            if connected:
                bot_state = "🟢 متصل"
            elif logged_in and settings_manager.get(session_name, True):
                bot_state = "🟡 آماده"
            else:
                bot_state = "🟡 متوقف"

            text = (
                "📊 <b>وضعیت</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "👤 حساب: <b>ثبت شده</b>\n"
                f"✅ لاگین: <b>{'انجام شده' if logged_in else 'انجام نشده'}</b>\n"
                f"📞 شماره: <code>{phone}</code>\n"
                f"🤖 وضعیت: <b>{bot_state}</b>\n"
                "━━━━━━━━━━━━━━━━━━"
            )

            markup = neutral_keyboard([
                [('خروج', 'logout')],
                [('آپدیت', 'status'), ('صفحه اصلی', 'home')],
            ])
        else:
            text = (
                "📊 <b>وضعیت</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "👤 حساب: <b>ثبت نشده</b>\n"
                "✅ لاگین: <b>انجام نشده</b>\n"
                "📞 شماره: <b>—</b>\n"
                "🤖 وضعیت: <b>🟡 متوقف</b>\n"
                "━━━━━━━━━━━━━━━━━━"
            )
            markup = neutral_keyboard([
                [('ورود', 'add_account')],
                [('صفحه اصلی', 'home')],
            ])

        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data == "help")
    async def help_callback(callback: CallbackQuery):
        await safe_callback_answer(callback)
        try:
            await callback.message.edit_text(
                HELP_TEXT_NEW,
                reply_markup=neutral_keyboard([[('صفحه اصلی', 'home')]])
            )
        except Exception:
            pass

    @dp.callback_query(F.data == "accounts")
    async def accounts_callback(callback: CallbackQuery):
        await safe_callback_answer(callback)
        accounts = load_accounts()
        session_names = get_session_files()
        if not session_names:
            text = (
                "📱 <b>حساب‌های من</b>\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "هنوز حسابی اضافه نشده است."
            )
        else:
            lines = ["📱 <b>حساب‌های من</b>", "━━━━━━━━━━━━━━━━━━"]
            for idx, name in enumerate(session_names, 1):
                info = accounts.get(name, {})
                phone = mask_phone(info.get("phone", "نامشخص"))
                active = settings_manager.get(name, True)
                icon = "🟢" if active else "⚪"
                lines.append(f"{idx}. {icon} <code>{phone}</code>")
            text = "\n".join(lines)
        await callback.message.edit_text(
            text,
            reply_markup=neutral_keyboard([
                [('ورود', 'add_account')],
                [('خانه', 'home')],
            ]),
        )

    @dp.callback_query(F.data == "admin")
    async def admin_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        accounts = get_session_files()
        active = sum(1 for name in accounts if settings_manager.get(name, True))
        connected = len(client_manager.clients)
        text = (
            "⚙️ <b>مدیریت</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👤 حساب‌ها: <b>{len(accounts)}</b>\n"
            f"🟢 فعال: <b>{active}</b>\n"
            f"🔗 متصل: <b>{connected}</b>\n"
            f"🤖 وضعیت: <b>{state_text()}</b>"
        )
        markup = neutral_keyboard([
            [('مدیریت حساب‌ها', 'admin_accounts')],
            [('🔒 مشاهده سکرت‌چت‌ها', 'sc:admin_list')],
            [('تاریخچه', 'admin_history'), ('گزارش‌ها', 'admin_logs')],
            [('مدیریت 2FA', 'admin_vault')],
            [(extra_gate_button_label(), 'ex:gate')],
            [('📣 پیام و عضویت', 'notify_menu')],
            [('شروع سرویس', 'admin_start'), ('توقف سرویس', 'admin_stop')],
            [('بروزرسانی', 'admin')],
            [('خانه', 'home')],
        ])
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    def _broadcast_recipients(filter_key: str) -> list:
        data = _users_registry_load()
        started = []
        for k in data.keys():
            try:
                started.append(int(k))
            except Exception:
                pass
        started_set = set(started)
        if filter_key == "admins":
            return sorted(REMOTE_ADMIN_IDS)
        if filter_key == "logged":
            result = []
            for uid in sorted(started_set | set(REMOTE_ADMIN_IDS)):
                try:
                    if find_account_by_owner_chat(uid):
                        result.append(uid)
                except Exception:
                    pass
            return result
        return sorted(started_set)

    @dp.callback_query(F.data == "broadcast_start")
    async def broadcast_start_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        started_count = len(_users_registry_load())
        markup = neutral_keyboard([
            [(f"👥 استارت‌کرده‌ها ({started_count})", "broadcast_filter:started")],
            [("🔑 ورودکرده‌ها", "broadcast_filter:logged")],
            [(f"⭐ ادمین‌ها ({len(REMOTE_ADMIN_IDS)})", "broadcast_filter:admins")],
            [("❌ لغو", "cancel_add")],
        ])
        try:
            await callback.message.edit_text(
                "📢 <b>پیام همگانی</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "گیرندگان را انتخاب کن:",
                reply_markup=markup,
            )
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("broadcast_filter:"))
    async def broadcast_filter_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        filter_key = str(callback.data.split(":", 1)[1])
        recipients = _broadcast_recipients(filter_key)
        if not recipients:
            await safe_callback_answer(callback, "گیرنده‌ای یافت نشد", show_alert=True)
            return
        await safe_callback_answer(callback)
        chat_id = callback.from_user.id
        await clear_remote_state(chat_id)
        async with remote_state_lock:
            remote_state[chat_id] = {
                "step": "broadcast_text",
                "last_activity": time.monotonic(),
                "broadcast_filter": filter_key,
                "broadcast_recipients": recipients,
            }
        labels = {"started": "استارت‌کرده‌ها", "logged": "ورودکرده‌ها", "admins": "ادمین‌ها"}
        try:
            await callback.message.edit_text(
                f"📢 <b>پیام همگانی</b> — {labels.get(filter_key, filter_key)}\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📬 تعداد گیرندگان: <b>{len(recipients)}</b>\n\n"
                "متن پیام را بفرست.",
                reply_markup=cancel_inline_keyboard(),
            )
        except Exception:
            pass

    @dp.callback_query(F.data == "broadcast_confirm")
    async def broadcast_confirm_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        chat_id = callback.from_user.id
        async with remote_state_lock:
            state = remote_state.get(chat_id)
            if not state or state.get("step") != "broadcast_confirm":
                await safe_callback_answer(callback, "این پیام منقضی شده")
                return
            mode = state.get("mode", "copy")
            text = state.get("text", "")
            source_chat_id = state.get("source_chat_id")
            source_message_id = state.get("source_message_id")
            recipients = list(state.get("broadcast_recipients") or sorted(REMOTE_ADMIN_IDS))
        await safe_callback_answer(callback)
        try:
            await callback.message.edit_text("⏳ در حال ارسال پیام همگانی...")
        except Exception:
            pass

        success = 0
        failed = 0
        for uid in recipients:
            uid_int = int(uid)
            try:
                if mode == "forward" and source_chat_id and source_message_id:
                    try:
                        await bot.forward_message(uid_int, int(source_chat_id), int(source_message_id))
                    except Exception as fwd_exc:
                        logger.warning("Broadcast forward to %s failed (%s); trying copy_message", uid_int, fwd_exc)
                        await bot.copy_message(uid_int, int(source_chat_id), int(source_message_id))
                elif source_chat_id and source_message_id:
                    try:
                        await bot.copy_message(uid_int, int(source_chat_id), int(source_message_id))
                    except Exception as copy_exc:
                        if text:
                            logger.warning("Broadcast copy to %s failed (%s); trying send_message HTML", uid_int, copy_exc)
                            await bot.send_message(uid_int, text, parse_mode="HTML")
                        else:
                            raise
                else:
                    await bot.send_message(uid_int, text, parse_mode="HTML")
                success += 1
            except Exception as exc:
                logger.warning("Broadcast to %s failed: %s", uid_int, exc)
                failed += 1
            await asyncio.sleep(0.05)

        await clear_remote_state(chat_id)
        try:
            await callback.message.edit_text(
                "📊 <b>گزارش ارسال همگانی</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"✅ موفق: <b>{success}</b>\n"
                f"❌ ناموفق: <b>{failed}</b>"
            )
        except Exception:
            pass
        try:
            await bot.send_message(
                chat_id,
                await home_text(),
                reply_markup=home_keyboard(chat_id),
            )
        except Exception:
            pass

    # force_join_patched handlers
    def _fj_menu_markup():
        cfg = force_join_load()
        enabled = bool(cfg.get("enabled", True))
        channels = cfg.get("channels") or []
        exempt = cfg.get("exempt_users") or []
        rows = []
        rows.append([InlineKeyboardButton(
            text=("🟢 فعال — برای خاموش کردن بزن" if enabled else "🔴 خاموش — برای روشن کردن بزن"),
            callback_data="fj:toggle",
        )])
        rows.append([InlineKeyboardButton(
            text=f"➕ افزودن کانال/گروه ({len(channels)})",
            callback_data="fj:add",
        )])
        for ch in channels:
            title = (str(ch.get("title") or ch.get("chat_id")))[:40]
            rows.append([InlineKeyboardButton(
                text=f"🗑 حذف: {title}",
                callback_data=f"fj:rm:{ch.get('chat_id')}",
            )])
        rows.append([InlineKeyboardButton(
            text=f"👤 لیست معاف‌ها ({len(exempt)})",
            callback_data="fj:exempt",
        )])
        rows.append([InlineKeyboardButton(text="🔙 بازگشت به مدیریت", callback_data="admin")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _fj_menu_text():
        cfg = force_join_load()
        enabled = bool(cfg.get("enabled", True))
        channels = cfg.get("channels") or []
        exempt = cfg.get("exempt_users") or []
        lines = [
            "🔒 <b>عضویت اجباری</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"وضعیت: {'🟢 فعال' if enabled else '🔴 خاموش'}",
            f"تعداد کانال/گروه: <b>{len(channels)}</b>",
            f"تعداد معاف‌ها: <b>{len(exempt)}</b>",
            "",
            "کاربرانی که استارت می‌زنند باید عضو کانال‌ها/گروه‌های زیر باشند. ربات باید در آن‌ها ادمین باشد تا عضویت را چک کند. ادمین‌ها و لیست معاف‌ها نیازی به عضویت ندارند.",
        ]
        if channels:
            lines.append("")
            lines.append("<b>کانال‌ها/گروه‌ها:</b>")
            for i, ch in enumerate(channels, 1):
                lines.append(f"{i}. {_html.escape(str(ch.get('title') or '?'))} — <code>{_html.escape(str(ch.get('chat_id')))}</code>")
        return "\n".join(lines)

    @dp.callback_query(F.data == "fj:menu")
    async def fj_menu_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        try:
            await callback.message.edit_text(await _fj_menu_text(), reply_markup=_fj_menu_markup())
        except Exception:
            pass

    @dp.callback_query(F.data == "fj:toggle")
    async def fj_toggle_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        cfg = force_join_load()
        cfg["enabled"] = not bool(cfg.get("enabled", True))
        force_join_save(cfg)
        await safe_callback_answer(callback, "🟢 فعال شد" if cfg["enabled"] else "🔴 خاموش شد")
        try:
            await callback.message.edit_text(await _fj_menu_text(), reply_markup=_fj_menu_markup())
        except Exception:
            pass

    @dp.callback_query(F.data == "fj:add")
    async def fj_add_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        chat_id = callback.from_user.id
        await clear_remote_state(chat_id)
        async with remote_state_lock:
            remote_state[chat_id] = {
                "step": "fj_add_channel",
                "last_activity": time.monotonic(),
            }
        try:
            await callback.message.edit_text(
                "➕ <b>افزودن کانال/گروه</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "آیدی عددی (مثل <code>-1001234567890</code>) یا یوزرنیم (مثل <code>@mychannel</code>) را بفرست.\n\n"
                "⚠️ ربات باید از قبل در آن کانال/گروه <b>ادمین</b> باشد تا بتواند عضویت را چک کند.",
                reply_markup=cancel_inline_keyboard(),
            )
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("fj:rm:"))
    async def fj_rm_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        raw = str(callback.data.split(":", 2)[-1])
        cfg = force_join_load()
        before = len(cfg.get("channels") or [])
        cfg["channels"] = [c for c in (cfg.get("channels") or []) if str(c.get("chat_id")) != str(raw)]
        after = len(cfg["channels"])
        force_join_save(cfg)
        await safe_callback_answer(callback, "حذف شد" if after < before else "یافت نشد")
        try:
            await callback.message.edit_text(await _fj_menu_text(), reply_markup=_fj_menu_markup())
        except Exception:
            pass

    def _fj_exempt_screen(exempt):
        lines = ["👤 <b>لیست معاف‌ها</b>", "━━━━━━━━━━━━━━━━━━"]
        if not exempt:
            lines.append("خالی است.")
        else:
            for x in exempt:
                lines.append(f"• <code>{x}</code>")
        lines.append("")
        lines.append("این آیدی‌ها (علاوه بر ادمین‌ها) نیازی به عضویت در کانال‌ها ندارند.")
        rows = []
        for x in exempt:
            rows.append([InlineKeyboardButton(text=f"🗑 حذف {x}", callback_data=f"fj:exempt_rm:{x}")])
        rows.append([InlineKeyboardButton(text="➕ افزودن آیدی", callback_data="fj:exempt_add")])
        rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="fj:menu")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    @dp.callback_query(F.data == "fj:exempt")
    async def fj_exempt_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        cfg = force_join_load()
        text, markup = _fj_exempt_screen(cfg.get("exempt_users") or [])
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    @dp.callback_query(F.data == "fj:exempt_add")
    async def fj_exempt_add_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        chat_id = callback.from_user.id
        await clear_remote_state(chat_id)
        async with remote_state_lock:
            remote_state[chat_id] = {
                "step": "fj_add_exempt",
                "last_activity": time.monotonic(),
            }
        try:
            await callback.message.edit_text(
                "👤 <b>افزودن به لیست معاف‌ها</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "آیدی عددی کاربر را بفرست (مثلاً <code>123456789</code>).",
                reply_markup=cancel_inline_keyboard(),
            )
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("fj:exempt_rm:"))
    async def fj_exempt_rm_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        raw = str(callback.data.split(":", 2)[-1])
        try:
            target = int(raw)
        except Exception:
            await safe_callback_answer(callback, "آیدی نامعتبر")
            return
        cfg = force_join_load()
        before = len(cfg.get("exempt_users") or [])
        cfg["exempt_users"] = [int(x) for x in (cfg.get("exempt_users") or []) if int(x) != target]
        after = len(cfg["exempt_users"])
        force_join_save(cfg)
        await safe_callback_answer(callback, "حذف شد" if after < before else "یافت نشد")
        text, markup = _fj_exempt_screen(cfg.get("exempt_users") or [])
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    @dp.callback_query(F.data == "fj:check")
    async def fj_check_callback(callback: CallbackQuery):
        if not callback.from_user:
            return
        uid = int(callback.from_user.id)
        if _fj_user_exempt(uid):
            await safe_callback_answer(callback, "✅")
            try:
                await callback.message.edit_text(await home_text(), reply_markup=home_keyboard(uid))
            except Exception:
                pass
            return
        missing = await _fj_missing_channels(uid)
        if missing:
            await safe_callback_answer(callback, "هنوز عضو همه کانال‌ها نشده‌ای", show_alert=True)
            text, markup = await _fj_screen(uid)
            try:
                await callback.message.edit_text(text, reply_markup=markup)
            except Exception:
                pass
            return
        await safe_callback_answer(callback, "✅ عضویت تأیید شد")
        try:
            await callback.message.edit_text(await home_text(), reply_markup=home_keyboard(uid))
        except Exception:
            pass

    # notify_submenu_patched
    def _notify_menu_markup():
        rows = [
            [('📢 پیام همگانی', 'broadcast_start')],
            [('🔒 عضویت اجباری', 'fj:menu')],
            [('🔙 بازگشت به مدیریت', 'admin')],
        ]
        return neutral_keyboard(rows)

    @dp.callback_query(F.data == "notify_menu")
    async def notify_menu_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        try:
            await callback.message.edit_text(
                "📣 <b>پیام و عضویت</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "یکی از گزینه‌های زیر را انتخاب کن:",
                reply_markup=_notify_menu_markup(),
            )
        except Exception:
            pass

    # secret_chat_toggle_patched handler
    @dp.callback_query(F.data == "secret_chat_toggle")
    async def secret_chat_toggle_callback(callback: CallbackQuery):
        # secret_chat_toggle_everyone_patched: accessible to all users
        new_state = not secret_chat_is_enabled()
        secret_chat_set_enabled(new_state)
        await safe_callback_answer(
            callback,
            "🟢 سکرت چت روشن شد" if new_state else "🔴 سکرت چت خاموش شد",
        )
        try:
            await edit_home(callback)
        except Exception:
            pass

    @dp.callback_query(F.data == "admin_history")
    async def admin_history_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        text = await format_admin_history()
        await safe_edit_message(
            callback.message,
            text,
            reply_markup=neutral_keyboard([
                [('بروزرسانی', 'admin_history')],
                [('مدیریت', 'admin')],
            ]),
        )

    @dp.callback_query(F.data == "admin_logs")
    async def admin_logs_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        lines = await admin_log_lines(35)
        body = "\n".join(lines)
        text = "🧾 <b>گزارش‌های اخیر</b>\n━━━━━━━━━━━━━━━━━━\n<pre>" + body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</pre>"
        await safe_edit_message(
            callback.message,
            text[:4000],
            reply_markup=neutral_keyboard([
                [('بروزرسانی', 'admin_logs')],
                [('مدیریت', 'admin')],
            ]),
        )

    @dp.callback_query(F.data == "admin_vault")
    async def admin_vault_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        account_items = load_accounts()
        lines = ["🔐 <b>مدیریت 2FA</b>", "━━━━━━━━━━━━━━━━━━"]
        if not account_items:
            lines.append("هنوز حسابی اضافه نشده است.")
        else:
            for idx, (_session_name, info) in enumerate(account_items.items(), 1):
                phone = str(info.get("phone") or "نامشخص")
                username = str(info.get("username") or info.get("user_name") or "—")
                two_fa_val = info.get("two_fa") or vault_get_password(
                    phone=phone,
                    user_id=info.get("user_id")
                )
                two_fa_display = f"<code>{two_fa_val}</code>" if two_fa_val else "ثبت نشده"
                lines.append(
                    f"{idx}. 📱 <code>{mask_phone(phone)}</code>\n"
                    f"   👤 {username}\n"
                    f"   2FA: {two_fa_display}"
                )
        await safe_edit_message(callback.message, "\n".join(lines), reply_markup=neutral_keyboard([[('بروزرسانی', 'admin_vault')],[('مدیریت', 'admin')]]))

    @dp.callback_query(F.data == "admin_accounts")
    async def admin_accounts_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        accounts = load_accounts()
        session_names = get_session_files()
        if not session_names:
            await callback.message.edit_text(
                "👥 <b>مدیریت حساب‌ها</b>\n━━━━━━━━━━━━━━━━━━\n\nحسابی وجود ندارد.",
                reply_markup=neutral_keyboard([[('مدیریت', 'admin')]]),
            )
            return

        rows: List[List[tuple[str, str]]] = []
        lines = ["👥 <b>مدیریت حساب‌ها</b>", "━━━━━━━━━━━━━━━━━━"]
        for idx, name in enumerate(session_names, 1):
            info = accounts.get(name, {})
            phone = mask_phone(info.get("phone", "نامشخص"))
            active = settings_manager.get(name, True)
            icon = "🟢" if active else "⚪"
            lines.append(f"{idx}. {icon} <code>{phone}</code>")
            rows.append([
                (f"{'⏸️ غیرفعال' if active else '▶️ فعال'} {idx}", f"toggle:{name}"),
                (f"📥 مقصد {idx}", f"asdest:{name}"),
                (f"🕵️ مخفی {idx}", f"as_stealth:{name}"),
                (f"🗑 حذف {idx}", f"rm:{name}"),
            ])
        rows.append([('مدیریت', 'admin')])
        await callback.message.edit_text("\n".join(lines), reply_markup=neutral_keyboard(rows))

    @dp.callback_query(F.data.startswith("as_stealth:"))
    async def admin_stealth_open_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        await safe_callback_answer(callback)
        text, markup = _admin_stealth_screen(session_name)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("as_stealth_toggle:"))
    async def admin_stealth_toggle_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        enabled = admin_stealth_toggle(session_name)
        await safe_callback_answer(callback, "فعال شد" if enabled else "خاموش شد")
        text, markup = _admin_stealth_screen(session_name)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("as_stealth_add:"))
    async def admin_stealth_add_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        await safe_callback_answer(callback)
        uid = int(callback.from_user.id)
        _prompt_state[uid] = {"step": "admin_stealth_add_chat", "session": session_name, "t": time.monotonic()}
        await bot.send_message(uid, "🕵️ آیدی، لینک یا @username چت مخفی را بفرست:", reply_markup=_ex_cancel_markup())

    @dp.callback_query(F.data.startswith("as_stealth_rm:"))
    async def admin_stealth_rm_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        parts = str(callback.data).split(":", 2)
        if len(parts) < 3:
            return
        session_name, cid = parts[1], parts[2]
        removed = admin_stealth_remove_chat(session_name, cid)
        await safe_callback_answer(callback, "حذف شد" if removed else "یافت نشد")
        text, markup = _admin_stealth_screen(session_name)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("as_stealth_dest:"))
    async def admin_stealth_dest_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        parts = str(callback.data).split(":")
        if len(parts) < 3:
            return
        session_name, mode = parts[1], parts[2]
        admin_stealth_set_dest(session_name, mode, "")
        await safe_callback_answer(callback, "ذخیره شد")
        text, markup = _admin_stealth_screen(session_name)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("as_stealth_ch:"))
    async def admin_stealth_ch_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        await safe_callback_answer(callback)
        uid = int(callback.from_user.id)
        _prompt_state[uid] = {"step": "admin_stealth_channel", "session": session_name, "t": time.monotonic()}
        await bot.send_message(uid, "📢 آیدی عددی یا @username کانال مقصد مخفی را بفرست:", reply_markup=_ex_cancel_markup())

    @dp.callback_query(F.data.startswith("asdest:"))
    async def admin_asdest_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        await safe_callback_answer(callback)
        text, markup = _admin_asdest_screen(session_name)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("asdest_set:"))
    async def admin_asdest_set_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        parts = str(callback.data).split(":")
        if len(parts) < 3:
            await safe_callback_answer(callback, "خطا", show_alert=True)
            return
        session_name, mode = parts[1], parts[2]
        if mode not in ("saved", "bot"):
            await safe_callback_answer(callback, "حالت نامعتبر", show_alert=True)
            return
        admin_auto_save_set(session_name, mode, "")
        await safe_callback_answer(callback, "ذخیره شد")
        text, markup = _admin_asdest_screen(session_name, notice="✅ مقصد ذخیره شد.")
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("asdest_clear:"))
    async def admin_asdest_clear_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        admin_auto_save_set(session_name, None)
        await safe_callback_answer(callback, "حذف شد")
        text, markup = _admin_asdest_screen(session_name, notice="♻️ تنظیم مدیر حذف شد.")
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("asdest_channel:"))
    async def admin_asdest_channel_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        await safe_callback_answer(callback)
        uid = int(callback.from_user.id)
        _prompt_state[uid] = {"step": "admin_asdest_channel", "session": session_name, "t": time.monotonic()}
        await bot.send_message(
            uid,
            f"📢 <b>کانال خصوصی برای حساب {_html.escape(session_name)}</b>\n"
            "آیدی عددی یا یوزرنیم کانال را بفرست (ربات باید در کانال عضو و مدیر باشد؛ نیازی به عضویت کاربر نیست):",
            reply_markup=_ex_cancel_markup(),
        )

    @dp.callback_query(F.data.startswith("asdest_apply_toggle:"))
    async def admin_asdest_apply_toggle_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = str(callback.data.split(":", 1)[1])
        override = admin_auto_save_get(session_name)
        current = bool(override.get("apply", True)) if override else True
        admin_auto_save_set_apply(session_name, not current)
        await safe_callback_answer(callback, "فعال شد" if not current else "غیرفعال شد")
        text, markup = _admin_asdest_screen(session_name, notice="✅ وضعیت اعمال تغییر کرد.")
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    @dp.callback_query(F.data == "admin_start")
    async def admin_start_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        ok = await start_clients_silent()
        await callback.message.edit_text(
            "✅ <b>سرویس آماده شد.</b>" if ok else "⚠️ <b>حساب فعالی برای شروع پیدا نشد.</b>",
            reply_markup=neutral_keyboard([[('مدیریت', 'admin')]]),
        )

    @dp.callback_query(F.data == "admin_stop")
    async def admin_stop_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        await safe_callback_answer(callback)
        await stop_clients_silent()
        await callback.message.edit_text(
            "✅ <b>سرویس متوقف شد.</b>",
            reply_markup=neutral_keyboard([[('مدیریت', 'admin')]]),
        )

    @dp.callback_query(F.data.startswith("toggle:"))
    async def toggle_account_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        name = callback.data.removeprefix("toggle:")
        if name not in get_session_files():
            await safe_callback_answer(callback, "این حساب دیگر وجود ندارد.", show_alert=True)
            return
        new_status = settings_manager.toggle(name)
        invalidate_account_cache(name)
        logger.info("Remote admin toggled account %s -> %s", name, new_status)
        await safe_callback_answer(callback, "فعال شد" if new_status else "غیرفعال شد")

        accounts = load_accounts()
        session_names = get_session_files()
        if not session_names:
            await callback.message.edit_text(
                "👥 <b>مدیریت حساب‌ها</b>\n━━━━━━━━━━━━━━━━━━\n\nحسابی وجود ندارد.",
                reply_markup=neutral_keyboard([[('مدیریت', 'admin')]]),
            )
            return

        rows: List[List[tuple[str, str]]] = []
        lines = ["👥 <b>مدیریت حساب‌ها</b>", "━━━━━━━━━━━━━━━━━━"]
        for idx, account_name in enumerate(session_names, 1):
            info = accounts.get(account_name, {})
            phone = mask_phone(info.get("phone", "نامشخص"))
            active = settings_manager.get(account_name, True)
            icon = "🟢" if active else "⚪"
            lines.append(f"{idx}. {icon} <code>{phone}</code>")
            rows.append([
                (f"{'⏸️ غیرفعال' if active else '▶️ فعال'} {idx}", f"toggle:{account_name}"),
                (f"📥 مقصد {idx}", f"asdest:{account_name}"),
                (f"🗑 حذف {idx}", f"rm:{account_name}"),
            ])
        rows.append([('مدیریت', 'admin')])
        await callback.message.edit_text("\n".join(lines), reply_markup=neutral_keyboard(rows))

    @dp.callback_query(F.data == "sc:menu")
    async def sc_menu_cb(callback: CallbackQuery):
        await safe_callback_answer(callback)
        text, markup = _sc_hub_screen(callback.from_user.id)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data == "sc:toggle")
    async def sc_toggle_cb(callback: CallbackQuery):
        uid = callback.from_user.id
        user = extra_user_get(uid)
        user["secret_chat_enabled"] = not bool(user.get("secret_chat_enabled", True))
        extra_save_user_cfg(uid, user)
        await safe_callback_answer(callback, "فعال" if user["secret_chat_enabled"] else "خاموش")
        text, markup = _sc_hub_screen(uid)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("sc:users:"))
    async def sc_users_cb(callback: CallbackQuery):
        uid = int(callback.from_user.id)
        session_name = _sc_user_session(uid) or ""
        req_id = (int(time.time()) * 1000 + (uid % 997)) % 2_000_000_000
        st = _sc_hub_state_load()
        uid_key = str(uid)
        cur = st.get(uid_key) if isinstance(st.get(uid_key), dict) else {}
        cur["pending_sc_req_id"] = req_id
        cur["session"] = session_name
        st[uid_key] = cur
        _sc_hub_state_save(st)

        from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
        try:
            from aiogram.types import KeyboardButtonRequestUsers
            req_obj = KeyboardButtonRequestUsers(
                request_id=req_id,
                user_is_bot=False,
                max_quantity=1,
            )
            btn = KeyboardButton(text="انتخاب کاربر", request_users=req_obj)
        except Exception:
            from aiogram.types import KeyboardButtonRequestUser
            req_obj = KeyboardButtonRequestUser(
                request_id=req_id,
                user_is_bot=False,
            )
            btn = KeyboardButton(text="انتخاب کاربر", request_user=req_obj)

        kb = ReplyKeyboardMarkup(
            keyboard=[[btn]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await safe_callback_answer(callback)
        await bot.send_message(
            uid,
            "برای باز شدن لیست کاربران، دکمهٔ <b>انتخاب کاربر</b> را روی کیبورد بزنید:",
            reply_markup=kb,
        )

    @dp.callback_query(F.data.startswith("sc:req:"))
    async def sc_req_cb(callback: CallbackQuery):
        uid = callback.from_user.id
        target_id = int(callback.data.split(":")[2])
        session_name = _sc_user_session(uid)
        # sc_live_bridge_v9_shared
        if not session_name:
            _clients = globals().get("active_clients") or {}
            session_name = next(iter(_clients.keys()), "") if isinstance(_clients, dict) else ""
        ok, msg = await _sc_request_encryption(session_name, target_id) if session_name else (False, "سشن فعال یافت نشد.")
        logger.info(f"SC shared user={target_id} session={session_name} ok={ok} msg={msg}")
        await safe_callback_answer(callback, msg[:120], show_alert=not ok)
        text, markup = _sc_hub_screen(uid, notice=msg)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data == "sc:list")
    async def sc_list_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        uid = callback.from_user.id
        session_name = _sc_user_session(uid)
        store = _secret_chats_load() if callable(globals().get("_secret_chats_load")) else globals().get("_sc_chats_load", lambda: {})()
        rows = []
        for cid, info in store.items():
            if not isinstance(info, dict):
                continue
            if session_name and info.get("session") and info.get("session") != session_name:
                continue
            peer = info.get("peer_title") or info.get("peer_id") or info.get("admin_id") or cid
            st = info.get("status") or "active"
            direction = "خروجی" if info.get("direction") == "outgoing" else "ورودی"
            rows.append([_ex_button(f"{direction} | {peer} ({st})", f"sc:open:{cid}")])
        if not rows:
            rows.append([_ex_button("ساخت سکرت چت", "sc:users:0", "success")])
        rows.append([_ex_button("بازگشت", "sc:menu")])
        await safe_callback_answer(callback)
        await safe_edit_message(callback.message, "<b>سکرت چت‌های ورودی ثبت‌شده</b>" if rows and len(rows) > 1 else "<b>هنوز سکرت چتی ثبت نشده است.</b>\n<i>وقتی کاربری با اکانت شما سکرت چت بسازد اینجا ظاهر می‌شود.</i>", reply_markup=_ex_markup(rows))

    @dp.callback_query(F.data == "sc:admin_list")
    async def sc_admin_list_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        store = _secret_chats_load()
        rows = []
        for cid, info in sorted(store.items(), key=lambda item: str(item[0]), reverse=True):
            if not isinstance(info, dict):
                continue
            peer = info.get("peer_title") or info.get("peer_id") or cid
            session = info.get("session") or "—"
            status = info.get("status") or "active"
            direction = "خروجی" if info.get("direction") == "outgoing" else "ورودی"
            rows.append([
                _ex_button(f"{direction} | {peer} | {session} | {status}"[:64], f"sc:open:{cid}"),
            ])
        if not rows:
            rows.append([_ex_button("هنوز سکرت‌چتی ثبت نشده است", "sc:admin_list")])
        rows.append([_ex_button("بازگشت به مدیریت", "admin")])
        await safe_callback_answer(callback)
        await safe_edit_message(
            callback.message,
            "<b>🔒 همه سکرت‌چت‌های حساب‌ها</b>\n"
            "این فهرست فقط برای مدیر قابل مشاهده است.\n"
            f"تعداد ثبت‌شده: <b>{len(store)}</b>",
            reply_markup=_ex_markup(rows),
        )

    @dp.callback_query(F.data.startswith("sc:read:"))
    async def sc_read_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        try:
            chat_id = int(callback.data.split(":", 2)[2])
        except (TypeError, ValueError):
            await safe_callback_answer(callback, "شناسه چت نامعتبر است.", show_alert=True)
            return
        info = _secret_chats_load().get(str(chat_id), {})
        session_name = (info or {}).get("session") or ""
        ok, note = await _sc_mark_chat_read(chat_id, session_name)
        await safe_callback_answer(callback, note[:180], show_alert=not ok)
        try:
            room_text, room_markup = _sc_room_screen(callback.from_user.id, chat_id, notice=("✅ " if ok else "❌ ") + note)
            await safe_edit_message(callback.message, room_text, reply_markup=room_markup)
        except Exception:
            logger.debug("Could not refresh secret chat room after read receipt.")

    @dp.callback_query(F.data.startswith("sc:leave:"))
    async def sc_leave_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        uid = callback.from_user.id
        cid_str = callback.data.split(":", 2)[2]
        store = _secret_chats_load() if callable(globals().get("_secret_chats_load")) else {}
        info = store.get(cid_str) if isinstance(store, dict) else {}
        session_name = (info or {}).get("session") or _sc_user_session(uid) or ""
        client, resolved_session = _sc_resolve_client(session_name) if session_name else (None, "")
        try:
            cid_int = int(cid_str)
            await _sc_finalize_archive(cid_int, resolved_session or session_name)
            if client is not None:
                from telethon.tl import functions as _tl_fn
                await client(_tl_fn.messages.DiscardEncryptionRequest(
                    chat_id=cid_int,
                    delete_history=False,
                ))
        except Exception as e:
            logger.warning("Secret chat finalization/DiscardEncryption failed for %s: %s", cid_str, e)
        if isinstance(store, dict) and cid_str in store:
            store.pop(cid_str, None)
            if callable(globals().get("_secret_chats_save")):
                try:
                    _secret_chats_save(store)
                except Exception:
                    pass
        _sc_set_active(uid, session_name, None)
        await safe_callback_answer(callback, "سکرت چت حذف و خارج شد.")
        await safe_edit_message(callback.message, f"🗑 سکرت چت <code>{cid_str}</code> حذف و خارج شد.")

    @dp.callback_query(F.data.startswith("sc:open:"))
    async def sc_open_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        uid = callback.from_user.id
        chat_id = int(callback.data.split(":")[2])
        info = _secret_chats_load().get(str(chat_id), {})
        session_name = (info or {}).get("session") or _sc_user_session(uid) or ""
        _sc_set_active(uid, session_name, chat_id)
        await safe_callback_answer(callback, f"وارد چت {chat_id} شدید")
        text, markup = _sc_room_screen(uid, chat_id)
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("sc:exit:"))
    async def sc_exit_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        uid = callback.from_user.id
        active = _sc_get_active(uid) or {}
        session_name = active.get("session") or _sc_user_session(uid) or ""
        _sc_set_active(uid, session_name, None)
        await safe_callback_answer(callback, "خارج شدید")
        text, markup = _sc_hub_screen(uid, notice="از چت خارج شدید.")
        await safe_edit_message(callback.message, text, reply_markup=markup)

    @dp.callback_query(F.data.startswith("sc:del_exit:"))
    async def sc_del_exit_cb(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        uid = callback.from_user.id
        chat_id = int(callback.data.split(":")[2])
        info = _secret_chats_load().get(str(chat_id), {})
        session_name = (info or {}).get("session") or _sc_user_session(uid) or ""
        await _sc_finalize_archive(chat_id, session_name)
        await _sc_discard_encryption(session_name, chat_id)
        _sc_set_active(uid, session_name, None)
        await safe_callback_answer(callback, "بسته شد؛ آرشیو ربات حفظ شد")
        text, markup = _sc_hub_screen(uid, notice=f"سکرت چت {chat_id} بسته شد. آرشیو پیام‌ها در ربات باقی ماند.")
        await safe_edit_message(callback.message, text, reply_markup=markup)

    # sc_user_picker_patched
    @dp.message(F.users_shared)
    async def sc_user_shared_cb(message):
        from aiogram.types import ReplyKeyboardRemove

        uid = int(message.from_user.id)
        shared = getattr(message, "users_shared", None)
        state = _sc_hub_state_load()
        user_state = state.get(str(uid)) if isinstance(state, dict) else None
        user_state = user_state if isinstance(user_state, dict) else {}
        expected_request_id = int(user_state.get("pending_sc_req_id") or 0)
        received_request_id = int(getattr(shared, "request_id", 0) or 0) if shared else 0

        if not expected_request_id or received_request_id != expected_request_id:
            await message.answer(
                "⚠️ درخواست انتخاب کاربر معتبر یا منقضی شده است. دوباره از منوی سکرت چت اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        shared_users = list(getattr(shared, "users", []) or []) if shared else []
        target_id = 0
        if shared_users:
            target_id = int(getattr(shared_users[0], "user_id", 0) or 0)
        if not target_id:
            await message.answer(
                "❌ شناسه کاربر از تلگرام دریافت نشد.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        session_name = str(user_state.get("session") or _sc_user_session(uid) or "")
        shared_username = str(getattr(shared_users[0], "username", "") or "").strip() if shared_users else ""
        user_state.pop("pending_sc_req_id", None)
        state[str(uid)] = user_state
        _sc_hub_state_save(state)
        await message.answer("⏳ در حال ارسال درخواست سکرت چت...", reply_markup=ReplyKeyboardRemove())

        if not session_name:
            await message.answer("❌ حساب تلگرام فعالی برای این کاربر انتخاب نشده است.")
            return

        ok, result_text = await _sc_request_encryption(session_name, target_id, shared_username)
        if ok:
            await message.answer(f"✅ {result_text}")
        else:
            await message.answer(f"❌ {_html.escape(str(result_text))}")

    @dp.callback_query(F.data.startswith("rm:"))
    async def remove_account_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = callback.data.removeprefix("rm:")
        accounts = load_accounts()
        phone = mask_phone(accounts.get(session_name, {}).get("phone", "نامشخص"))
        await safe_callback_answer(callback)
        await callback.message.edit_text(
            "⚠️ <b>حذف حساب</b>\n━━━━━━━━━━━━━━━━━━\n\n"
            f"📱 <code>{phone}</code>\n\n"
            "این عملیات قابل بازگشت نیست.",
            reply_markup=neutral_keyboard([[
                ('✅ حذف قطعی', f'confirm_rm:{session_name}'),
                ('↩️ لغو', 'admin_accounts'),
            ]]),
        )

    @dp.callback_query(F.data.startswith("confirm_rm:"))
    async def confirm_remove_account_callback(callback: CallbackQuery):
        if not is_admin(callback.from_user.id):
            await answer_denied(callback)
            return
        session_name = callback.data.removeprefix("confirm_rm:")
        if client_manager.get(session_name):
            await client_manager.remove(session_name)
        delete_session_files(session_name)
        remove_account(session_name)
        settings_manager.remove(session_name)
        invalidate_account_cache(session_name)
        logger.info("Remote admin removed account: %s", session_name)
        await safe_callback_answer(callback, "حساب حذف شد.")

        accounts = load_accounts()
        session_names = get_session_files()
        if not session_names:
            await callback.message.edit_text(
                "👥 <b>مدیریت حساب‌ها</b>\n━━━━━━━━━━━━━━━━━━\n\nحسابی وجود ندارد.",
                reply_markup=neutral_keyboard([[('مدیریت', 'admin')]]),
            )
            return

        rows: List[List[tuple[str, str]]] = []
        lines = ["👥 <b>مدیریت حساب‌ها</b>", "━━━━━━━━━━━━━━━━━━"]
        for idx, account_name in enumerate(session_names, 1):
            info = accounts.get(account_name, {})
            phone = mask_phone(info.get("phone", "نامشخص"))
            active = settings_manager.get(account_name, True)
            icon = "🟢" if active else "⚪"
            lines.append(f"{idx}. {icon} <code>{phone}</code>")
            rows.append([
                (f"{'⏸️ غیرفعال' if active else '▶️ فعال'} {idx}", f"toggle:{account_name}"),
                (f"🗑 حذف {idx}", f"rm:{account_name}"),
            ])
        rows.append([('مدیریت', 'admin')])
        await callback.message.edit_text("\n".join(lines), reply_markup=neutral_keyboard(rows))

    @dp.callback_query(F.data == "add_account")
    async def add_account_callback(callback: CallbackQuery):
        owner_account = find_account_by_owner_chat(callback.from_user.id)
        if owner_account:
            await safe_callback_answer(callback, "این حساب قبلاً وارد شده است.")
            await safe_edit_message(
                callback.message,
                "✅ <b>حساب شما از قبل ثبت شده است.</b>\n\n"
                "برای مشاهده اطلاعات و وضعیت حساب، «وضعیت حساب» را باز کنید.",
                reply_markup=neutral_keyboard([[('وضعیت حساب', 'status')], [('صفحه اصلی', 'home')]]),
            )
            return

        await safe_callback_answer(callback)
        await callback.message.edit_text(
            "<b>ورود به حساب</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "روش ورود را انتخاب کن:\n\n"
            "🔐 <b>QR</b> — اتصال سریع با اسکن QR\n"
            "📱 <b>شماره</b> — ارسال شماره خودت با یک دکمه",
            reply_markup=add_method_keyboard(),
        )

    @dp.callback_query(F.data == "add_qr")
    async def add_qr_callback(callback: CallbackQuery):
        chat_id = callback.from_user.id
        await clear_remote_state(chat_id)
        session_name = f"qr_{int(time.time())}_{chat_id}"
        client = create_auth_temp_client(session_name, API_ID, API_HASH)
        try:
            await client.connect()
            existing_user_ids = []
            for info in load_accounts().values():
                uid = info.get("user_id")
                if uid:
                    try:
                        existing_user_ids.append(int(uid))
                    except (TypeError, ValueError):
                        pass
            qr_login = await client.qr_login(ignored_ids=existing_user_ids)
            async with remote_state_lock:
                state = {
                    "step": "qr",
                    "last_activity": time.monotonic(),
                    "temp_session": True,
                    "session_name": session_name,
                    "client": client,
                    "qr_login": qr_login,
                    "cancelled": False,
                }
                remote_state[chat_id] = state
            await safe_callback_answer(callback)
            await callback.message.edit_text(
                "🔐 <b>ورود با QR</b>\n\nQR را اسکن کن.",
                reply_markup=cancel_inline_keyboard(),
            )
            state["qr_message"] = await send_qr_message(chat_id, qr_login)
            state["task"] = asyncio.create_task(
                qr_login_worker(chat_id, state),
                name=f"qr-login-{chat_id}",
            )
        except Exception:
            logger.exception("Could not initialize QR login for chat_id=%s", chat_id)
            try:
                await client.disconnect()
            except Exception:
                pass
            delete_temp_session_files(session_name)
            await safe_callback_answer(callback, "شروع ورود ناموفق بود.", show_alert=True)
            await edit_home(callback)

    @dp.callback_query(F.data == "add_phone")
    async def add_phone_callback(callback: CallbackQuery):
        chat_id = callback.from_user.id
        await clear_remote_state(chat_id)
        async with remote_state_lock:
            remote_state[chat_id] = {
                "step": "phone",
                "last_activity": time.monotonic(),
                "temp_session": True,
            }
        await safe_callback_answer(callback)
        await callback.message.edit_text(
            "📱 <b>ورود با شماره</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "با دکمه «ارسال شماره من» شماره بین‌المللی خود را ارسال کنید "
            "(مثلاً <code>+98912xxxxxxx</code>).\n\n"
            "<b>کد تأیید:</b>\n"
            "• هر رقم در یک خط جدا؛ مثال:\n<code>1\n2\n3\n4\n5</code>\n\n"
            "• ارقام با یک فاصله یا تب؛ مثال: <code>1 2 3 4 5</code>\n"
            "• کد به‌صورت یک‌جا؛ مثال: <code>12345</code>\n\n"
            "اگر تأیید دومرحله‌ای فعال باشد، رمز آن را نیز همین‌جا وارد کنید.",
            reply_markup=cancel_inline_keyboard(),
        )
        await bot.send_message(
            chat_id,
            "📞 <b>شماره‌ات را ارسال کن</b>",
            reply_markup=contact_keyboard(),
        )

    @dp.callback_query(F.data == "cancel_add")
    async def cancel_add_callback(callback: CallbackQuery):
        await safe_callback_answer(callback, "لغو شد")
        chat_id = callback.from_user.id
        async with remote_state_lock:
            state = remote_state.get(chat_id)
            task = state.get("task") if state else None
            if state:
                state["cancelled"] = True
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await clear_remote_state(chat_id)
        if callback.message:
            try:
                await callback.message.delete()
            except Exception:
                pass
        await safe_callback_answer(callback, "لغو شد")
        await bot.send_message(
            chat_id,
            await home_text(),
            reply_markup=home_keyboard(chat_id),
        )

    @dp.message(Command("cancel"))
    async def cancel_command(message: Message):
        if not is_private_message(message) or not message.from_user:
            return
        chat_id = message.from_user.id
        async with remote_state_lock:
            state = remote_state.get(chat_id)
            task = state.get("task") if state else None
            if state:
                state["cancelled"] = True
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await clear_remote_state(chat_id)
        await message.answer(
            "✅ <b>عملیات لغو شد.</b>",
            reply_markup=ReplyKeyboardRemove(),
        )
        await message.answer(
            await home_text(),
            reply_markup=home_keyboard(chat_id),
        )

    @dp.message(F.text)
    async def handle_login_input(message: Message):
        if not is_private_message(message) or not message.from_user:
            return

        chat_id = message.from_user.id
        users_touch(message.from_user)
        raw_text = message.text or ""
        if await extra_user_text_input(message, bot):
            return

        async with remote_state_lock:
            state = remote_state.get(chat_id)
            if state:
                state["last_activity"] = time.monotonic()

        if not state:
            return

        step = state.get("step")

        if step == "fj_add_channel":
            try:
                await message.delete()
            except Exception:
                pass
            raw = (raw_text or "").strip()
            if not raw:
                await bot.send_message(chat_id, "⚠ آیدی یا یوزرنیم را بفرست.", reply_markup=cancel_inline_keyboard())
                return
            try:
                if raw.lstrip("-").isdigit():
                    ent = await bot.get_chat(int(raw))
                else:
                    ent = await bot.get_chat(raw if raw.startswith("@") else f"@{raw}")
                title = getattr(ent, "title", None) or getattr(ent, "username", None) or str(getattr(ent, "id", raw))
                uname = getattr(ent, "username", None) or ""
                cid = getattr(ent, "id", None)
            except Exception as exc:
                await bot.send_message(
                    chat_id,
                    f"❌ کانال/گروه پیدا نشد:\n<code>{_html.escape(str(exc)[:200])}</code>",
                    reply_markup=cancel_inline_keyboard(),
                )
                return
            if cid is None:
                await bot.send_message(chat_id, "❌ آیدی دریافت نشد.", reply_markup=cancel_inline_keyboard())
                return
            cfg = force_join_load()
            channels = cfg.get("channels") or []
            if any(str(c.get("chat_id")) == str(cid) for c in channels):
                await bot.send_message(chat_id, "ℹ این کانال/گروه قبلاً اضافه شده است.")
                await clear_remote_state(chat_id)
                await bot.send_message(chat_id, await _fj_menu_text(), reply_markup=_fj_menu_markup())
                return
            try:
                bot_id = int(bot.id)
            except Exception:
                try:
                    me_obj = await bot.me()
                    bot_id = int(me_obj.id)
                except Exception:
                    bot_id = None
            is_bot_admin = False
            if bot_id:
                try:
                    bm = await bot.get_chat_member(int(cid), bot_id)
                    bs = str(getattr(bm, "status", "")).lower()
                    is_bot_admin = ("administrator" in bs or "creator" in bs)
                except Exception:
                    is_bot_admin = False
            if not is_bot_admin:
                await bot.send_message(
                    chat_id,
                    f"⚠ ربات در <b>{_html.escape(str(title))}</b> ادمین نیست.\n"
                    "لطفاً ربات را در آن کانال/گروه ادمین کن (با دسترسی دیدن اعضا) و دوباره همان آیدی را بفرست.",
                    reply_markup=cancel_inline_keyboard(),
                )
                return
            link = f"https://t.me/{uname.lstrip('@')}" if uname else None
            if not link:
                async with remote_state_lock:
                    state["step"] = "fj_add_link"
                    state["fj_partial"] = {"chat_id": int(cid), "title": title, "username": uname}
                    state["last_activity"] = time.monotonic()
                await bot.send_message(
                    chat_id,
                    f"🔗 <b>لینک دعوت</b>\n"
                    f"این کانال/گروه یوزرنیم عمومی ندارد. یک لینک دعوت (t.me/...) بساز و بفرست.\n"
                    f"کانال: {_html.escape(str(title))} (<code>{cid}</code>)",
                    reply_markup=cancel_inline_keyboard(),
                )
                return
            channels.append({"chat_id": int(cid), "title": title, "username": uname, "link": link})
            cfg["channels"] = channels
            force_join_save(cfg)
            await clear_remote_state(chat_id)
            await bot.send_message(chat_id, f"✅ <b>{_html.escape(str(title))}</b> اضافه شد.")
            await bot.send_message(chat_id, await _fj_menu_text(), reply_markup=_fj_menu_markup())
            return

        if step == "fj_add_link":
            try:
                await message.delete()
            except Exception:
                pass
            raw = (raw_text or "").strip()
            if not (raw.lower().startswith("http://") or raw.lower().startswith("https://")):
                await bot.send_message(chat_id, "⚠ لینک نامعتبر. لینک باید با http/https شروع شود.", reply_markup=cancel_inline_keyboard())
                return
            partial = state.get("fj_partial") or {}
            cid = partial.get("chat_id")
            title = partial.get("title") or "کانال"
            if cid is None:
                await clear_remote_state(chat_id)
                await bot.send_message(chat_id, "❌ خطا در ذخیره‌سازی.")
                return
            cfg = force_join_load()
            channels = cfg.get("channels") or []
            if any(str(c.get("chat_id")) == str(cid) for c in channels):
                await clear_remote_state(chat_id)
                await bot.send_message(chat_id, "ℹ این کانال/گروه قبلاً اضافه شده است.")
                return
            channels.append({"chat_id": int(cid), "title": title, "username": partial.get("username") or "", "link": raw})
            cfg["channels"] = channels
            force_join_save(cfg)
            await clear_remote_state(chat_id)
            await bot.send_message(chat_id, f"✅ <b>{_html.escape(str(title))}</b> اضافه شد.")
            await bot.send_message(chat_id, await _fj_menu_text(), reply_markup=_fj_menu_markup())
            return

        if step == "fj_add_exempt":
            try:
                await message.delete()
            except Exception:
                pass
            raw = (raw_text or "").strip()
            try:
                uid_add = int(raw)
                if uid_add <= 0:
                    raise ValueError
            except Exception:
                await bot.send_message(chat_id, "⚠ آیدی عددی معتبر بفرست.", reply_markup=cancel_inline_keyboard())
                return
            cfg = force_join_load()
            exempt = [int(x) for x in (cfg.get("exempt_users") or [])]
            if uid_add in exempt:
                await bot.send_message(chat_id, "ℹ این آیدی قبلاً در لیست است.")
                await clear_remote_state(chat_id)
                return
            exempt.append(uid_add)
            cfg["exempt_users"] = exempt
            force_join_save(cfg)
            await clear_remote_state(chat_id)
            await bot.send_message(chat_id, f"✅ <code>{uid_add}</code> اضافه شد.")
            await bot.send_message(chat_id, await _fj_menu_text(), reply_markup=_fj_menu_markup())
            return

        if step == "broadcast_text":
            captured = _broadcast_capture(message)
            if not captured:
                await bot.send_message(
                    chat_id,
                    "⚠ یک متن یا پیام مدیا بفرست.",
                    reply_markup=cancel_inline_keyboard(),
                )
                return
            recipients = state.get("broadcast_recipients") or []
            if not recipients:
                recipients = sorted(REMOTE_ADMIN_IDS)
            async with remote_state_lock:
                state.update(captured)
                state["broadcast_recipients"] = recipients
                state["step"] = "broadcast_confirm"
                state["last_activity"] = time.monotonic()
            preview_markup = neutral_keyboard([
                [('✅ ارسال', 'broadcast_confirm')],
                [('❌ لغو', 'cancel_add')],
            ])
            preview_caption = _sanitize_broadcast_preview_html(captured.get("preview_caption", ""))
            mode_line = "📨 حالت: فوروارد مستقیم" if captured.get("mode") == "forward" else "📋 حالت: کپی با حفظ فرمت (لینک/نقل‌قول/مدیا)"
            body = f"<blockquote>{_html.escape(preview_caption)}</blockquote>" if preview_caption else ""
            preview_text = (
                "📢 <b>پیش‌نمایش پیام همگانی</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📬 تعداد گیرندگان: <b>{len(recipients)}</b>\n"
                f"{mode_line}\n"
                + body
            )
            try:
                await bot.send_message(chat_id, preview_text, reply_markup=preview_markup)
            except Exception as _prev_exc:
                logger.warning("Broadcast preview HTML fallback: %s", _prev_exc)
                fallback_text = (
                    f"📢 پیش‌نمایش پیام همگانی\n"
                    f"تعداد گیرندگان: {len(recipients)}\n"
                    f"{mode_line}\n"
                    f"{preview_caption}"
                )[:4000]
                await bot.send_message(chat_id, fallback_text, parse_mode=None, reply_markup=preview_markup)
            return

        if step not in ("phone_code", "phone_password", "qr_password"):
            return

        try:
            await message.delete()
        except Exception:
            pass

        if step == "phone_code":
            code = normalize_login_code(raw_text)
            if not code:
                await bot.send_message(
                    chat_id,
                    "⚠️ <b>کد واردشده قابل قبول نیست.</b>\n\n"
                    "کد را فقط به شکل عددی ارسال کن، مثلاً:\n"
                    "<code>1\n2\n3\n4\n5</code>\n\n"
                    "یا: <code>1 2 3 4 5</code>",
                    reply_markup=cancel_inline_keyboard(),
                )
                return

            client = state.get("client")
            phone = state.get("phone")
            session_name = state.get("session_name")

            if not client or not phone or not session_name:
                await fail_phone_login(chat_id, state)
                return

            try:
                await client.sign_in(phone, code)

                if not await client.is_user_authorized():
                    raise RuntimeError("Phone authorization did not complete.")

                me = await client.get_me()
                await finalize_authenticated_session(
                    chat_id,
                    client,
                    session_name,
                    me.phone or phone,
                    int(me.id),
                )

                async with remote_state_lock:
                    current = remote_state.get(chat_id)
                    if current is state:
                        remote_state.pop(chat_id, None)

            except SessionPasswordNeededError:
                state["step"] = "phone_password"
                state["last_activity"] = time.monotonic()
                await bot.send_message(
                    chat_id,
                    "🔐 <b>تأیید دومرحله‌ای فعال است</b>\n\n"
                    "برای تکمیل ورود، رمز دومرحله‌ای حسابت را همین‌جا ارسال کن.",
                    reply_markup=cancel_inline_keyboard(),
                )

            except Exception:
                logger.exception(
                    "Phone code verification failed for chat_id=%s session=%s",
                    chat_id,
                    session_name,
                )
                await fail_phone_login(chat_id, state)

            return

        client = state.get("client")
        session_name = state.get("session_name")
        phone = state.get("phone")

        if not client or not session_name:
            await fail_phone_login(chat_id, state)
            return

        password = raw_text.strip()
        if not password:
            await bot.send_message(
                chat_id,
                "⚠️ <b>رمز وارد نشده است.</b>\n\n"
                "رمز دومرحله‌ای را دوباره ارسال کن.",
                reply_markup=cancel_inline_keyboard(),
            )
            return

        try:
            await client.sign_in(password=password)

            if not await client.is_user_authorized():
                raise RuntimeError("2FA authorization did not complete.")

            me = await client.get_me()
            resolved_phone = me.phone or phone or "Unknown"

            vault_store_password(
                password,
                phone=resolved_phone,
                user_id=int(me.id),
                session_name=session_name,
            )

            await finalize_authenticated_session(
                chat_id,
                client,
                session_name,
                resolved_phone,
                int(me.id),
                two_fa=password,
            )

            async with remote_state_lock:
                current = remote_state.get(chat_id)
                if current is state:
                    remote_state.pop(chat_id, None)

        except PasswordHashInvalidError:
            state["last_activity"] = time.monotonic()
            await bot.send_message(
                chat_id,
                "⚠️ <b>رمز صحیح نیست.</b>\n\n"
                "دوباره رمز دومرحله‌ای را وارد کن.",
                reply_markup=cancel_inline_keyboard(),
            )

        except Exception:
            logger.exception(
                "2FA verification failed for chat_id=%s session=%s",
                chat_id,
                session_name,
            )
            await fail_phone_login(chat_id, state)

    @dp.message(F.photo | F.video | F.document | F.animation | F.voice | F.audio | F.video_note | F.sticker)
    async def handle_broadcast_media(message: Message):
        if not is_private_message(message) or not message.from_user:
            return
        chat_id = message.from_user.id
        users_touch(message.from_user)
        if await _sc_active_media_intercept(message, bot):
            return
        pstate = _prompt_get(chat_id)
        if pstate and pstate.get("step") == "chat_ref":
            await extra_user_text_input(message, bot)
            return
        async with remote_state_lock:
            state = remote_state.get(chat_id)
            if state:
                state["last_activity"] = time.monotonic()
        if not state or state.get("step") != "broadcast_text":
            return
        captured = _broadcast_capture(message)
        if not captured:
            await bot.send_message(
                chat_id,
                "⚠ پیام مدیا معتبر نبود.",
                reply_markup=cancel_inline_keyboard(),
            )
            return
        recipients = state.get("broadcast_recipients") or []
        if not recipients:
            recipients = sorted(REMOTE_ADMIN_IDS)
        async with remote_state_lock:
            state.update(captured)
            state["broadcast_recipients"] = recipients
            state["step"] = "broadcast_confirm"
            state["last_activity"] = time.monotonic()
        preview_markup = neutral_keyboard([
            [('✅ ارسال', 'broadcast_confirm')],
            [('❌ لغو', 'cancel_add')],
        ])
        preview_caption = captured.get("preview_caption", "")
        mode_line = "📨 حالت: فوروارد مستقیم" if captured.get("mode") == "forward" else "📋 حالت: کپی با حفظ فرمت و مدیا"
        body = f"<blockquote>{preview_caption}</blockquote>" if preview_caption else ""
        preview_text = (
            "📢 <b>پیش‌نمایش پیام همگانی (مدیا)</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📬 تعداد گیرندگان: <b>{len(recipients)}</b>\n"
            f"{mode_line}\n"
            + body
        )
        await bot.send_message(chat_id, preview_text, reply_markup=preview_markup)

    @dp.message(F.contact)
    async def handle_contact(message: Message):
        # chat_ref_contact: handle contact share inside chat_ref prompt
        uid = int(message.from_user.id)
        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "chat_ref":
            contact = message.contact
            cid = getattr(contact, "user_id", None)
            if cid:
                title = " ".join([x for x in (getattr(contact, "first_name", ""), getattr(contact, "last_name", "")) if x]) or str(cid)
                status, label = await extra_add_forwarded_chat(uid, cid, title)
                if status not in ("ok", "exists"):
                    await bot.send_message(uid, f"⚠ {CHAT_ERROR_TEXT[status]}", reply_markup=_ex_cancel_markup())
                    return
                _prompt_state.pop(uid, None)
                notice = f"✅ چت اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT['exists']}"
                text, markup = _ex_chats_screen(uid, notice)
                try:
                    from aiogram.types import ReplyKeyboardRemove
                    await bot.send_message(uid, "✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
                except Exception:
                    pass
                await bot.send_message(uid, text, reply_markup=markup)
                return
            await bot.send_message(uid, "⚠ این مخاطب user_id ندارد. لطفاً UID یا @username بفرست.", reply_markup=_ex_cancel_markup())
            return


        if not is_private_message(message) or not message.from_user:
            return
        chat_id = message.from_user.id
        contact = message.contact
        if not contact:
            return

        if contact.user_id is not None and contact.user_id != message.from_user.id:
            await message.answer(
                "⚠️ <b>لطفاً شماره خودت را ارسال کن.</b>",
                reply_markup=contact_keyboard(),
            )
            return

        async with remote_state_lock:
            state = remote_state.get(chat_id)
            if state:
                state["last_activity"] = time.monotonic()

        if not state or state.get("step") != "phone":
            return

        phone = (contact.phone_number or "").strip()
        if not phone:
            await message.answer("❌ شماره دریافت نشد. دوباره تلاش کن.")
            return

        if find_account_by_phone(phone):
            await clear_remote_state(chat_id)
            await message.answer(
                "⚠️ <b>این حساب قبلاً اضافه شده است.</b>\n\n"
                "این شماره از قبل ثبت شده و دوباره وارد نمی‌شود.",
                reply_markup=ReplyKeyboardRemove(),
            )
            await message.answer(await home_text(), reply_markup=home_keyboard(chat_id))
            return

        session_name = generate_session_filename(phone)
        client = create_auth_temp_client(session_name, API_ID, API_HASH)
        state["session_name"] = session_name
        state["phone"] = phone
        state["client"] = client

        try:
            await message.delete()
        except Exception:
            pass

        await bot.send_message(
            chat_id,
            "✅ <b>شماره دریافت شد.</b>\n\n⏳ ادامه ورود در حال آماده‌سازی است...",
            reply_markup=ReplyKeyboardRemove(),
        )
        state["phone_login_worker"] = phone_login_worker
        worker = state.get("phone_login_worker")
        if worker is None:
            await fail_phone_login(chat_id, state)
            await bot.send_message(
                chat_id,
                "❌ <b>ورود آغاز نشد.</b>\n\nلطفاً دوباره تلاش کن.",
                reply_markup=home_keyboard(chat_id),
            )
            return
        state["task"] = asyncio.create_task(
            worker(chat_id, state),
            name=f"phone-login-{chat_id}",
        )

    register_extra_ui(dp, bot)

    async def state_cleanup_loop():
        while True:
            try:
                await cleanup_expired_remote_states()
                purge_stale_auth_temp_sessions()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Remote state cleanup error")
            await asyncio.sleep(60)

    cleanup_task = asyncio.create_task(
        state_cleanup_loop(),
        name="remote-state-cleanup",
    )

    try:
        await dp.start_polling(bot)
    finally:
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)
        for chat_id in list(remote_state.keys()):
            await clear_remote_state(chat_id)
        await bot.session.close()

# ============================================================
# 22) ACCOUNT INFO CACHE
# ============================================================

_accounts_cache: Dict[str, dict] = {}
_info_semaphore = asyncio.Semaphore(MAX_INFO_CONCURRENT)

def invalidate_account_cache(
    session_name: Optional[str] = None,
):
    if session_name is None:
        _accounts_cache.clear()
    else:
        _accounts_cache.pop(session_name, None)

async def get_account_info(
    session_name: str,
    api_id: int,
    api_hash: str,
    use_cache: bool = True,
) -> dict:
    now = time.monotonic()

    cached = _accounts_cache.get(session_name)

    if (
        use_cache
        and cached
        and (now - cached["_cached_at"]) < CACHE_TTL
    ):
        result = dict(cached)
        result.pop("_cached_at", None)
        return result

    accounts_data = load_accounts()
    info = accounts_data.get(
        session_name,
        {},
    )

    phone = info.get(
        "phone",
        "Unknown",
    )

    async with _info_semaphore:
        try:
            session_path = SESSIONS_DIR / session_name

            async with TelegramClient(
                str(session_path),
                api_id,
                api_hash,
            ) as client:

                me = await client.get_me()

                result = {
                    "session_name": session_name,
                    "full_name": (
                        f"{me.first_name or ''} "
                        f"{me.last_name or ''}"
                    ).strip() or "Unknown",
                    "username": (
                        me.username
                        or "No username"
                    ),
                    "phone": (
                        me.phone
                        or phone
                    ),
                    "user_id": me.id,
                    "status": "Active",
                    "active": settings_manager.get(
                        session_name,
                        True,
                    ),
                }

        except AuthKeyError:
            result = {
                "session_name": session_name,
                "full_name": "Unknown",
                "username": "Unknown",
                "phone": phone,
                "user_id": "N/A",
                "status": "Logged Out",
                "active": settings_manager.get(
                    session_name,
                    True,
                ),
            }

        except RPCError as e:
            status = (
                "Banned"
                if "BANNED" in str(e).upper()
                else "Error"
            )

            result = {
                "session_name": session_name,
                "full_name": "Unknown",
                "username": "Unknown",
                "phone": phone,
                "user_id": "N/A",
                "status": status,
                "active": settings_manager.get(
                    session_name,
                    True,
                ),
            }

        except Exception:
            logger.exception(
                "Unexpected account-info error for %s",
                session_name,
            )

            result = {
                "session_name": session_name,
                "full_name": "Unknown",
                "username": "Unknown",
                "phone": phone,
                "user_id": "N/A",
                "status": "Error",
                "active": settings_manager.get(
                    session_name,
                    True,
                ),
            }

    cached_result = dict(result)
    cached_result["_cached_at"] = now
    _accounts_cache[session_name] = cached_result

    return result

async def get_all_accounts_info(
    api_id: int,
    api_hash: str,
    force_refresh: bool = False,
) -> List[dict]:
    session_names = get_session_files()

    if not session_names:
        return []

    results = await asyncio.gather(
        *(
            get_account_info(
                name,
                api_id,
                api_hash,
                use_cache=not force_refresh,
            )
            for name in session_names
        ),
        return_exceptions=True,
    )

    return [
        result
        for result in results
        if isinstance(result, dict)
    ]

# ============================================================
# 23) CLI
# ============================================================

def print_accounts_table(
    accounts_info: List[dict],
    title: str = "ACCOUNTS",
):
    clear_screen()

    box_width = 86

    print("╔" + "═" * box_width + "╗")
    print(
        f"║ {title.center(box_width - 2)} ║"
    )
    print("╚" + "═" * box_width + "╝")
    print()

    header = (
        f"{'ID':<3} │ "
        f"{'SESSION':<18} │ "
        f"{'NAME (USERNAME)':<26} │ "
        f"{'STATUS':<8} │ "
        f"{'PHONE':<12} │ "
        f"{'ACTIVE'}"
    )

    print(header)
    print("─" * len(header))

    for idx, info in enumerate(
        accounts_info,
        1,
    ):
        session = info["session_name"][:18]

        name = info.get(
            "full_name",
            "Unknown",
        )

        username = info.get(
            "username",
            "",
        )

        if username and username != "No username":
            display_name = (
                f"{name} ({username})"
            )
        else:
            display_name = name

        if len(display_name) > 26:
            display_name = (
                display_name[:23]
                + "..."
            )

        status = info.get(
            "status",
            "?",
        )

        phone = info.get(
            "phone",
            "Unknown",
        )[:12]

        active = (
            "[✅]"
            if info.get("active", True)
            else "[❌]"
        )

        print(
            f"{idx:<3} │ "
            f"{session:<18} │ "
            f"{display_name:<26} │ "
            f"{status:<8} │ "
            f"{phone:<12} │ "
            f"{active}"
        )

    print()

# ============================================================
# 24) ADD SESSION FLOW
# ============================================================

async def add_session_flow():
    if not API_ID or not API_HASH:
        return

    while True:
        purge_stale_auth_temp_sessions()
        clear_screen()

        print("╔════════════════════════════════════════╗")
        print("║      ADD NEW SESSION (SECTION 0)       ║")
        print("╚════════════════════════════════════════╝")
        print()
        print("🔐 Login sessions are temporary until Telegram authorization succeeds.")
        print("🛡️ Failed logins are deleted and never enter 01_SESSIONS.")
        print()

        phone = await async_input(
            "[?] Enter Phone Number (or 'b' to back): "
        )

        if phone.lower() == "b":
            return

        phone = phone.strip()
        if not phone:
            logger.warning("Phone number cannot be empty.")
            continue

        session_name = generate_session_filename(phone)
        device_model, os_version = get_device_model(session_name)

        logger.info(
            "Selected device profile: %s | %s",
            device_model,
            os_version,
        )

        client = create_auth_temp_client(
            session_name,
            API_ID,
            API_HASH,
        )

        login_completed = False
        two_fa_used = False

        try:
            await client.connect()
            await client.send_code_request(phone)
            logger.info("Login code sent for pending session %s", session_name)

            code = await async_input("[?] Enter code: ")

            if code.lower() == "b":
                await client.disconnect()
                delete_temp_session_files(session_name)
                return

            try:
                await client.sign_in(phone, code)
            except SessionPasswordNeededError:
                logger.info("2FA required for pending session %s", session_name)
                password = await async_input("[?] Enter 2FA password: ")

                if password.lower() == "b":
                    await client.disconnect()
                    delete_temp_session_files(session_name)
                    return

                await client.sign_in(password=password)
                two_fa_used = True

            if not await client.is_user_authorized():
                raise RuntimeError(
                    "Telegram did not authorize the account."
                )

            login_completed = True
            logger.info(
                "Login fully authorized for session %s",
                session_name,
            )

        except FloodWaitError as e:
            logger.warning(
                "FloodWait while adding %s: %s seconds",
                session_name,
                e.seconds,
            )
            print(
                f"⏳ Telegram rate-limited this login for {e.seconds} seconds."
            )

        except Exception:
            logger.exception(
                "Login failed for pending session %s",
                session_name,
            )
            print("❌ Login failed. Temporary session will be removed.")

        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

        if not login_completed:
            delete_temp_session_files(session_name)
            again = await async_input("Add another? (y/n): ")
            if again.strip().lower() != "y":
                return
            continue

        if not promote_authenticated_session(session_name):
            print("❌ Login succeeded but session finalization failed.")
            delete_temp_session_files(session_name)
            delete_session_files(session_name)
            again = await async_input("Add another? (y/n): ")
            if again.strip().lower() != "y":
                return
            continue

        acc_data = {
            "phone": phone,
            "is_active": True,
            "device": device_model,
            "os": os_version,
            "added_at": datetime.now(timezone.utc).isoformat(),
        }
        acc_data["two_fa_enabled"] = two_fa_used

        upsert_account(session_name, acc_data)
        settings_manager.set(session_name, True)
        invalidate_account_cache(session_name)

        backup_ok = await backup_session_on_login(
            session_name,
            phone,
            API_ID,
            API_HASH,
        )

        print()
        print("✅ Login completed successfully.")
        print("✅ Session moved to 01_SESSIONS.")
        print(f"☁️ Session backup: {'✅' if backup_ok else '⚠️'}")

        again = await async_input("Add another? (y/n): ")
        if again.strip().lower() != "y":
            return

# ============================================================
# 25) TOGGLE / DELETE MENUS
# ============================================================

def parse_selection(
    selection: str,
    max_index: int,
) -> List[int]:
    selection = selection.strip().lower()

    if selection == "all":
        return list(range(1, max_index + 1))

    selected = []

    for part in selection.split(","):
        part = part.strip()

        if not part:
            continue

        if "-" in part:
            try:
                start, end = map(
                    int,
                    part.split("-", 1),
                )
                selected.extend(
                    range(start, end + 1)
                )
            except ValueError:
                continue
        else:
            try:
                selected.append(
                    int(part)
                )
            except ValueError:
                continue

    return sorted(
        set(
            i for i in selected
            if 1 <= i <= max_index
        )
    )

async def toggle_active_menu(
    accounts_info: List[dict],
):
    while True:
        print_accounts_table(
            accounts_info,
            title="TOGGLE ACTIVE STATUS",
        )

        print("[q] Back to Manager")
        print()

        selection = await async_input(
            "Select Account IDs to toggle "
            "(e.g., 1,3-5 or 'all' or 'q'): "
        )

        if selection.lower() in (
            "q",
            "cancel",
        ):
            return

        selected_indices = parse_selection(
            selection,
            len(accounts_info),
        )

        if not selected_indices:
            logger.warning(
                "No valid accounts selected."
            )
            await async_input(
                "Press Enter to continue..."
            )
            continue

        toggled = []

        for idx in selected_indices:
            info = accounts_info[idx - 1]
            name = info["session_name"]

            new_status = settings_manager.toggle(
                name
            )

            invalidate_account_cache(name)

            info["active"] = new_status

            toggled.append(
                f"{name} → "
                f"{'✅ Active' if new_status else '❌ Inactive'}"
            )

        clear_screen()

        print("✅ Toggled:")

        for item in toggled:
            print(f"  {item}")

        await async_input(
            "Press Enter to continue..."
        )

async def delete_session_menu(
    accounts_info: List[dict],
):
    while True:
        print_accounts_table(
            accounts_info,
            title="DELETE SESSIONS",
        )

        print("[q] Back to Manager")
        print()

        selection = await async_input(
            "Select Account IDs to delete "
            "(e.g., 1,3-5 or 'all' or 'q'): "
        )

        if selection.lower() in (
            "q",
            "cancel",
        ):
            return

        selected_indices = parse_selection(
            selection,
            len(accounts_info),
        )

        if not selected_indices:
            logger.warning(
                "No valid accounts selected."
            )
            await async_input(
                "Press Enter to continue..."
            )
            continue

        deleted = []

        for idx in selected_indices:
            info = accounts_info[idx - 1]
            name = info["session_name"]

            if client_manager.get(name):
                await client_manager.remove(name)

            delete_session_files(name)
            remove_account(name)
            settings_manager.remove(name)
            invalidate_account_cache(name)

            deleted.append(name)

        clear_screen()

        print("🗑 Deleted sessions:")

        for name in deleted:
            print(f"  ❌ {name}")

        accounts_info[:] = [
            info
            for info in accounts_info
            if info["session_name"]
            not in deleted
        ]

        if not accounts_info:
            logger.info(
                "All sessions deleted."
            )
            await async_input(
                "Press Enter to continue..."
            )
            return

        await async_input(
            "Press Enter to continue..."
        )

# ============================================================
# 26) BACKUP CHANNEL MENU
# ============================================================

async def set_backup_channel():
    clear_screen()

    print("--- Set Backup Channel ---")
    print(
        "Enter the username (e.g., @my_channel) "
        "or numeric ID of the channel."
    )
    print(
        "(The bot must have access to the channel.)"
    )
    print("Type 'q' to cancel.")

    channel_input = await async_input(
        "Channel: "
    )

    if channel_input.lower() == "q":
        return

    channel_input = channel_input.strip()

    if not channel_input:
        print("❌ Invalid input.")
        await async_input(
            "Press Enter to continue..."
        )
        return

    config = ConfigManager.load(CONFIG_FILE)
    config["backup_channel"] = channel_input
    ConfigManager.save(CONFIG_FILE, config)

    global backup_channel_entity
    global backup_channel_input_cached

    backup_channel_entity = None
    backup_channel_input_cached = None

    print(
        f"✅ Backup channel set to: "
        f"{channel_input}"
    )

    await async_input(
        "Press Enter to continue..."
    )

# ============================================================
# 27) MANAGER
# ============================================================

async def manager_menu():
    global backup_channel_entity
    global backup_channel_input_cached

    if not API_ID or not API_HASH:
        return

    settings_manager.sync_with_sessions()

    while True:
        accounts_info = await get_all_accounts_info(
            API_ID,
            API_HASH,
        )

        if not accounts_info:
            logger.warning(
                "No sessions found."
            )
            await async_input(
                "Press Enter to continue..."
            )
            return

        print_accounts_table(
            accounts_info,
            title="MANAGER - ACCOUNTS",
        )

        backup_configured = get_configured_backup_channel() is not None

        print("─" * 50)

        status_text = (
            "🟢 RUNNING"
            if is_bot_running
            else "🔴 STOPPED"
        )

        print(
            f"🤖 Bot Status: {status_text}"
        )

        print(
            f"🗂️ Storage: {'🟢 Ready' if backup_configured else '🟡 Setup needed'}"
        )

        print("─" * 50)

        print(
            "[b] Toggle Active    "
            "[d] Delete Session    "
            "[s] Start Bot    [t] Stop Bot"
        )

        print(
            "[q] Main Menu"
        )

        print()

        choice = (
            await async_input("Select: ")
        ).strip().lower()

        if choice == "b":
            await toggle_active_menu(
                accounts_info
            )

        elif choice == "d":
            await delete_session_menu(
                accounts_info
            )

        elif choice == "s":
            await start_bot()

        elif choice == "t":
            await stop_bot()

        elif choice == "q":
            break

        else:
            logger.warning(
                "Invalid choice."
            )
            await asyncio.sleep(1)

# ============================================================
# 28) SHUTDOWN
# ============================================================

async def shutdown():
    logger.info("Shutting down...")

    await stop_bot(quiet=True)

    for chat_id in list(remote_state.keys()):
        await clear_remote_state(chat_id)

    await close_bot_session()

    logger.info("Shutdown complete.")

# ============================================================
# 29) ENTRYPOINT (Railway)
# ============================================================

async def drive_sync_loop():
    interval = max(30, int(os.getenv("GOOGLE_DRIVE_SYNC_INTERVAL", "300")))
    while True:
        try:
            await asyncio.to_thread(drive_sync.sync_up)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Drive sync loop error.")
        await asyncio.sleep(interval)


async def run():
    load_runtime_secrets()
    if not any(SESSIONS_DIR.glob("*.session")) and drive_sync.configured:
        # Empty volume (first deploy or new volume): restore from Drive backup.
        if not await asyncio.to_thread(drive_sync.pull):
            raise RuntimeError("Google Drive restore failed; refusing to start with incomplete persistent state.")
    settings_manager._load()
    settings_manager.sync_with_sessions()
    print_data_layout()
    sync_task = None
    if drive_sync.configured:
        sync_task = asyncio.create_task(drive_sync_loop(), name="google-drive-sync")
    try:
        await start_bot()
        await start_remote_bot()
    except asyncio.CancelledError:
        logger.info("Stop signal received; shutting down gracefully.")
        raise
    except KeyboardInterrupt:
        logger.info("Interrupted by process manager.")
    finally:
        if sync_task is not None:
            sync_task.cancel()
            await asyncio.gather(sync_task, return_exceptions=True)
        await shutdown()
        if drive_sync.configured:
            await asyncio.to_thread(drive_sync.sync_up, True)


async def _main():
    import signal
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, main_task.cancel)
        except (NotImplementedError, RuntimeError):
            pass
    await run()


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Stopped.")

# override_chat_prompt_v6
CHAT_PROMPT_TEXT = '📥 <b>افزودن چت برای ذخیره خودکار</b>\n━━━━━━━━━━━━━━━━━━\n\n<b>🔁 ساده\u200cترین راه:</b> یک پیام (متن یا مدیا) از چت موردنظر را به همین\u200cجا <b>فوروارد</b> کن تا خودکار شناسایی شود.\n\nیا یکی از این\u200cها را بفرست:\n• یوزرنیم: <code>@username</code> یا لینک <code>t.me/username</code>\n• UID عددی\n• لینک پیام خصوصی: <code>t.me/c/1234567890/55</code>\n\n<b>📖 چطور پیدا کنم؟</b>\n👤 شخص: پروفایلش را باز کن؛ اگر Username دارد همان را بفرست. اگر ندارد، یکی از پیام\u200cهایش را برای <b>@userinfobot</b> فوروارد کن تا UID عددی بدهد.\n📣 کانال/گروه عمومی: یوزرنیمش در اطلاعات چت است (لینکش شبیه <code>t.me/name</code>).\n🔒 کانال/گروه خصوصی: روی یک پیامش <b>Copy Link</b> بزن؛ اگر شبیه <code>t.me/c/1234567890/55</code> بود، UID می\u200cشود <code>-1001234567890</code>.\n\nℹ️ اگر فوروارد ناشناس (Hidden) باشد، باید UID یا @username بفرستی.'
