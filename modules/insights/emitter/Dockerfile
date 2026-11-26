# Build from the repository root; no source checkout at container startup.
FROM public.ecr.aws/docker/library/python:3.13.16-slim@sha256:bb2988715db2cf7ace7b53f38f3cffbef7c7046a656bee66245eb0ed386e2e81
WORKDIR /app
RUN apt-get update && apt-get -y upgrade && apt-get clean && rm -rf /var/lib/apt/lists/*
COPY modules/insights/emitter/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY libs/python/adp-common /opt/adp-common
RUN pip install --no-cache-dir --no-deps /opt/adp-common
COPY modules/insights/emitter/server.py /app/server.py
COPY modules/insights/emitter/registry_runtime.py modules/insights/emitter/registry_adapter.py modules/insights/emitter/s3_admission.py modules/insights/emitter/upload_sessions.py /app/
COPY modules/insights/schemas/registry/v1/admission.schema.json /app/registry-admission.schema.json
COPY modules/insights/schemas/admission-v2.json /app/admission-v2.json
COPY modules/insights/adapters/source.py modules/insights/adapters/deployment_evidence.py /app/insights/adapters/
COPY modules/insights/adapters/ci_evidence.py modules/insights/adapters/incident_evidence.py /app/insights/adapters/
COPY modules/insights/schemas/source-evidence-v1.json modules/insights/schemas/deployment-evidence-v1.json /app/insights/schemas/
COPY modules/insights/schemas/report-evidence-v1.json modules/insights/schemas/incident-report-v1.json /app/insights/schemas/
COPY modules/insights/emitter/usage_adapter.py /app/emitter/usage_adapter.py
COPY modules/insights/emitter/registry_adapter.py modules/insights/emitter/registry_runtime.py modules/insights/emitter/s3_admission.py /app/
COPY modules/insights/schemas/registry/v1/admission.schema.json /app/registry-admission.schema.json
COPY modules/insights/schemas/usage-evidence-v1.json /app/schemas/usage-evidence-v1.json
RUN addgroup --system --gid 10001 appgroup && adduser --system --uid 10001 --ingroup appgroup appuser
USER appuser
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/health', timeout=5).close()"
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080"]
