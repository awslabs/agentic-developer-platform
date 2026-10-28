"""Bounded L5 boundary for a separately qualified, isolated Transform executor."""

import asyncio
import json
from hashlib import sha256
from typing import Protocol

from fastapi import HTTPException
from httpx import HTTPStatusError

from l5_services.adapters.protocol import AdapterOutcome
from l5_services.adapters.transform.qualification import NativeReadback, ProviderQualification, reconcile_attempt
from l5_services.work_store import TRANSFORM_SUBMIT_OPERATION


class TransformExecutorBridge(Protocol):
    """Trusted L5 transport; never reuse a validation Task identity for these calls."""

    async def launch_provider(self, *, intent: dict, manifest: dict, authority) -> dict | None: ...

    async def read_provider(self, *, intent: dict, authority) -> dict | None: ...

    async def collect_provider(self, *, intent: dict, authority) -> dict | None: ...

    async def request_stop(self, *, intent: dict, authority) -> dict | None: ...


class TransformAdapter:
    def __init__(self, bridge: TransformExecutorBridge | None, *, call_seconds=5):
        if not 0 < call_seconds <= 10:
            raise ValueError("Transform control calls must be bounded")
        self.bridge = bridge
        self.call_seconds = call_seconds

    def _qualification(self, run):
        qualification = ProviderQualification.model_validate(run.admission["transform_qualification"])
        if self.bridge is None or not qualification.ready_for_submission:
            raise PermissionError("qualified L5 Transform executor is unavailable")
        return qualification

    def _intent(self, run, attempt):
        qualification = self._qualification(run)
        expected_token = sha256(
            f"{run.tenant_id}:{run.run_id}:{TRANSFORM_SUBMIT_OPERATION}:{attempt.input_hash}".encode()
        ).hexdigest()
        if (run.service_id != "transform" or attempt.run_id != run.run_id
                or attempt.idempotency_token != expected_token):
            raise ValueError("Transform run and attempt differ")
        return {"executor_name": "tf-" + sha256(
                    f"{run.tenant_id}:{run.run_id}:{attempt.idempotency_token}".encode()).hexdigest()[:40],
                "tenant_id": run.tenant_id, "project_id": run.project_id, "run_id": run.run_id,
                "attempt_token": attempt.idempotency_token, "input_hash": attempt.input_hash,
                "executor_binding_ref": run.admission["transform_settings"]["executor_binding_ref"],
                "image_digest": qualification.image_digest, "binary_sha256": qualification.binary_sha256,
                "definition_revision": qualification.definition_revision,
                "goal": run.input["transform_input"]["goal"],
                "read_paths": run.admission["transform_settings"]["read_paths"],
                "write_paths": run.admission["transform_settings"]["write_paths"],
                "excluded_paths": run.admission["transform_settings"]["excluded_paths"]}

    def _native(self, intent, receipt, qualification, attempt):
        if not isinstance(receipt, dict) or receipt.get("executor_name") != intent["executor_name"]:
            return None, None
        uid = receipt.get("executor_uid")
        if not isinstance(uid, str) or not uid:
            return None, None
        try:
            readback = NativeReadback.model_validate(receipt.get("readback"))
        except (ValueError, TypeError):
            return None, None
        verdict = reconcile_attempt(attempt, qualification, readback)
        if verdict.status != "observed":
            return None, None
        native = {"tenant_id": intent["tenant_id"], "project_id": intent["project_id"],
                  "executor_name": intent["executor_name"], "executor_uid": uid,
                  "native_id": verdict.native_id, "attempt_token": intent["attempt_token"],
                  "input_hash": intent["input_hash"]}
        return native, verdict.provider_state

    def _check_native(self, intent, native):
        if not isinstance(native, dict) or any(native.get(key) != intent[key] for key in (
                "tenant_id", "project_id", "executor_name", "attempt_token", "input_hash")):
            raise ValueError("native identity differs from committed attempt")
        if not native.get("executor_uid") or not native.get("native_id"):
            raise ValueError("native identity is incomplete")

    async def submit(self, run, manifest, attempt, session):
        intent = self._intent(run, attempt)
        expected = sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if (attempt.input_hash != expected or manifest.get("scope") != run.admission["scope"]
                or manifest.get("sources") != run.input["sources"]
                or manifest.get("run_id") != run.run_id
                or manifest.get("source_snapshot_ids") != [
                    snapshot["snapshot_id"] for snapshot in run.admission["source_snapshots"]]):
            raise ValueError("provider launch differs from sealed source and attempt")
        receipt = await asyncio.wait_for(self.bridge.launch_provider(
            intent=intent, manifest=manifest, authority=session), timeout=self.call_seconds)
        native, _ = self._native(intent, receipt, self._qualification(run), attempt)
        return AdapterOutcome("accepted", native_job_ref=native) if native else AdapterOutcome("unknown")

    async def _read_provider(self, intent, session):
        try:
            return await asyncio.wait_for(self.bridge.read_provider(
                intent=intent, authority=session), timeout=self.call_seconds)
        except HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            return None
        except HTTPException as error:
            if error.status_code != 404:
                raise
            return None
        except FileNotFoundError:
            return None

    async def reconcile_submit(self, run, attempt, session):
        intent = self._intent(run, attempt)
        receipt = await self._read_provider(intent, session)
        native, _ = self._native(intent, receipt, self._qualification(run), attempt)
        return AdapterOutcome("accepted", native_job_ref=native) if native else AdapterOutcome("unknown")

    async def observe(self, run, native_job_ref, attempt, session):
        intent = self._intent(run, attempt)
        self._check_native(intent, native_job_ref)
        receipt = await self._read_provider(intent, session)
        native, state = self._native(intent, receipt, self._qualification(run), attempt)
        if native != native_job_ref or state is None:
            return AdapterOutcome("unknown")
        return AdapterOutcome(state, observation={"native_job_ref": native, "outcome": state,
                                                  "executor_uid": native["executor_uid"]})

    async def collect(self, run, native_job_ref, attempt, session):
        intent = self._intent(run, attempt)
        self._check_native(intent, native_job_ref)
        receipt = await asyncio.wait_for(self.bridge.collect_provider(
            intent=intent, authority=session), timeout=self.call_seconds)
        if (not isinstance(receipt, dict) or receipt.get("native_job_ref") != native_job_ref
                or receipt.get("state") != "completed" or not isinstance(receipt.get("artifacts"), dict)):
            return AdapterOutcome("unknown")
        return AdapterOutcome("completed", result=receipt["artifacts"])

    async def cancel(self, run, native_job_ref, attempt, session):
        intent = self._intent(run, attempt)
        self._check_native(intent, native_job_ref)
        if self._qualification(run).cancel.status != "supported":
            return AdapterOutcome("unknown")
        await asyncio.wait_for(self.bridge.request_stop(intent=intent, authority=session),
                               timeout=self.call_seconds)
        return await self.observe(run, native_job_ref, attempt, session)
