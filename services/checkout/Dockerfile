# Build context is the repo root so the image can include common/.
FROM python:3.13-slim

# Don't write .pyc files; flush logs immediately so 'docker compose logs' is live.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SERVICE_NAME=checkout

WORKDIR /app

# Copy requirements first: this layer is cached until requirements.txt changes,
# so editing code doesn't reinstall every package.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ common/
COPY services/__init__.py services/__init__.py
COPY services/checkout/ services/checkout/

# Run as a non-root user (a container escape then lands as an unprivileged user).
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
CMD ["uvicorn", "services.checkout.main:app", "--host", "0.0.0.0", "--port", "8000"]
