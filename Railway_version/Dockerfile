FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY Telegram_Master_V2_1_railway.py .
COPY railway_backup.py .

# Exec form: Python runs as PID 1 and receives Railway's SIGTERM directly.
CMD ["python", "-u", "Telegram_Master_V2_1_railway.py"]
