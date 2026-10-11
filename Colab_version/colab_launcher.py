# -*- coding: utf-8 -*-
# TELEGRAM_MASTER_LAUNCHER
"""
Colab launcher for Telegram Master.

Lives on Google Drive next to the bot code and is started from a notebook with ONE line:

    from google.colab import drive; drive.mount('/content/drive'); exec(open('/content/drive/MyDrive/TelegramMaster/99_CODE/colab_launcher.py', encoding='utf-8').read())

What it does (in this order):
  1. checks that Drive is mounted and the bot code exists
  2. installs missing libraries (only if something is missing)
  3. reads the secrets from Colab "Secrets" (🔑) and hands them to the bot process only
  4. runs the bot as a separate process and streams its output here
  5. on Stop: asks the bot to shut down gracefully so it saves everything to Drive
"""

import os
import sys
import signal
import subprocess
import importlib.util

DRIVE_ROOT = os.environ.get("TM_DRIVE_ROOT", "/content/drive/MyDrive/TelegramMaster")
CODE_FILE = os.path.join(DRIVE_ROOT, "99_CODE", "Telegram_Master_V2_1_colab.py")
LOCAL_DATA_DIR = "/content/TelegramMaster"

REQUIRED_SECRETS = [
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_REMOTE_BOT_TOKEN",
    "TELEGRAM_REMOTE_ADMIN_IDS",
]
OPTIONAL_SECRETS = [
    "TELEGRAM_BACKUP_CHANNEL",
    "TELEGRAM_2FA_VAULT_KEY",
    "TELEGRAM_DEVICE_MODEL",
    "TELEGRAM_SYSTEM_VERSION",
]
PACKAGES = {  # import name -> pip requirement
    "telethon": "telethon",
    "aiogram": "aiogram>=3.25,<4",
    "qrcode": "qrcode[pil]",
    "cryptography": "cryptography",
    "aiohttp": "aiohttp",
}


def _step(msg):
    print(f"▶ {msg}", flush=True)


# 1) Drive + code ----------------------------------------------------------------
_step("بررسی گوگل‌درایو و فایل کد ...")
if not os.path.isdir("/content/drive/MyDrive"):
    raise RuntimeError(
        "گوگل‌درایو مانت نیست. خط اجرا باید با drive.mount('/content/drive') شروع شود "
        "و اجازه‌ی دسترسی را تأیید کنید."
    )
if not os.path.isfile(CODE_FILE):
    raise FileNotFoundError(f"فایل کد پیدا نشد: {CODE_FILE}")

# 2) libraries --------------------------------------------------------------------
missing = [req for mod, req in PACKAGES.items() if importlib.util.find_spec(mod) is None]
if missing:
    _step("نصب کتابخانه‌ها: " + ", ".join(missing))
    result = subprocess.run(
        [sys.executable, "-m", "pip", "-q", "install", *missing],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stdout[-3000:])
        print(result.stderr[-3000:])
        raise RuntimeError("نصب کتابخانه‌ها ناموفق بود.")

# 3) secrets ----------------------------------------------------------------------
_step("خواندن Secrets ...")
from google.colab import userdata  # noqa: E402


def _secret(name):
    try:
        value = userdata.get(name)
        return str(value).strip() if value is not None else ""
    except Exception:
        return ""


child_env = dict(os.environ)
missing_secrets = []
for _name in REQUIRED_SECRETS:
    _value = _secret(_name)
    if _value:
        child_env[_name] = _value
    else:
        missing_secrets.append(_name)
for _name in OPTIONAL_SECRETS:
    _value = _secret(_name)
    if _value:
        child_env[_name] = _value

if missing_secrets:
    raise RuntimeError(
        "این Secret ها تنظیم نشده‌اند یا «Notebook access» برای این نوت‌بوک روشن نیست: "
        + ", ".join(missing_secrets)
    )
print(
    "   کلید 2FA:", "تنظیم شده" if child_env.get("TELEGRAM_2FA_VAULT_KEY") else "تنظیم نشده (رمز 2FA ذخیره نمی‌شود)",
    "| کانال بکاپ:", "تنظیم شده" if child_env.get("TELEGRAM_BACKUP_CHANNEL") else "تنظیم نشده",
    flush=True,
)

child_env["TELEGRAM_DATA_DIR"] = LOCAL_DATA_DIR
child_env["TELEGRAM_DRIVE_MOUNT_DIR"] = DRIVE_ROOT
child_env.setdefault("GOOGLE_DRIVE_SYNC_INTERVAL", "60")
child_env["PYTHONUNBUFFERED"] = "1"

# 4) run --------------------------------------------------------------------------
_step("اجرای ربات (برای توقف دکمه‌ی Stop همین سلول را بزنید) ...")
_proc = subprocess.Popen(
    [sys.executable, "-u", CODE_FILE],
    env=child_env,
    stdin=subprocess.DEVNULL,       # the bot can never block on an input() prompt
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    bufsize=1,
    start_new_session=True,         # Colab's interrupt must not hit the bot directly
)


def _pump():
    for line in _proc.stdout:
        print(line, end="", flush=True)


try:
    _pump()
except KeyboardInterrupt:
    # 5) graceful stop: the bot's own shutdown code saves state to Drive
    print("\n⏹ در حال توقف و ذخیره‌ی اطلاعات روی درایو (تا یک دقیقه صبر کنید) ...", flush=True)
    _proc.send_signal(signal.SIGINT)
    try:
        _pump()
    except KeyboardInterrupt:
        print("\n⚠️ توقف اجباری.", flush=True)
        _proc.kill()

_rc = _proc.wait()
print(f"\n■ ربات متوقف شد (exit code {_rc}).", flush=True)
if _rc not in (0, -signal.SIGINT, 130):
    print("   اگر خطا دیدید، خطوط بالاتر همین خروجی را برای بررسی بفرستید.", flush=True)
