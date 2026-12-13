FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.lock.txt ./
RUN pip install --no-cache-dir -r requirements.lock.txt

COPY tradebot ./tradebot
COPY migrations ./migrations
COPY dashboard ./dashboard
COPY tests ./tests
COPY web ./web
COPY pytest.ini ./

RUN useradd -m bot && mkdir -p /app/reports /app/models && chown -R bot /app
USER bot

CMD ["python", "-m", "tradebot", "status"]
