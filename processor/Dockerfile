# The processor: moves spans and logs from Redis into PostgreSQL. Same base as the services.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ common/
COPY processor/ processor/
COPY db/ db/

RUN useradd --create-home appuser
USER appuser

CMD ["python", "-m", "processor.main"]
