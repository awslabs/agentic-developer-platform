"""One bounded original operator candidate; never creates normal run/ready rows."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace


from l5_services.adapters.transform.authority import TransformWorkAuthority
from l5_services.adapters.transform.baseline import pinned_test_policy
from l5_services.adapters.transform.provider_job import NDJSON_BINARY_SHA256
from l5_services.adapters.transform.qualification_candidate import ACTION, candidate_job, digest
from l5_services.adapters.transform.source import ProductSealedSource
from l5_services.adapters.transform.verification import DetachedCheckPending, verify_detached_checks
from l5_services.models.setup import BindingOperation, SetupWork
from l5_services.source_manifest import _SECRET_PATTERNS, materialize_inputs
from l5_services.workers.execution import AuthorityRevoked


class CapturedCandidateSource:
    """Exact source response from the fenced Product capture route."""

    def __init__(self, captured, scope, request):
        self.captured, self.scope, self.request = captured, scope, request

    def check(self, product_id, project_id, snapshot_id, request):
        if (product_id, project_id, snapshot_id) != (
            self.scope["product_id"],
            self.scope["project_id"],
            self.captured["snapshot"]["snapshot_id"],
        ) or request != self.request:
            raise AuthorityRevoked("Transform candidate source scope differs")

    async def read_source(self, *args):
        self.check(*args)
        return self.captured["snapshot"]

    async def read_source_manifest(self, *args):
        self.check(*args)
        return base64.b64decode(self.captured["manifest_base64"], validate=True)

    async def stream_source(self, *args):
        self.check(*args)
        yield base64.b64decode(self.captured["content_base64"], validate=True)


class OperatorQualificationWorker:
    def __init__(self, sessions, transport, pods, checks, artifacts):
        self.sessions, self.transport = sessions, transport
        self.pods, self.checks, self.artifacts = pods, checks, artifacts

    async def __call__(self, setup, claim):
        selected = setup.request
        if setup.service_id != "transform" or selected.get("action") != ACTION:
            raise AuthorityRevoked("Transform candidate setup identity differs")
        request = {
            "delegation_id": setup.authorization["delegation_id"],
            "delegation_revision": setup.authorization["delegation_revision"],
            "operation_id": setup.operation_id,
            "attempt_id": claim.work_id,
            "lease_owner": claim.owner,
            "lease_fence": claim.fence,
            "connection_ref": {**selected["transform_settings"]["connection_ref"], "record_type": "credential"},
        }
        source_request = {key: value for key, value in request.items() if key != "connection_ref"}
        expiry = datetime.fromisoformat(selected["deadline_at"])
        pins = selected["pins"]
        if (self.pods.provider_image, self.checks.image, self.pods.node_name, self.pods.node_uid) != (
            pins["provider_image"],
            pins["check_image"],
            pins["node_name"],
            pins["node_uid"],
        ):
            raise AuthorityRevoked("Transform candidate installation differs from operator pins")

        async def current():
            response = await self.transport.post("/internal/v1/l5/credential-session", json=request)
            response.raise_for_status()
            result = response.json()
            verified = result.get("setup_verified", {})
            if (
                result.get("operation_id") != setup.operation_id
                or result.get("attempt_id") != claim.work_id
                or result.get("delegation_revision") != setup.authorization["delegation_revision"]
                or verified.get("transform_candidate") != selected
                or verified.get("authorization") != setup.authorization
                or any(
                    result.get("provider_identity", {}).get(key) != selected["provider_identity"][key]
                    for key in ("account_id", "role_arn", "region")
                )
            ):
                raise AuthorityRevoked("Transform candidate broker scope differs")
            until = datetime.fromisoformat(result["expires_at"])
            if until.tzinfo is None or not datetime.now(UTC) < until <= expiry:
                raise AuthorityRevoked("Transform candidate broker deadline differs")
            return TransformWorkAuthority(
                scope=setup.scope,
                source_request=source_request,
                capture_limits=selected["capture_limits"],
                credentials={key: result[key] for key in ("access_key_id", "secret_access_key", "session_token")},
                identity=selected["provider_identity"],
                expires_at=until,
                clock=lambda: datetime.now(UTC),
                provider_deadline_seconds=selected["selection"]["deadline_seconds"],
            )

        async def revalidate():
            response = await self.transport.post("/internal/v1/l5/transform/qualification-authority", json=request)
            response.raise_for_status()
            result = response.json()
            if result.get("setup_verified", {}).get("transform_candidate") != selected:
                raise AuthorityRevoked("Transform candidate authority changed")

        authority = await current()
        response = await self.transport.post("/internal/v1/l5/transform/qualification-source", json=request)
        response.raise_for_status()
        captured = response.json()
        cached = CapturedCandidateSource(captured, setup.scope, source_request)
        source = ProductSealedSource(cached)
        # Reuse the ordinary snapshot integrity/secret/mode verification as a pure
        # materializer. This value is not persisted or admitted as a Product Run.
        context = SimpleNamespace(
            service_id="transform",
            run_id=setup.operation_id,
            product_id=setup.product_id,
            project_id=setup.project_id,
            configuration_revision=selected["configuration_revision"],
            binding_generation=setup.binding_generation,
            input={"sources": [selected["selection"]["source_ref"]]},
            capture_limits=selected["capture_limits"],
            admission={
                "scope": setup.scope,
                "source_snapshots": [captured["snapshot"]],
                "exclusions": selected["exclusions"],
                "delegation_id": setup.authorization["delegation_id"],
                "delegation_version": setup.authorization["delegation_revision"],
                "configuration_hash": selected["configuration_hash"],
                "profile_ref": None,
                "adapter_revision": "operator-candidate-v1",
            },
        )
        started = expiry - timedelta(seconds=selected["selection"]["deadline_seconds"])
        manifest, _ = await materialize_inputs(context, claim, cached, now=started)
        files = await source.read_sealed_source(manifest=manifest, authority=authority)
        if any(pattern.search(content) for content in files.values() for pattern in _SECRET_PATTERNS):
            raise AuthorityRevoked("Transform candidate source contains secret material")
        policy, _ = pinned_test_policy(
            {
                "transform_settings": selected["transform_settings"],
                "transform_test_policy": selected["transform_test_policy"],
            }
        )
        goal = selected["transform_settings"]["goal_defaults"]
        if goal["kind"] == "dependency_upgrade" and goal["target"]["kind"] == "runtime":
            from l5_services.adapters.transform.runtime_oracle import validate_runtime_source

            validate_runtime_source(files, goal["target"], policy, manifest["sources"])
        modes = {entry["path"]: entry["mode"] for entry in manifest["files"]}
        checks = self.checks
        artifacts = self.artifacts

        class Detached:
            nonblocking = True

            async def run_check(self, **kwargs):
                await revalidate()
                return await checks.run_check(policy=policy, **kwargs)

            async def read_log(self, **kwargs):
                await revalidate()
                return await artifacts.read(
                    reference={"tenant_id": setup.tenant_id, "project_id": setup.project_id, **kwargs["reference"]},
                    authority=kwargs["authority"],
                )

        async def verified_checks(candidate=None, candidate_modes=None):
            while True:
                authority.assert_current()
                try:
                    return await verify_detached_checks(
                        Detached(),
                        policy,
                        files,
                        candidate,
                        authority,
                        base_modes=modes,
                        candidate_modes=candidate_modes,
                    )
                except DetachedCheckPending:
                    await asyncio.sleep(1)

        baseline = await verified_checks()
        if not baseline["tests_before"] or any(check["status"] != "passed" for check in baseline["tests_before"]):
            raise AuthorityRevoked("Transform candidate baseline did not pass")
        settings = selected["transform_settings"]
        intent = {
            "executor_name": "tf-" + digest([setup.operation_id, selected])[:40],
            **{field: setup.scope[field] for field in ("tenant_id", "product_id", "project_id")},
            "run_id": setup.operation_id,
            "attempt_token": digest([setup.operation_id, "original-native-candidate"]),
            "input_hash": digest(manifest),
            "image_digest": pins["provider_image"].split("@", 1)[1],
            "binary_sha256": NDJSON_BINARY_SHA256,
            "definition_revision": settings["definition_ref"]["record_revision"],
            "goal": settings["goal_defaults"],
            **{
                key: settings[key]
                for key in ("executor_binding_ref", "definition_ref", "read_paths", "write_paths", "excluded_paths")
            },
        }
        intent["provider_job"] = candidate_job(intent, manifest, selected)
        authority = await current()
        # Reuse the same Pod controller and isolation shape. The provider can
        # receive only the scoped AWS session; checks never receive credentials.
        from l5_services.adapters.transform.pod_control import TransformPodControl

        pods = TransformPodControl(
            self.pods.api,
            namespace=self.pods.namespace,
            node_name=self.pods.node_name,
            node_uid=self.pods.node_uid,
            source=source,
            artifacts=artifacts,
            provider_image=self.pods.provider_image,
            provider_endpoint=self.pods.provider_endpoint,
        )
        await revalidate()
        async with self.sessions() as session:
            operation = await session.get(
                BindingOperation, (setup.tenant_id, setup.operation_id), with_for_update=True, populate_existing=True
            )
            work = await session.get(SetupWork, (setup.tenant_id, claim.work_id), populate_existing=True)
            self._fence(work, claim)
            original_send = operation.state == "accepted" and operation.attempts == 0
            if original_send:
                operation.state, operation.attempts = "outcome_unknown", 1
                operation.readback_ref = {
                    "schema": "transform-candidate-send/v1",
                    "intent_sha256": digest(intent),
                    "manifest_sha256": digest(manifest),
                    "executor_name": intent["executor_name"],
                    "qualified": False,
                }
                operation.revision += 1
                await session.commit()
            elif not operation.readback_ref or operation.readback_ref.get("intent_sha256") != digest(intent):
                raise AuthorityRevoked("Transform original candidate identity changed")
        await revalidate()
        if original_send:
            await pods.launch_provider(intent=intent, manifest=manifest, authority=authority)
        else:
            observed = await pods.read_provider(intent=intent, authority=authority)
            if observed is None:
                raise AuthorityRevoked("Transform original submit outcome is unknown; replacement denied")
        observation = None
        while datetime.now(UTC) < authority.expires_at:
            await revalidate()
            observation = await pods.completed_observation(intent=intent, authority=authority)
            if observation is not None:
                break
            observed = await pods.read_provider(intent=intent, authority=authority)
            if observed and (observed.get("readback") or {}).get("state") in {"failed", "stopped"}:
                raise AuthorityRevoked("Transform native candidate did not complete")
            await asyncio.sleep(1)
        if observation is None:
            raise AuthorityRevoked("Transform candidate deadline exhausted; reconcile original native identity")
        candidate = {
            path: base64.b64decode(value, validate=True) for path, value in observation["candidate_files"].items()
        }
        from l5_services.adapters.transform.scope_oracle import check_write_scope

        # Preserve the independently derived scope verdict beside native output.
        scope_result = check_write_scope(
            files,
            candidate,
            base_modes=modes,
            candidate_modes=observation["candidate_modes"],
            write_paths=settings["write_paths"],
            excluded_paths=settings["excluded_paths"],
        )
        dependency_comparison = {"status": "not_applicable"}
        if goal["kind"] == "dependency_upgrade":
            from l5_services.adapters.transform.runtime_oracle import compare_upgrade

            dependency_comparison = {"status": "passed", **compare_upgrade(
                files, candidate, goal["target"], selected, manifest["sources"])}
        checks_result = await verified_checks(candidate, observation["candidate_modes"])
        report = {
            "schema": "transform-native-candidate-observation/v1",
            "qualified": False,
            "normal_run_admitted": False,
            "scope": setup.scope,
            "operation_id": setup.operation_id,
            "selection": selected,
            "manifest": manifest,
            "baseline": baseline,
            "checks": checks_result,
            "scope_verdict": scope_result,
            "dependency_comparison": dependency_comparison,
            "native_observation": observation,
            "source_files": {path: base64.b64encode(content).decode() for path, content in files.items()},
            "source_snapshot": captured["snapshot"],
            "observed_at": datetime.now(UTC).isoformat(),
        }
        reference = await artifacts.put(
            tenant_id=setup.tenant_id,
            project_id=setup.project_id,
            run_id=setup.operation_id,
            name="operator-native-candidate",
            contents=json.dumps(report, sort_keys=True).encode(),
            media_type="application/json",
            authority=authority,
        )
        async with self.sessions() as session:
            operation = await session.get(
                BindingOperation, (setup.tenant_id, setup.operation_id), with_for_update=True, populate_existing=True
            )
            work = await session.get(SetupWork, (setup.tenant_id, claim.work_id), populate_existing=True)
            self._fence(work, claim)
            operation.readback_ref = {
                "artifact": reference,
                "qualified": False,
                "terminal_observed": True,
                "native_id": observation["readback"]["native_id"],
                "executor_name": intent["executor_name"],
                "executor_uid": observation["executor_uid"],
            }
            operation.state, operation.gaps = "succeeded", ["independent_native_qualification_review_required"]
            operation.revision += 1
            work.completed_at = datetime.now(UTC)
            await session.commit()

    @staticmethod
    def _fence(work, claim):
        if (
            work is None
            or work.completed_at is not None
            or work.blocked_at is not None
            or work.fence != claim.fence
            or work.lease_owner != claim.owner
            or work.generation != claim.generation
            or work.lease_until is None
            or work.lease_until.replace(tzinfo=work.lease_until.tzinfo or UTC) <= datetime.now(UTC)
        ):
            raise AuthorityRevoked("Transform candidate work lease changed")
