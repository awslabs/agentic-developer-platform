"""Inspect one original candidate with GET-only ports; never settle or replace it."""

import json
import re
from hashlib import sha256

from l5_services.adapters.transform.cleanup import termination
from l5_services.adapters.transform.pod_isolation import input_sources, pod_manifest, validate_node, validate_pod
from l5_services.adapters.transform.provider_job import NDJSON_BINARY_SHA256
from l5_services.adapters.transform.provider_runner import MAX_PAYLOAD_BYTES
from l5_services.adapters.transform.qualification import NativeReadback
from l5_services.adapters.transform.qualification_candidate import ACTION, CandidatePins, CandidateSelection, digest
from l5_services.adapters.transform.qualification_proposal import CandidateProposalReader, CandidateReviewAuthority, require
from l5_services.adapters.transform.verification import _timestamp


MAX_LOG_BYTES = MAX_PAYLOAD_BYTES


def original_intent(operation):
    selected, reference = operation["selection"], operation.get("readback_ref")
    operation_id = operation["operation_id"]
    require(isinstance(reference, dict) and reference.get("schema") == "transform-candidate-send/v1"
            and reference.get("qualified") is False
            and all(isinstance(reference.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", reference[key])
                    for key in ("intent_sha256", "manifest_sha256")), "original send identity unavailable")
    name = "tf-" + digest([operation_id, selected])[:40]
    require(reference.get("executor_name") == name, "original executor identity differs")
    settings = selected["transform_settings"]
    return {"executor_name": name, **{field: selected["scope"][field]
            for field in ("tenant_id", "product_id", "project_id")}, "run_id": operation_id,
            "attempt_token": digest([operation_id, "original-native-candidate"]),
            "input_hash": reference["manifest_sha256"],
            "image_digest": selected["pins"]["provider_image"].split("@", 1)[1],
            "binary_sha256": NDJSON_BINARY_SHA256,
            "definition_revision": settings["definition_ref"]["record_revision"],
            "executor_binding_ref": settings["executor_binding_ref"]}


def native_readbacks(raw, intent):
    """Retain parsed identity/status only. Missing output never proves no effect."""
    require(isinstance(raw, bytes) and len(raw) < MAX_LOG_BYTES, "original log bound exceeded")
    observations, stopped = [], False
    for line in raw.splitlines():
        require(not stopped, "output follows a stopped or unidentified original conversation")
        receipt = json.loads(line)
        require(isinstance(receipt, dict) and receipt.get("kind") == "transform-provider-observation-v1"
                and all(receipt.get(key) == value for key, value in intent.items())
                and "readback" in receipt, "original log identity differs")
        if receipt["readback"] is None:
            require(not observations and not any(key in receipt for key in ("patch", "candidate_files", "candidate_modes")),
                    "original null readback conflicts with native evidence")
            stopped = True
            continue
        value = NativeReadback.model_validate(receipt["readback"])
        require(value.native_id and value.attempt_token == intent["attempt_token"]
                and value.input_hash == intent["input_hash"]
                and (not observations or observations[-1]["native_id"] == value.native_id),
                "original native conversation identity differs")
        observations.append(value.model_dump())
        stopped = value.state != "running"
    return observations


class CandidateRecoveryReader(CandidateProposalReader):
    """Short current Product read authority never renews the original deadline."""

    async def read(self):
        operation = await self.observe()
        require(operation.get("operation_id") == self.operation_id and operation.get("action") == ACTION
                and operation.get("state") in {"accepted", "running", "blocked", "outcome_unknown"}
                and operation.get("qualified") is False and operation.get("normal_run_admitted") is False,
                "original unresolved candidate unavailable")
        selected = operation["selection"]
        require(selected.get("operation_id") == self.operation_id
                and selected.get("action") == selected.get("purpose") == ACTION
                and selected.get("qualified") is False, "original selection differs")
        CandidateSelection.model_validate(selected["selection"])
        CandidatePins.model_validate(selected["pins"])
        admitted, deadline = _timestamp(selected.get("admitted_at")), _timestamp(selected.get("deadline_at"))
        require(admitted is not None and deadline is not None and admitted < deadline, "original timing unavailable")
        configuration = await self.configuration(selected)

        async def current():
            require(await self.configuration(selected) == configuration, "current Product configuration changed")
            return await self.observe()

        authority = CandidateReviewAuthority(configuration["scope"], self.operation_id, current, operation, self.clock)
        intent = original_intent(operation)
        installed = await self.evidence.installation(selected)
        namespace = installed["namespace"]
        require(isinstance(namespace, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", namespace),
                "original provider namespace unavailable")
        pins = selected["pins"]
        path = f"/api/v1/namespaces/{namespace}/pods/{intent['executor_name']}"
        node_path = "/api/v1/nodes/" + pins["node_name"]
        receipts = []

        async def read(path, *, raw=False):
            await authority.revalidate()
            value = await self.evidence.read(path, raw=raw, maximum=MAX_LOG_BYTES if raw else 1024 * 1024)
            authority.assert_current()
            encoded = value if raw else json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
            require(isinstance(encoded, bytes), "original evidence unavailable")
            receipts.append({"path": path, "sha256": sha256(encoded).hexdigest(), "bytes": len(encoded),
                             "encoding": "raw" if raw else "canonical-json"})
            return value

        node = await read(node_path)
        admitted_node = validate_node(node, name=pins["node_name"], uid=pins["node_uid"])
        pod = await read(path)
        require(isinstance(pod, dict), "original provider Pod unavailable; absence is not remote-stop proof")
        self.validate(pod, intent, selected, installed, admitted_node)
        raw = await read(path + "/log", raw=True)
        observations = native_readbacks(raw, intent)
        after_node = await read(node_path)
        current_node = validate_node(after_node, name=pins["node_name"], uid=pins["node_uid"])
        require(current_node == admitted_node, "original node changed during recovery read")
        after = await read(path)
        self.validate(after, intent, selected, installed, current_node)
        require(after["metadata"]["uid"] == pod["metadata"]["uid"], "original Pod changed during recovery read")
        local = termination(after, "provider", pins["provider_image"])
        if local is not None:
            started, ended = _timestamp(local.get("startedAt")), _timestamp(local.get("finishedAt"))
            require(type(local.get("exitCode")) is int and started is not None and ended is not None
                    and admitted <= started <= ended <= self.clock(), "original termination timing differs")
            local = {"exit_code": local["exitCode"], "started_at": started.isoformat(), "finished_at": ended.isoformat()}
        require(await self.evidence.installation(selected) == installed, "installed target changed during recovery read")
        await authority.revalidate()
        # Observing the local child, including exit 0, never establishes that a
        # remote request had no effect. This command cannot settle native state.
        evidence = {"configuration": configuration, "operation_sha256": digest(operation),
                    "original_send": operation["readback_ref"], "installed_sha256": digest(installed),
                    "executor_uid": pod["metadata"]["uid"], "local_termination": local,
                    "retained_native_readbacks": observations, "reads": receipts}
        return {"schema": "transform-candidate-recovery-observation/v1", "operation_id": self.operation_id,
                "scope": self.scope, "state": operation["state"], "native_outcome": "outcome_unknown",
                "original_deadline_at": selected["deadline_at"], "observed_at": self.clock().isoformat(),
                "evidence": evidence, "evidence_sha256": digest(evidence), "qualified": False,
                "normal_run_admitted": False, "replacement_submit_allowed": False,
                "cleanup_performed": False, "state_changed": False, "live_acceptance": "not_evaluated"}

    @staticmethod
    def validate(pod, intent, selected, installed, node):
        require(isinstance(pod, dict) and isinstance(pod.get("metadata"), dict)
                and isinstance(pod["metadata"].get("uid"), str) and pod["metadata"]["uid"],
                "original Pod identity unavailable")
        require(pod["metadata"]["uid"] == installed["original_executor_uid"], "original Pod UID differs")
        deadline = pod.get("spec", {}).get("activeDeadlineSeconds")
        require(type(deadline) is int and 0 < deadline <= selected["selection"]["deadline_seconds"],
                "original Pod deadline differs")
        volumes = pod["spec"].get("volumes", [])
        require(isinstance(volumes, list) and len(volumes) == 2
                and isinstance(volumes[0].get("projected", {}).get("sources"), list),
                "original source projection differs")
        owner = sha256((":".join(intent[key] for key in ("tenant_id", "product_id", "project_id"))
                        + f":{intent['run_id']}:{intent['attempt_token']}").encode()).hexdigest()[:40]
        expected = pod_manifest(name=intent["executor_name"], namespace=installed["namespace"],
            labels={"adp.dev/transform-work": owner}, node_name=selected["pins"]["node_name"],
            image=selected["pins"]["provider_image"], container="provider",
            command=["python", "-m", "l5_services.adapters.transform.provider_runner"],
            sources=input_sources(intent["executor_name"], len(volumes[0]["projected"]["sources"])),
            deadline=deadline, environment=installed["provider_environment"])
        validate_pod(pod, expected, node=node)
