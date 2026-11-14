"""Independent candidate evidence review; no launch, publication or ready write.

All evidence readers below are read-only. The returned object is deliberately
not the catalog list accepted by normal admission. A reviewer must approve and
publish a separately selected record after inspecting the retained receipts.
"""

import base64
import io
import json
import stat
import zipfile
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import quote

from l5_services.adapters.transform.baseline import pinned_test_policy
from l5_services.adapters.transform.provenance import capture_original_patch, verify_original_patch
from l5_services.adapters.transform.provider_job import NDJSON_BINARY_SHA256, NDJSON_INTERFACE
from l5_services.adapters.transform.qualification import ProviderQualification
from l5_services.adapters.transform.qualification_candidate import ACTION, CandidatePins, CandidateSelection, digest
from l5_services.adapters.transform.qualification_exercise import verify_exercise
from l5_services.adapters.transform.runtime_oracle import compare_upgrade
from l5_services.adapters.transform.scope_oracle import check_write_scope
from l5_services.adapters.transform.verification import _receipt, _timestamp
from l5_services.source_manifest import _safe_path, _verify_artifact
from l5_services.workers.execution import AuthorityRevoked


def require(value, reason):
    if not value:
        raise ValueError("Transform candidate review: " + reason)


def target_scope(scope):
    """The catalog target has identity fields; Product authority retains every field."""
    fields = ("tenant_id", "product_id", "project_id")
    require(isinstance(scope, dict)
            and all(isinstance(scope.get(field), str) and scope[field] for field in fields),
            "Product scope identity missing")
    return {field: scope[field] for field in fields}


def source_files(manifest, snapshot, inventory_raw, archive_raw, selected):
    """Read the independent Product capture objects, not the report's file claims."""
    maximum, count = selected["capture_limits"]["max_bytes"], selected["capture_limits"]["max_files"]
    require(type(maximum) is int and 0 < maximum <= 32 * 1024 * 1024
            and type(count) is int and 0 < count <= 10000, "source bounds differ")
    source = selected["selection"]["source_ref"]
    require(manifest.get("scope") == selected["scope"] and manifest.get("run_id") == selected["operation_id"]
            and manifest.get("sources") == [source] and snapshot.get("source_ref") == source
            and manifest.get("source_snapshot_ids") == [snapshot.get("snapshot_id")]
            and manifest.get("archive") == snapshot.get("content")
            and manifest.get("exclusions") == snapshot.get("exclusions") == selected["exclusions"],
            "Product capture identity differs")
    _verify_artifact(inventory_raw, snapshot["file_manifest"], 32 * 1024 * 1024)
    _verify_artifact(archive_raw, snapshot["content"], maximum)
    inventory = json.loads(inventory_raw)
    pinned = {_safe_path(item["path"]): item for item in manifest["files"]}
    require(inventory.get("source_ref") == source and inventory.get("exclusions") == selected["exclusions"]
            and 0 < len(pinned) == len(manifest["files"]) == len(inventory["files"]) == snapshot["file_count"] <= count
            and len({item["path"] for item in inventory["files"]}) == len(pinned)
            and all(item.get("source_ref") == source for item in manifest["files"])
            and all(pinned.get(item["path"], {}).get(key) == item[key]
                    for item in inventory["files"] for key in ("sha256", "bytes")), "source inventory differs")
    result = {}
    with zipfile.ZipFile(io.BytesIO(archive_raw)) as archive:
        require(len(archive.infolist()) <= count * 2 + 32, "archive entry bound exceeded")
        for item in archive.infolist():
            path = _safe_path(item.filename.removesuffix("/") if item.is_dir() else item.filename)
            require(stat.S_IFMT(item.external_attr >> 16) in {0, stat.S_IFREG, stat.S_IFDIR}, "source contains a link")
            if item.is_dir():
                continue
            require(path in pinned and path not in result and item.file_size <= maximum, "archive coverage differs")
            with archive.open(item) as stream:
                content = stream.read(pinned[path]["bytes"] + 1)
            mode = "100755" if item.external_attr >> 16 & 0o111 else "100644"
            _verify_artifact(content, pinned[path], maximum)
            require(len(content) == item.file_size and mode == pinned[path]["mode"], "source mode or size differs")
            result[path] = content
    require(result.keys() == pinned.keys() and sum(map(len, result.values())) <= maximum, "source coverage differs")
    return result


