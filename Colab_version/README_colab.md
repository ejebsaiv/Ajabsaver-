# Telegram Master — Google Colab Edition

Run **Telegram Master** (Telethon user-account core + aiogram remote control panel) on Google Colab, with all state persisted to your Google Drive.

The bot's logic and behavior are unchanged from the original build. Only the runtime layer was adapted for Colab: storage, startup, and shutdown.

---

## Table of Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Files](#files)
- [Setup (one time)](#setup-one-time)
- [Run (every time)](#run-every-time)
- [Adding accounts](#adding-accounts)
- [2FA vault](#2fa-vault)
- [Stopping and updating](#stopping-and-updating)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [Security notes](#security-notes)

---

## How it works

```
 Colab VM (temporary)                      Google Drive (permanent)
 ┌──────────────────────────┐   pull on   ┌─────────────────────────────┐
 │ /content/TelegramMaster  │ ◄────────── │ MyDrive/TelegramMaster/     │
 │  sessions, config, logs, │   start     │  00_SYSTEM  config, vault   │
 │  history.db, media       │             │  01_SESSIONS                │
 │                          │ ──────────► │  02_MEDIA, 04_LOGS, ...     │
 └──────────────────────────┘  push every │  99_CODE   bot + launcher   │
                               60 s and   └─────────────────────────────┘
                               on exit
```

- The bot works on the **local Colab disk**, because SQLite files (`.session`, `history.db`) are unreliable directly on a mounted Drive.
- State is **restored from Drive at startup** and **saved back every 60 seconds and on shutdown**.
- SQLite files are copied with the SQLite backup API, so a file that is being written is never copied half-way.
- Temporary folders (`02_MEDIA/TEMP`, `05_RUNTIME/AUTH_TEMP`) are never synced.
- The bot runs as a **separate process**, because Colab notebooks already run an asyncio event loop.
- The process has **no stdin**, so it can never block on an interactive prompt.

## Requirements

- A Google account with Google Drive and access to [Google Colab](https://colab.research.google.com)
- Telegram API credentials (`api_id` and `api_hash`) from <https://my.telegram.org>
- Two bots created with [@BotFather](https://t.me/BotFather):
  - a **main bot** token (`TELEGRAM_BOT_TOKEN`)
  - a **remote control bot** token (`TELEGRAM_REMOTE_BOT_TOKEN`)
- Your numeric Telegram user ID (for example from [@userinfobot](https://t.me/userinfobot))

Python libraries are installed automatically by the launcher: `telethon`, `aiogram>=3.25,<4`, `qrcode[pil]`, `cryptography`, `aiohttp`.

## Files

| File | Purpose |
|---|---|
| `Telegram_Master_V2_1_colab.py` | The bot (Colab-adapted build) |
| `colab_launcher.py` | Starts everything from a single line: checks Drive, installs libraries, loads secrets, runs and stops the bot cleanly |

## Setup (one time)

### 1. Create the Colab Secrets

Open a new Colab notebook, click the **🔑 Secrets** icon in the left sidebar, and add the following. For **every** secret, turn on **Notebook access** (this is per notebook, so repeat it for any new notebook).

| Secret | Required | Description |
|---|:---:|---|
| `TELEGRAM_API_ID` | ✅ | API ID from my.telegram.org |
| `TELEGRAM_API_HASH` | ✅ | API hash from my.telegram.org |
| `TELEGRAM_BOT_TOKEN` | ✅ | Main bot token |
| `TELEGRAM_REMOTE_BOT_TOKEN` | ✅ | Remote control bot token |
| `TELEGRAM_REMOTE_ADMIN_IDS` | ✅ | Numeric Telegram user IDs allowed to use the panel, comma-separated |
| `TELEGRAM_2FA_VAULT_KEY` | optional | Encryption key for stored 2FA passwords (see [2FA vault](#2fa-vault)) |
| `TELEGRAM_BACKUP_CHANNEL` | optional | Backup channel ID or link |
| `TELEGRAM_DEVICE_MODEL` | optional | Device name shown in Telegram's active sessions |
| `TELEGRAM_SYSTEM_VERSION` | optional | System version shown in Telegram's active sessions |

To generate a vault key, run this once and store the output as `TELEGRAM_2FA_VAULT_KEY`:

```python
from cryptography.fernet import Fernet
print(Fernet.generate_key().decode())
```

### 2. Upload the files

Drag `Telegram_Master_V2_1_colab.py` and `colab_launcher.py` into the Colab file panel (📁). They land in `/content/`.

### 3. Copy them to Google Drive

Run this cell once. Approve the Drive permission prompt when it appears.

```python
import os, glob, shutil
from google.colab import drive
drive.mount("/content/drive")

CODE_DIR = "/content/drive/MyDrive/TelegramMaster/99_CODE"
os.makedirs(CODE_DIR, exist_ok=True)

def newest(marker, must_have=None):
    found = []
    for p in glob.glob("/content/*.py"):
        try:
            t = open(p, encoding="utf-8").read()
        except Exception:
            continue
        if marker in t and (must_have is None or must_have in t):
            found.append((os.path.getmtime(p), p))
    return max(found)[1] if found else None

bot = newest("TELEGRAM_DRIVE_MOUNT_DIR", "Session is not authorized")
launcher = newest("TELEGRAM_MASTER_LAUNCHER")

print("Python files in /content:", glob.glob("/content/*.py"))
if not bot:
    raise FileNotFoundError("Latest Telegram_Master_V2_1_colab.py not found in /content.")
if not launcher:
    raise FileNotFoundError("colab_launcher.py not found in /content.")

shutil.copy(bot, f"{CODE_DIR}/Telegram_Master_V2_1_colab.py")
shutil.copy(launcher, f"{CODE_DIR}/colab_launcher.py")
print("Saved to Drive:", os.listdir(CODE_DIR))
```

After this step the code lives permanently at `MyDrive/TelegramMaster/99_CODE/`. You do not need to upload it again.

## Run (every time)

Put this **one line** in a notebook cell and run it:

```python
from google.colab import drive; drive.mount('/content/drive'); exec(open('/content/drive/MyDrive/TelegramMaster/99_CODE/colab_launcher.py', encoding='utf-8').read())
```

On a fresh Colab VM, Google asks you to approve Drive access each time. This cannot be skipped.

The launcher runs these steps and prints progress:

1. Verifies that Drive is mounted and the bot code exists
2. Installs missing libraries (only on the first run of a VM)
3. Reads your Colab Secrets and passes them to the bot process only
4. Starts the bot and streams its logs into the cell output

A healthy start shows lines like:

```
Google Drive persistence (mounted folder) initialized: ...
Drive mount sync-down: N file(s) restored.
Remote UI: aiogram initialized
```

On a fresh install you will also see `No active sessions found`. This is expected until you add an account.

**Keep the browser tab open and the cell running.** When the cell stops, the bot stops.

## Adding accounts

1. In Telegram, open your **remote control bot** (the one whose token is `TELEGRAM_REMOTE_BOT_TOKEN`).
2. Use an account whose numeric ID is listed in `TELEGRAM_REMOTE_ADMIN_IDS`. Other users cannot use the panel.
3. Send `/start`, tap **Login** (the button is labeled in Persian: «ورود»), and follow the prompts: phone number, login code, and the 2FA password if the account has one.

Sessions are stored in `01_SESSIONS` and backed up to Drive automatically.

## 2FA vault

Stored 2FA passwords are encrypted in `secure_vault.enc` using `TELEGRAM_2FA_VAULT_KEY`.

To view them: remote bot → **Management** («مدیریت») → **2FA Management** («مدیریت 2FA»). Passwords are shown as copyable text to admins only.

Important rules:

- **A key must be set before you add an account**, otherwise its 2FA password is not stored. The temporary plaintext copy is removed the next time the account file is read, so it cannot be recovered later.
- Only accounts added through the **remote bot phone login** are stored. QR login does not store a password, and the legacy console menu does not use the vault.
- **Never change or lose the key.** With a wrong key the vault is read as empty, and the next stored password overwrites the old file, permanently erasing every saved password.
- Migrating from another host? Reuse the **same key** you used there.
- Delete the message in Telegram after viewing the passwords, since they stay in the chat history.

## Stopping and updating

**Stop:** press the **Stop** button on the running cell and wait up to a minute. The bot shuts down gracefully and saves everything to Drive first. Avoid closing the tab or disconnecting the runtime while it is running.

**Update the bot:** replace `Telegram_Master_V2_1_colab.py` in `MyDrive/TelegramMaster/99_CODE/` and run the one-liner again.

## Configuration reference

The launcher sets these for the bot process. Override them only if you know why.

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_DATA_DIR` | `/content/TelegramMaster` | Local working directory on the Colab VM |
| `TELEGRAM_DRIVE_MOUNT_DIR` | `/content/drive/MyDrive/TelegramMaster` | Drive folder used for persistence |
| `GOOGLE_DRIVE_SYNC_INTERVAL` | `60` | Seconds between background saves to Drive |
| `TM_DRIVE_ROOT` | `/content/drive/MyDrive/TelegramMaster` | Drive root used by the launcher (set before running to relocate it) |

The original Service-Account mode (`GOOGLE_DRIVE_FOLDER_ID` plus service-account credentials) is still supported when `TELEGRAM_DRIVE_MOUNT_DIR` is not set, but is not needed on Colab.

## Troubleshooting

> The launcher prints its own messages in Persian. The first column below gives their meaning in English.

| Symptom | Cause and fix |
|---|---|
| `Google Drive is not mounted` | The run line must start with `drive.mount('/content/drive')`. Approve the permission prompt. |
| `File not found: ...Telegram_Master_V2_1_colab.py` | The setup step was not completed. Redo [step 3](#3-copy-them-to-google-drive). |
| `These secrets are missing or Notebook access is off` | Add the listed secrets in 🔑 and enable **Notebook access** for this notebook. |
| `Session is not authorized (revoked, expired, or wrong API_ID/API_HASH)` | That account's session is dead. See [Dead sessions](#dead-sessions). Other accounts keep running. |
| Deleted account comes back after restart | Deletions are not mirrored to Drive. Delete the file from `MyDrive/TelegramMaster/01_SESSIONS/` manually. |
| `asyncio.run() cannot be called from a running event loop` | You ran the bot in-process (`%run` or `await run()`). Use the one-line launcher instead. |
| Library install fails | Re-run the cell. If it persists, copy the printed error output when asking for help. |
| Bot stops by itself | The Colab runtime was disconnected or reached its limits. See [Limitations](#limitations). |

### Dead sessions

If an account fails with `Session is not authorized`, check which sessions are valid (this works on copies and changes nothing):

```python
import os, glob, shutil
from telethon import TelegramClient

os.makedirs("/tmp/check", exist_ok=True)

async def check(api_id, api_hash):
    for f in sorted(glob.glob("/content/TelegramMaster/01_SESSIONS/*.session")):
        name = os.path.basename(f)[:-8]
        tmp = f"/tmp/check/{name}"
        shutil.copy(f, tmp + ".session")
        c = TelegramClient(tmp, api_id, api_hash)
        try:
            await c.connect()
            if await c.is_user_authorized():
                me = await c.get_me()
                print("OK   ", name, "|", me.phone or me.username or me.id)
            else:
                print("DEAD ", name)
        except Exception as e:
            print("ERROR", name, "|", type(e).__name__, e)
        finally:
            await c.disconnect()

# Run this while the bot is stopped, with your real credentials:
# await check(YOUR_API_ID, "YOUR_API_HASH")
```

Common causes: Telegram revoked the session after a login from a new IP, the device was removed under Telegram → Settings → Devices, or the API ID/hash differ from the ones used when the session was created.

To fix a dead account:

1. Remove it in the remote bot.
2. Delete its file from `MyDrive/TelegramMaster/01_SESSIONS/`.
3. Add it again through the remote bot login.

## Limitations

- **Colab is not a 24/7 host.** The runtime disconnects when the tab is closed, when idle for too long, or at the session time limit (about 12 hours on the free tier). Check Colab's current plans for background execution options.
- **The IP changes between sessions.** Accounts will log in from different data-center IPs, which Telegram may treat as suspicious and answer with warnings, limits, or session revocation.
- **Deletions are not synced to Drive** (same behavior as the original build). Remove stale files from Drive by hand.
- Colab Secrets are scoped per notebook. A new notebook needs **Notebook access** enabled again.

## Security notes

- Keep your `api_id`, `api_hash`, bot tokens, and vault key **only in Colab Secrets**. Never paste them into notebook cells or commit them anywhere.
- Secrets are handed to the bot process through its environment and are never written to Drive.
- Keep `TELEGRAM_REMOTE_ADMIN_IDS` limited to people you fully trust. Admins can see 2FA passwords and control every connected account.
- Session files grant full access to a Telegram account. Treat the `TelegramMaster` Drive folder as sensitive and do not share it.
- Never type a phone number or bot token into an unexpected prompt. The bot never asks for one in the notebook; all logins happen through the remote bot.
