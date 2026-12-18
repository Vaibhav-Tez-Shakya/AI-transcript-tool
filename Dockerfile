FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ZOOM_HEADLESS=true \
    BROWSER_WEBRTC_AUDIO=true \
    ROOM_MIC=off \
    PORT=8000

COPY requirements-cloud.txt .
RUN pip install --no-cache-dir -r requirements-cloud.txt && \
    playwright install chromium

COPY src/ ./src/
COPY web_bot/ ./web_bot/

RUN mkdir -p /app/data /app/config

EXPOSE 8000

CMD ["sh", "-c", "uvicorn web_bot.web_server:app --host 0.0.0.0 --port ${PORT:-8000}"]
