FROM public.ecr.aws/docker/library/python:3.13.16-slim@sha256:bb2988715db2cf7ace7b53f38f3cffbef7c7046a656bee66245eb0ed386e2e81
WORKDIR /app
RUN apt-get update && apt-get -y upgrade && apt-get clean && rm -rf /var/lib/apt/lists/*
COPY modules/insights/emitter/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY modules/insights/worker/server.py /app/server.py
COPY modules/insights/worker/controller.py /app/controller.py
COPY modules/insights/worker/pipeline_runtime.py /app/pipeline_runtime.py
COPY modules/insights/worker/pipeline_admission.py /app/pipeline_admission.py
COPY modules/insights/worker/story_runtime.py /app/story_runtime.py
COPY modules/insights/worker/deployment_runtime.py /app/deployment_runtime.py
COPY modules/insights/worker/story_trace.py /app/story_trace.py
COPY modules/insights/worker/events.py /app/events.py
COPY modules/insights/worker/dora_runtime.py /app/dora_runtime.py
COPY modules/insights/worker/dataset_runtime.py /app/dataset_runtime.py
COPY modules/insights/worker/publication_refresh.py /app/publication_refresh.py
COPY modules/insights/worker/schedule_runtime.py /app/schedule_runtime.py
COPY modules/insights/worker/source_refresh.py /app/source_refresh.py
COPY modules/insights/worker/native_refresh.py /app/native_refresh.py
COPY modules/insights/worker/continuous_runtime.py /app/continuous_runtime.py
COPY modules/insights/worker/service_admission.py /app/service_admission.py
COPY modules/insights/emitter/lineage_export.py modules/insights/emitter/lineage_mappers.py /app/
COPY modules/insights/emitter/usage_adapter.py /app/insights/emitter/usage_adapter.py
COPY modules/insights/scripts/publish_ci_evidence.py /app/insights/scripts/publish_ci_evidence.py
COPY modules/insights/emitter/registry_adapter.py modules/insights/emitter/registry_runtime.py modules/insights/emitter/s3_admission.py /app/
COPY modules/insights/emitter/upload_sessions.py /app/upload_sessions.py
COPY modules/insights/schemas/admission-v2.json /app/admission-v2.json
COPY modules/insights/adapters/source.py modules/insights/adapters/story_history.py modules/insights/adapters/jira_snapshot.py modules/insights/adapters/deployment_evidence.py /app/insights/adapters/
COPY modules/insights/adapters/repository_deployments.py /app/insights/adapters/repository_deployments.py
COPY modules/insights/adapters/incident_evidence.py /app/insights/adapters/incident_evidence.py
COPY modules/insights/adapters/__init__.py modules/insights/adapters/ci_evidence.py modules/insights/adapters/native_lineage.py modules/insights/adapters/report_evidence.py modules/insights/adapters/requirements.py modules/insights/adapters/usage_lineage.py /app/insights/adapters/
COPY modules/insights/schemas/source-evidence-v1.json modules/insights/schemas/deployment-evidence-v1.json modules/insights/schemas/report-evidence-v1.json /app/insights/schemas/
COPY modules/insights/schemas/usage-evidence-v1.json /app/insights/schemas/usage-evidence-v1.json
COPY modules/insights/schemas/incident-report-v1.json /app/insights/schemas/incident-report-v1.json
COPY modules/insights/schemas/tracker-snapshot-v1.json /app/insights/schemas/tracker-snapshot-v1.json
COPY modules/insights/schemas/validate.py /app/schemas/validate.py
COPY modules/insights/schemas/lineage/v1 /app/schemas/lineage/v1
COPY modules/insights/projection.py modules/insights/results.py /app/insights/
COPY modules/insights/pipelines /app/insights/pipelines/
COPY modules/insights/datasets /app/insights/datasets/
COPY modules/insights/schemas/admission-v2.json /app/insights/schemas/admission-v2.json
COPY modules/insights/schemas/dataset-manifest-v2.json /app/insights/schemas/dataset-manifest-v2.json
COPY modules/insights/schemas/evidence-policy/v1/descriptor.schema.json /app/insights/schemas/evidence-policy/v1/descriptor.schema.json
COPY modules/insights/schemas/registry/v1/admission.schema.json /app/registry-admission.schema.json
RUN addgroup --system --gid 10001 appgroup && adduser --system --uid 10001 --ingroup appgroup appuser
USER appuser
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/health', timeout=5).close()"
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080"]
