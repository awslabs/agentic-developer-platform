FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app HOME=/tmp

ADD https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /etc/ssl/certs/rds-global-bundle.pem
RUN pip install --no-cache-dir \
    'sqlalchemy[asyncio]==2.0.46' 'asyncpg==0.30.0' \
    'pydantic-settings==2.14.2' 'boto3==1.43.111' 'kubernetes==33.1.0' \
 && chmod 644 /etc/ssl/certs/rds-global-bundle.pem

COPY modules/gateway/src /app/src
COPY modules/smart-gateway/endpoint/reconciler /app/reconciler

USER 65532:65532
CMD ["python", "-m", "reconciler.worker"]
