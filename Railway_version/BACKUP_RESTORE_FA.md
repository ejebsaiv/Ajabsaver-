# بکاپ و بازیابی Telegram Master روی Railway

این راهنما کنار کد در ریپو است تا برای دیپلوی دوباره دنبال چیزی نگردید.

## بکاپ شامل چیست؟

یک فایل رمزشده (`.tmbk`) که این‌ها را دارد:

| چه چیزی | کجا بود |
|---|---|
| حساب‌ها، تنظیمات، تاریخچه، دستورهای سفارشی کاربران | `00_SYSTEM` روی Volume |
| سشن‌های تلگرام (ورود حساب‌ها) | `01_SESSIONS` روی Volume |
| رمز ذخیره‌شده‌ی 2FA | `00_SYSTEM/secure_vault.enc` |
| متغیرهای سرویس، از جمله `TELEGRAM_2FA_VAULT_KEY` | Variables در Railway (داخل فایل `env.json` بکاپ) |

کد پروژه داخل بکاپ نیست، چون در GitHub است (برنچ `Railway`، پوشه‌ی `Railway_version`).

فایل با «عبارت رمز» شما رمز می‌شود. بدون آن بازشدنی نیست، پس نگهداشتنش در چت تلگرام بی‌خطر است. **عبارت رمز را جای امن (مثلاً password manager) بنویسید. اگر گم شود بکاپ بی‌فایده است.**

## گرفتن بکاپ

۱. Railway ← سرویس ← تب **Console**.
۲. این دستور را بزنید (عبارت رمز را خودتان بنویسید، حداقل ۸ کاراکتر):

```
BACKUP_PASSPHRASE='عبارت-رمز-شما' python3 /app/railway_backup.py backup
```

۳. باید ببینید `✅ Backup written and verified` و `✅ Sent to Telegram`.
۴. ربات ریموت دو پیام برای شما می‌فرستد: خود فایل بکاپ، و پیامی که `file_id` دارد. **`file_id` را یادداشت کنید** (برای بازیابی لازم است).

نکته‌ها:
- یک نسخه هم روی Volume می‌ماند: `/data/backups/` (آخرین ۵ تا).
- بکاپ کامل‌تر (با مدیای ذخیره‌شده و لاگ‌ها): `--full` را به آخر دستور اضافه کنید.
- اگر پیام «not visible in this shell» آمد، ربات ریموت را دستی بدهید: `--token توکن --chat-id آی‌دی_شما`.
- اگر `python3: not found` گفت، به‌جای آن `python` بنویسید.

## بازیابی در پروژه‌ی جدید Railway

۱. **سرویس جدید:** New Project ← Deploy from GitHub، همین ریپو، برنچ `Railway`.
   **Settings ← Root Directory:** `Railway_version`
۲. **Volume:** یک Volume بسازید و Mount Path را `/data` بگذارید.
۳. **Variables:** این ۵ تا باید از قبل باشند تا ربات بالا بیاید (از BotFather و my.telegram.org بردارید):
   `TELEGRAM_API_ID`، `TELEGRAM_API_HASH`، `TELEGRAM_BOT_TOKEN`، `TELEGRAM_REMOTE_BOT_TOKEN`، `TELEGRAM_REMOTE_ADMIN_IDS`
   و `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30`
۴. **Restart Policy:** `Always`، **Replicas:** `1`. Deploy کنید تا Online شود.
۵. **Console** سرویس جدید:

```
BACKUP_PASSPHRASE='عبارت-رمز-شما' python3 /app/railway_backup.py restore --file-id FILE_ID --show-env
```

   (`FILE_ID` را از پیام ربات بگذارید. اگر فایل را روی کامپیوتر دارید: با Railway CLI آپلود کنید
   `railway volume files upload ./فایل.tmbk /backups/فایل.tmbk` و به‌جای `--file-id` بنویسید
   `--file /data/backups/فایل.tmbk`)
۶. دستور مقدار متغیرها را چاپ می‌کند. **مهم‌ترین‌شان `TELEGRAM_2FA_VAULT_KEY` است**؛ اگر آن را نگذارید رمزهای ذخیره‌شده‌ی 2FA برای همیشه باز نمی‌شوند. همه را در Variables بگذارید (اگر `TELEGRAM_BACKUP_CHANNEL` هم بود).
۷. **Restart** سرویس. در Logs باید حساب‌ها بالا بیایند.

## خطاهای رایج

| پیام | معنی |
|---|---|
| `wrong passphrase, or the file is damaged` | عبارت رمز اشتباه است یا فایل خراب شده |
| `already contains accounts or sessions ... --force` | روی Volume از قبل حساب هست. اگر مطمئنید، `--force` اضافه کنید (حساب‌های فعلی در `/data/backups/replaced_...` می‌مانند) |
| `refusing unsafe path in archive` | فایل دست‌کاری شده؛ استفاده نکنید |
| `Session is not authorized` در Logs | تلگرام آن سشن را باطل کرده (مثلاً بعد از تغییر IP)؛ آن حساب را دوباره از ربات ریموت وارد کنید |

## قانون مهم

همان سشن را هیچ‌وقت هم‌زمان روی دو جا (Railway قدیمی، Railway جدید، Colab، Serv00) روشن نگه ندارید. قبل از بازیابی، سرویس قدیمی را خاموش کنید.


## تاپیک‌بندی بکاپ (Bot API)

- فایل‌های تا ۵۰ مگابایت: ربات مستقیم در تاپیک همان چت ارسال می‌کند.
- فایل‌های بزرگ‌تر از ۵۰ مگابایت: یک کانال/گروه خصوصی به‌عنوان `TELEGRAM_STAGING_CHANNEL` بسازید، ربات و همه‌ی اکانت‌های کاربری را ادمین آن کنید. سشن کاربری فایل را به staging می‌فرستد و ربات آن را با `copyMessage` به تاپیک منتقل می‌کند.
