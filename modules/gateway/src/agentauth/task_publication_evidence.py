"""Trusted stopped-publisher image, callback and retained-manifest evidence.

The exact callback proves a stopped serial coroutine. The reviewed GitHub
synchronous endpoint contract is the historical evidence basis; it does not
supply an unlogged provider HTTP status or prove that no provider effect occurred.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import timedelta
from uuid import UUID

from src.agentauth.task_board_read_evidence import _envelope, _events, image_sources
from src.agentauth.task_publication_recovery import CLASSIFICATION, CONTRACT, MODE, SOURCE_HASHES, instant
from src.agentauth.task_repository_publication import TaskChangeManifest
from src.agentauth.task_repository_scope import selected
from src.tasks.records import payload_digest


def _operation_trace_warning(value, operation_key):
    # The text filter also matches the named asyncio task emitted by the
    # structured logger. Recognize only this observed OpenTelemetry warning,
    # with no operation/exception fields or unknown extras. Its enclosing
    # request, pod and immutable image are verified before classification.
    return (
        set(value) == {"level", "message", "module", "request_id", "taskName", "timestamp"}
        and value["module"] == "opentelemetry.trace.span"
        and value["level"] == "WARNING"
        and value["message"] == "Invalid key/value pair (xrsr, None) found."
        and value["taskName"] == "task-provider:" + operation_key
    )


class _StoppedPublicationEvidence:
    def __init__(
        self, *, aws, artifacts, account, region, log_group, gateway_request_id, worker_namespace, gateway_namespace, worker_image, gateway_image
    ):
        UUID(gateway_request_id)
        self.aws, self.artifacts, self.account, self.region = aws, artifacts, account, region
        self.group, self.request_id = log_group, gateway_request_id
        self.worker_namespace, self.gateway_namespace = worker_namespace, gateway_namespace
        self.worker_image, self.gateway_image = worker_image, gateway_image

    def _manifest(self, basis):
        intent = basis["publication"]["binding"]
        artifact = self.artifacts.load_artifact(artifact_id=intent["artifact_id"])
        if (
            artifact is None
            or artifact.task_id != basis["identity"]["task_id"]
            or artifact.tenant_id != basis["identity"]["tenant"]
            or artifact.owner_principal_id != basis["identity"]["canonical_principal"]
            or artifact.version != 1
            or artifact.content_type != "application/json"
            or artifact.content_sha256 != intent["artifact_digest"]
        ):
            raise ValueError("Retained manifest identity differs")
        raw = self.artifacts.read_artifact(record=artifact)
        if not 0 < len(raw) <= 262144 or hashlib.sha256(raw).hexdigest() != intent["artifact_digest"]:
            raise ValueError("Retained publication manifest bytes differ")
        manifest = TaskChangeManifest.model_validate(json.loads(raw))
        manifest.file_changes()
        binding = intent["repository_binding"]["binding"]
        if (
            manifest.local_head != intent["commit"]
            or any(getattr(manifest, key) != binding[key] for key in ("provider", "repository", "repository_id", "source_revision"))
            or any(not selected(change.path, binding["path_prefixes"]) for change in manifest.changes)
        ):
            raise ValueError("Historical manifest exceeds the frozen repository scope")
        return hashlib.sha256(raw).hexdigest()

    def _collect(self, basis, *, contract):
        # Closed reviewed contracts only. Operators cannot supply image source
        # hashes or an exception class to reinterpret a stopped publication.
        if contract == CONTRACT:
            if basis.get("contract") != CONTRACT or "failure_diagnostic" in basis["publication"]:
                raise ValueError("Historical evidence cannot admit a prospective diagnostic")
            sources, exception_type = SOURCE_HASHES, "OperationRefusedError"
        else:
            from src.agentauth import task_publication_refusal_recovery as refusal

            if contract != refusal.CONTRACT or basis.get("contract") != refusal.CONTRACT:
                raise ValueError("Unsupported stopped publication evidence contract")
            refusal.validate_diagnostic(basis["publication"].get("failure_diagnostic"))
            sources, exception_type = refusal.SOURCE_HASHES, "ProviderRequestError"
        if self.worker_namespace != basis["workload"]["namespace"]:
            raise ValueError("Historical worker namespace differs")
        if self.aws.client("sts").get_caller_identity()["Account"] != self.account:
            raise ValueError("AWS account differs from selected target")
        tool = basis["tool"]
        start = int((instant(tool["claimed_at"]) - timedelta(seconds=5)).timestamp() * 1000)
        end = int((instant(basis["task"]["child_exit"]["stopped_at"]) + timedelta(seconds=30)).timestamp() * 1000)
        if not 0 < end - start <= 20 * 60 * 1000:
            raise ValueError("Historical publication log window exceeds bound")
        logs = self.aws.client("logs", region_name=self.region)
        # Include worker startup so its canonical Task/invocation identity can
        # be tied to the stopped grant independently of this particular error.
        worker = _events(logs, self.group, start=max(0, start - 6 * 60 * 60 * 1000), end=end, needle=basis["workload"]["uid"])
        request = _events(logs, self.group, start=start, end=end, needle=self.request_id)
        operation_key = "publication:" + basis["publication"]["request_digest"]
        operations = _events(logs, self.group, start=start, end=end, needle=operation_key)
        if not worker or not request or not operations:
            raise ValueError("Historical publisher and worker evidence is unavailable")
        correlated = False
        for event in worker:
            value, pod = _envelope(event)
            if (
                pod.get("pod_id") != basis["workload"]["uid"]
                or pod.get("pod_name") != basis["workload"]["name"]
                or pod.get("namespace_name") != self.worker_namespace
                or pod.get("container_name") != "agent-worker"
                or pod.get("container_hash") != self.worker_image
            ):
                raise ValueError("Historical worker identity or image differs")
            correlated |= basis["identity"]["task_id"] in value.get("message", "") or basis["identity"]["invocation_id"] in value.get("message", "")
        if not correlated:
            raise ValueError("Historical worker Task correlation is absent")
        boundaries, pods, callbacks, expected_operations = {}, set(), [], []
        for event in request:
            value, pod = _envelope(event)
            if (
                value.get("request_id") != self.request_id
                or pod.get("namespace_name") != self.gateway_namespace
                or pod.get("container_name") != "bedrockgateway"
                or pod.get("container_hash") != self.gateway_image
                or not pod.get("pod_id")
            ):
                raise ValueError("Historical publisher request or immutable image differs")
            pods.add(pod["pod_id"])
            kind = value.get("event")
            if kind in {"request_start", "request_end"}:
                if kind in boundaries:
                    raise ValueError("Historical publisher request boundary is ambiguous")
                boundaries[kind] = (event, value)
            if value.get("operation_key") == operation_key:
                callbacks.append((event, value))
                expected_operations.append(event)
            elif _operation_trace_warning(value, operation_key):
                expected_operations.append(event)
        # Retain and compare the full raw inventory, including every classified
        # warning. Unknown matches, missing records and changed duplicate bytes
        # cannot be discarded to manufacture a unique stopped callback.
        if len(pods) != 1 or set(boundaries) != {"request_start", "request_end"} or len(callbacks) != 1 or operations != expected_operations:
            raise ValueError("Complete exact serial publisher callback correlation is required")
        first, last = boundaries["request_start"], boundaries["request_end"]
        callback, stopped = callbacks[0]
        if (
            any(value.get("path") != "/internal/v1/agent/task/repository-publication" or value.get("method") != "POST" for _, value in (first, last))
            or last[1].get("status_code") != 202
            or stopped.get("message") != "Task provider operation stopped"
            or stopped.get("exception_type") != exception_type
            or not instant(tool["claimed_at"])
            <= instant(first[1]["timestamp"])
            <= instant(last[1]["timestamp"])
            <= instant(stopped["timestamp"])
            <= instant(tool["completed_at"])
            or not first[0]["timestamp"] <= last[0]["timestamp"] <= callback["timestamp"]
        ):
            raise ValueError("Historical publisher is not the exact stopped serial operation")
        provenance = image_sources(
            self.aws.client("ecr", region_name=self.region),
            image=self.gateway_image,
            account=self.account,
            region=self.region,
            expected=sources,
        )
        # Also verify that the observed worker image is immutable and actually
        # exists in the selected registry. No worker-source inference is made.
        worker_provenance = image_sources(
            self.aws.client("ecr", region_name=self.region), image=self.worker_image, account=self.account, region=self.region, expected={}
        )
        manifest_digest = self._manifest(basis)

        def inventory(events):
            rows = [
                {"id": event["eventId"], "stream": event["logStreamName"], "sha256": hashlib.sha256(event["message"].encode()).hexdigest()}
                for event in events
            ]
            return {"count": len(rows), "sha256": payload_digest(rows)}

        return {
            "image_provenance": provenance,
            "worker_image_provenance": worker_provenance,
            "manifest_sha256": manifest_digest,
            "publisher": {
                "operation_key": operation_key,
                "exception_type": stopped["exception_type"],
                "stopped_at": stopped["timestamp"],
                "callback_event_id": callback["eventId"],
                "pod_uid": next(iter(pods)),
            },
            "request_evidence": {
                "log_group": self.group,
                "request_id": self.request_id,
                "gateway_http_status": 202,
                "worker": inventory(worker),
                "gateway": inventory(request),
                "operation": inventory(operations),
            },
        }

    async def read(self, basis):
        return await asyncio.to_thread(self._read, basis)


class HistoricalPublicationEvidence(_StoppedPublicationEvidence):
    def _read(self, basis):
        evidence = self._collect(basis, contract=CONTRACT)
        return {
            "contract": CONTRACT,
            "mode": MODE,
            "classification": CLASSIFICATION,
            "basis_sha256": payload_digest(basis),
            "sources": SOURCE_HASHES,
            "provider_http_status": None,
            "no_effect_proven": False,
            "replay_permitted": False,
            "output": "unavailable",
            **evidence,
            "historical_contract": {
                "description_revision": "2a33d9cc5d1dc6ca603b908e0796454af88c1999",
                "publication_calls": "serial_synchronous_github_git_and_pull_request_endpoints",
                "limitation": (
                    "The exact provider status was not logged; current visibility and a finished serial publisher "
                    "support only a distinct successor, not a no-effect claim."
                ),
            },
        }
