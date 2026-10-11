# Telegram Master — Railway Edition

Same bot logic as the Colab edition. Only the runtime layer changed:

| Colab edition | Railway edition |
|---|---|
| Colab Secrets | Railway service **Variables** |
| Google Drive mount + 60 s sync | Railway **Volume** (persistent disk) |
| `colab_launcher.py` | `railway.toml` start command |
| Stop button (SIGINT) | SIGTERM handled → graceful shutdown |
| Drive required | Google Drive optional (extra backup only) |

## Deploy

1. Push this folder to the `Railway` branch.
2. Railway → New Project → Deploy from GitHub → this repo, branch `Railway`.
3. Service → Settings → **Root Directory** = `Railway_version`.
4. Service → **Volumes** → add a volume (e.g. mount path `/data`). Without it every redeploy erases sessions.
5. Service → **Variables** → add everything from `.env.example` (required ones at least).
6. Keep **replicas = 1**. Never run the same sessions in Colab/Serv00 at the same time.
7. Deploy. Healthy logs: `Runtime configuration loaded...`, `Remote UI: aiogram initialized`.

Optional but recommended: set `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30` so the bot has time to shut down cleanly on redeploy.

## Data

Everything lives under `<volume>/TelegramMaster/` (`00_SYSTEM`, `01_SESSIONS`, ...). Override with `TELEGRAM_DATA_DIR`.

## Optional Google Drive backup

Set `GOOGLE_DRIVE_FOLDER_ID` and `GOOGLE_SERVICE_ACCOUNT_JSON_B64` (base64 of the service-account JSON). Local files are uploaded every `GOOGLE_DRIVE_SYNC_INTERVAL` seconds and on shutdown. On startup, Drive is only used to restore when the volume has no `.session` files. Treat it as a backup, not as the primary store.

## Moving from Colab

Download `01_SESSIONS/` and `00_SYSTEM/` from the Drive folder and put them in the volume. Reuse the **same** `TELEGRAM_2FA_VAULT_KEY`. Stop the Colab runtime first. Note that a new IP may make Telegram revoke a session; if so, log in again through the remote bot.

## Security

Never commit `.env`, `*.session`, `*.db`, `secure_vault.enc` or service-account JSON.