class CandidateReviewAuthority:
    """Short-lived Product read authority; contains no provider credentials/lease."""

    def __init__(self, scope, operation_id, observe, original, clock):
        self.scope, self.source_request = scope, {"operation_id": operation_id}
        self.observe, self.original, self.clock = observe, original, clock
        self.expires_at = clock() + timedelta(minutes=5)

    def assert_current(self):
        if self.clock() >= self.expires_at:
            raise AuthorityRevoked("Transform candidate review authority expired")

    async def revalidate(self):
        self.assert_current()
        require(await self.observe() == self.original, "current Product operation changed")
        self.assert_current()


class CandidateProposalReader:
    def __init__(self, client, evidence, scope, operation_id, *, clock=None):
        self.client, self.evidence, self.scope, self.operation_id = client, evidence, scope, operation_id
        self.clock = clock or (lambda: datetime.now(UTC))
        require(set(scope) == {"tenant_id", "product_id", "project_id"}
                and all(isinstance(item, str) and item for item in (*scope.values(), operation_id)), "scope missing")
        self.path = (f"/v1/products/{quote(scope['product_id'], safe='')}/projects/"
                     f"{quote(scope['project_id'], safe='')}/services/transform/operator-qualification/"
                     + quote(operation_id, safe=""))

    async def product_read(self, path):
        async with self.client.stream("GET", path, follow_redirects=False) as response:
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                require(len(raw) <= 1024 * 1024, "Product response exceeds bound")
        return json.loads(raw)

    async def observe(self):
        return await self.product_read(self.path)

    async def configuration(self, selected):
        configured = await self.product_read(self.path.rsplit("/operator-qualification/", 1)[0] + "/configuration")
        scope = configured.get("scope")
        require(target_scope(scope) == self.scope
                and all(isinstance(scope.get(field), str) and scope[field]
                        for field in ("owner_id", "visibility", "relationship_revision"))
                and selected.get("scope") == scope
                and configured.get("revision") == selected.get("configuration_revision") == selected["selection"]["configuration_revision"]
                and isinstance(configured.get("hash"), str) and configured["hash"]
                and configured["hash"] == selected.get("configuration_hash"),
                "original candidate configuration differs")
        return {"scope": scope, "revision": configured["revision"], "hash": configured["hash"]}

    async def read(self):
        operation = await self.observe()
        require(operation.get("operation_id") == self.operation_id and operation.get("action") == ACTION
                and operation.get("state") == "succeeded" and operation.get("qualified") is False
                and operation.get("normal_run_admitted") is False, "original candidate has not succeeded")
        selected = operation["selection"]
        require(selected.get("operation_id") == self.operation_id
                and selected.get("purpose") == selected.get("action") == ACTION
                and selected.get("qualified") is False, "original candidate selection differs")
        CandidateSelection.model_validate(selected["selection"])
        pins = CandidatePins.model_validate(selected["pins"]).model_dump()
        configuration = await self.configuration(selected)
        scope = configuration["scope"]

        async def observe_current():
            require(await self.configuration(selected) == configuration, "current Product configuration changed")
            return await self.observe()

        authority = CandidateReviewAuthority(scope, self.operation_id, observe_current, operation, self.clock)
        installed = await self.evidence.installed(selected=selected)
        require(operation.get("installed_candidate_sha256") == digest(installed["candidate"])
                and operation.get("installed_candidate_ref_sha256") == installed["candidate_reference_sha256"],
                "current owner API candidate binding differs")
        reference = operation["readback_ref"]
        require(reference.get("terminal_observed") is True and reference.get("qualified") is False
                and reference.get("native_id") and reference.get("executor_uid"), "native terminal proof missing")
        report = json.loads(await self.evidence.artifact(reference["artifact"], authority))
        require(report.get("schema") == "transform-native-candidate-observation/v1"
                and report.get("qualified") is False and report.get("normal_run_admitted") is False
                and report.get("selection") == selected and report.get("scope") == scope
                and report.get("operation_id") == self.operation_id, "retained report selection differs")
        observed_at = _timestamp(report.get("observed_at"))
        admitted_at, deadline = _timestamp(selected.get("admitted_at")), _timestamp(selected.get("deadline_at"))
        require(all(value is not None for value in (observed_at, admitted_at, deadline))
                and admitted_at <= observed_at <= deadline and observed_at <= self.clock(), "candidate timing differs")
        manifest, snapshot = report["manifest"], report["source_snapshot"]
        inventory = await self.evidence.source_artifact(snapshot["file_manifest"], authority)
        archived = await self.evidence.source_artifact(snapshot["content"], authority)
        files = source_files(manifest, snapshot, inventory, archived, selected)
        require(report.get("source_files") == {key: base64.b64encode(value).decode() for key, value in files.items()},
                "report source differs from independent Product capture")
        settings = selected["transform_settings"]
        policy, _ = pinned_test_policy(selected)
        require(policy["image_digest"] == pins["check_image"].split("@", 1)[1], "check image differs")
        intent = {"executor_name": "tf-" + digest([self.operation_id, selected])[:40], **self.scope,
                  "run_id": self.operation_id, "attempt_token": digest([self.operation_id, "original-native-candidate"]),
                  "input_hash": digest(manifest), "image_digest": pins["provider_image"].split("@", 1)[1],
                  "binary_sha256": NDJSON_BINARY_SHA256,
                  "definition_revision": settings["definition_ref"]["record_revision"],
                  "executor_binding_ref": settings["executor_binding_ref"]}
        require(reference["executor_name"] == intent["executor_name"], "executor identity differs")
        checkpoint = await self.evidence.checkpoint(intent["executor_name"], authority)
        native, cleanup, terminal = checkpoint["observation"], checkpoint["cleanup"], checkpoint["termination"]
        owner = sha256((":".join(self.scope[key] for key in ("tenant_id", "product_id", "project_id"))
                        + f":{self.operation_id}:{intent['attempt_token']}").encode()).hexdigest()[:40]
        require(native == report["native_observation"] and all(native.get(key) == value for key, value in intent.items())
                and native.get("executor_uid") == reference["executor_uid"] == cleanup.get("uid")
                and cleanup.get("name") == intent["executor_name"]
                and cleanup.get("labels") == {"adp.dev/transform-work": owner}
                and type(terminal.get("exitCode")) is int and terminal["exitCode"] == 0
                and native["readback"] == {"native_id": reference["native_id"], "state": "completed",
                    "attempt_token": intent["attempt_token"], "input_hash": intent["input_hash"]},
                "original provider checkpoint differs")
        started, ended = _timestamp(terminal.get("startedAt")), _timestamp(terminal.get("finishedAt"))
        require(started is not None and ended is not None and admitted_at <= started <= ended <= observed_at,
                "provider termination timing differs")
        controls = verify_exercise(native, native_id=reference["native_id"], agent_minutes=selected["selection"]["agent_minutes"])
        candidate = {path: base64.b64decode(value, validate=True) for path, value in native["candidate_files"].items()}
        modes = {item["path"]: item["mode"] for item in manifest["files"]}
        compared = check_write_scope(files, candidate, base_modes=modes, candidate_modes=native["candidate_modes"],
                                    write_paths=settings["write_paths"], excluded_paths=settings["excluded_paths"])
        require(compared == report["scope_verdict"] and compared["scope_status"] == "passed"
                and compared["changed_files"], "source scope or effective change differs")
        patch = await self.evidence.artifact(checkpoint["original_patch"], authority)
        require(patch == base64.b64decode(native["patch"], validate=True), "original patch differs")
        provider_pins = {"interface": NDJSON_INTERFACE, "cli_version": "3.19.0", "binary_sha256": NDJSON_BINARY_SHA256,
                         "image_digest": intent["image_digest"], "definition_revision": intent["definition_revision"]}
        original = capture_original_patch(patch, {**intent, "native_id": reference["native_id"],
                                          "executor_uid": reference["executor_uid"]}, provider_pins, manifest)
        applied = verify_original_patch(files, compared["candidate_tree"], original, modes)
        require(applied == {key: compared[key] for key in ("base_tree", "candidate_tree", "changed_files")},
                "patch source trees differ")
        goal = settings["goal_defaults"]
        dependency = {"status": "not_applicable"}
        if goal["kind"] == "dependency_upgrade":
            dependency = {"status": "passed", **compare_upgrade(files, candidate, goal["target"], selected, manifest["sources"])}
        require(report["dependency_comparison"] == dependency, "runtime/dependency comparison differs")
        checks = await self.checks(report, policy, files, modes, candidate, native["candidate_modes"],
                                   applied, started, ended, authority)
        await authority.revalidate()
        require(await self.evidence.installed(selected=selected) == installed, "installed target changed during review")
        authority.assert_current()
        evidence = {"operation_sha256": digest(operation), "configuration": configuration,
                    "report_sha256": reference["artifact"]["sha256"],
                    "provider_checkpoint_sha256": digest(checkpoint), "installed_sha256": digest(installed),
                    "checks": checks, "source_trees": applied, "capabilities": controls,
                    "reads": self.evidence.receipts}
        evidence_hash = digest(evidence)
        supported = {"status": "supported", "reason": "Independently read original candidate evidence; review required",
                     "receipt_sha256": evidence_hash}
        qualification = ProviderQualification(schema_version="1.0", **provider_pins,
            region_qualification="qualified", executor_qualification="qualified", tool_isolation=supported,
            submit=supported, read=supported, resume=supported,
            cancel={"status": "unsupported", "reason": "Remote cancellation was not exercised"})
        expiry = min(_timestamp(installed["candidate"]["expires_at"]), self.clock() + timedelta(hours=24))
        return {"schema": "transform-candidate-catalog-proposal/v1", "qualified": False,
                "normal_run_admitted": False, "publication_required": True, "review_required": True,
                "scope": self.scope, "operation_id": self.operation_id, "evidence": evidence,
                "evidence_sha256": evidence_hash, "observed_at": self.clock().isoformat(),
                "catalog_record_proposal": {"scope": self.scope, "expires_at": expiry.isoformat(),
                    "executor_binding_ref": settings["executor_binding_ref"], "definition_ref": settings["definition_ref"],
                    "provider_identity": selected["provider_identity"], "transform_test_policy": policy,
                    "transform_qualification": qualification.model_dump()},
                "live_acceptance": "not_evaluated"}

    async def checks(self, report, policy, files, modes, candidate, candidate_modes, trees, started, ended, authority):
        require(report["baseline"]["tests_before"] == report["checks"]["tests_before"]
                and report["checks"]["source_trees"] == trees, "baseline or check trees differ")
        owner = sha256(json.dumps([authority.scope, self.operation_id], sort_keys=True).encode()).hexdigest()[:40]
        receipts = []
        evidence = self.evidence

        class Logs:
            async def read_log(self, *, reference, authority):
                return await evidence.artifact({**reference, "tenant_id": authority.scope["tenant_id"],
                                               "project_id": authority.scope["project_id"]}, authority)

        for stage, source, source_modes, tree in (("before", files, modes, trees["base_tree"]),
                                                 ("after", candidate, candidate_modes, trees["candidate_tree"])):
            entries = report["checks"]["tests_" + stage]
            require(len(entries) == len(policy["commands"]), "check coverage differs")
            for entry, command in zip(entries, policy["commands"]):
                payload = {"stage": stage, "source_tree": tree, "command": command, "file_modes": source_modes,
                           "files": {path: base64.b64encode(value).decode() for path, value in source.items()},
                           **{key: policy[key] for key in ("image_digest", "bundle_sha256", "oracle_version", "lock_sha256")}}
                identity = sha256((owner + json.dumps(payload, sort_keys=True, separators=(",", ":"))).encode()).hexdigest()
                name = "tf-check-" + identity[:40]
                checkpoint = await evidence.checkpoint(name, authority)
                receipt, cleanup = checkpoint["receipt"], checkpoint["cleanup"]
                require(checkpoint.get("input_sha256") == identity and receipt == entry.get("receipt")
                        and receipt.get("executor_uid") and receipt["executor_uid"] == cleanup.get("uid")
                        and cleanup.get("name") == name and cleanup.get("labels") == {"adp.dev/transform-check": owner},
                        "independent check identity differs")
                verified = await _receipt(stage, tree, command, policy, receipt, Logs(), authority)
                require(verified == entry and verified["status"] == "passed", "detached check did not pass")
                require((_timestamp(receipt["ended_at"]) <= started if stage == "before"
                         else _timestamp(receipt["started_at"]) >= ended), "checks are not ordered around original provider")
                receipts.append({"stage": stage, "checkpoint_sha256": digest(checkpoint)})
        return receipts
