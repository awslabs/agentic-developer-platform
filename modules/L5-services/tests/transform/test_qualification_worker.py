"""Operator candidate source integrity and original-send durability."""

import asyncio
import base64
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.adapters.transform.qualification_candidate import ACTION, digest
from l5_services.adapters.transform.qualification_worker import OperatorQualificationWorker
from l5_services.api.bindings import _intent_hash
from l5_services.models import Binding, Configuration, ConfigurationVersion, Run
from l5_services.models.base import Base
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.workers.bindings import execute_setup_work
from test_qualification_candidate import case


@pytest.mark.parametrize("dispatch", ["queue", "direct"])
@pytest.mark.parametrize(("outcome", "runtime"), [
    (outcome, False) for outcome in ("completed", "uncertain", "deadline", "expired", "tampered_source", "revoked", "broker_denied")
] + [("completed", True), ("runtime_wrong_target", True), ("runtime_unpinned", True)])
async def test_candidate_keeps_original_send_and_never_creates_ready_or_normal_run(monkeypatch, tmp_path, outcome, dispatch, runtime):
    from hashlib import sha256

    _, _, selected = case()
    scope = selected["scope"]
    selected.update(
        action=ACTION,
        configuration_revision=2,
        configuration_hash="a" * 64,
        capture_limits={"max_files": 10, "max_bytes": 1024 * 1024},
        exclusions=[],
        provider_identity={
            "account_id": "123456789012",
            "role_arn": "arn:aws:iam::123456789012:role/selected",
            "region": "us-east-1",
        },
        admitted_at=(datetime.fromisoformat(selected["deadline_at"]) - timedelta(seconds=240)).isoformat(),
    )
    selected["transform_test_policy"] = {
        "test_policy_ref": selected["transform_settings"]["test_policy_ref"],
        "image_digest": "sha256:" + "c" * 64,
        "bundle_sha256": "d" * 64,
        "lock_sha256": "e" * 64,
        "oracle_version": "pytest-v1",
        "commands": [
            {"argv": ["pytest", "-q"], "cwd": ".", "environment": {}, "timeout_seconds": 30, "minimum_test_count": 1}
        ],
    }
    source = selected["selection"]["source_ref"]
    path = "src/app.py"
    contents = b"value = 1\n"
    candidate_contents = b"value = 2\n"
    if runtime:
        from test_runtime_oracle import runtime_case

        path = "package.json"
        base, candidate, target, policy, _ = runtime_case(path)
        source["record_id"] = "123456789"
        contents, candidate_contents = base[path], candidate[path]
        policy["runtime_upgrade"].update(source_ref=dict(source), source_revision=source["record_revision"])
        policy.update({key: selected["transform_test_policy"][key] for key in ("image_digest", "test_policy_ref")})
        selected["transform_test_policy"] = policy
        selected["transform_settings"].update(read_paths=[path], write_paths=[path], goal_defaults={
            "kind": "dependency_upgrade", "summary": "Upgrade Node", "target": target})
        if outcome == "runtime_wrong_target":
            candidate_contents = candidate_contents.replace(b">=24", b">=26")
        elif outcome == "runtime_unpinned":
            policy.pop("runtime_upgrade")
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as archive:
        info = zipfile.ZipInfo(path)
        info.external_attr = 0o100644 << 16
        archive.writestr(info, contents)
    archived = zipped.getvalue()
    file_manifest = json.dumps(
        {
            "source_ref": source,
            "exclusions": [],
            "files": [
                {
                    "source_ref": source,
                    "path": path,
                    "bytes": len(contents),
                    "sha256": sha256(contents).hexdigest(),
                }
            ],
        }
    ).encode()

    def reference(value, media_type):
        return {
            "artifact_id": "source-object",
            "version": "1",
            "sha256": sha256(value).hexdigest(),
            "bytes": len(value),
            "media_type": media_type,
        }

    snapshot = {
        "snapshot_id": "snapshot-a",
        "source_ref": source,
        "exclusions": [],
        "file_count": 1,
        "content": reference(archived, "application/zip"),
        "file_manifest": reference(file_manifest, "application/json"),
        "expires_at": selected["deadline_at"],
    }
    capture = {
        "snapshot": snapshot,
        "content_base64": base64.b64encode(archived).decode(),
        "manifest_base64": base64.b64encode(file_manifest).decode(),
    }
    if outcome == "tampered_source":
        capture["content_base64"] = base64.b64encode(b"wrong bytes").decode()
    setup = SetupIntent(
        tenant_id=scope["tenant_id"],
        operation_id="operation-a",
        product_id=scope["product_id"],
        project_id=scope["project_id"],
        service_id="transform",
        actor_id="owner-a",
        idempotency_key="operator-candidate-key",
        configuration_id="config-a",
        scope=scope,
        request=selected,
        binding_generation=1,
        authorization={"delegation_id": "grant-a", "delegation_revision": 1},
        intent_hash="",
    )
    setup.intent_hash = _intent_hash(setup)
    # Deadline cancellation can invalidate a connection. Like PostgreSQL, the
    # fixture must retain its schema and committed original send on reconnect.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'qualification.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as database:
        await database.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        session.add(
            Configuration(
                tenant_id=scope["tenant_id"],
                configuration_id="config-a",
                product_id=scope["product_id"],
                project_id=scope["project_id"],
                service_id="transform",
                relationship_revision="1",
                owner_id="owner-a",
                current_revision=2,
                handoff_state="linked",
            )
        )
        session.add(
            ConfigurationVersion(
                tenant_id=scope["tenant_id"],
                configuration_id="config-a",
                revision=2,
                settings={},
                inherited_fields=[],
                gaps=[],
                state="needs_input",
                hash="a" * 64,
            )
        )
        await session.flush()
        session.add(setup)
        await session.flush()
        session.add(
            BindingOperation(
                tenant_id=scope["tenant_id"],
                operation_id="operation-a",
                action=ACTION,
                state="accepted",
                revision=1,
                gaps=[],
                attempts=0,
                reconcile_checks=0,
            )
        )
        session.add(
            SetupWork(
                tenant_id=scope["tenant_id"],
                work_id="work-a",
                operation_id="operation-a",
                generation=1,
                due_at=datetime.now(UTC) - timedelta(seconds=1),
                fence=0,
                attempts=0,
                dispatch_attempt_limit=1,
            )
        )
        await session.commit()
    sends, reports = [], []
    native = {
        "executor_uid": "pod-a",
        "readback": {"native_id": "native-a", "state": "completed"},
        "candidate_files": {path: base64.b64encode(candidate_contents).decode()},
        "candidate_modes": {path: "100644"},
        "patch": "original-native-patch",
        "capability_trace": {"frames": []},
    }

    class Pods:
        provider_image = selected["pins"]["provider_image"]
        provider_endpoint = None
        api, namespace, node_name, node_uid = None, "provider", "node-a", "d" * 36

        async def launch_provider(self, **kwargs):
            async with sessions() as session:
                operation = await session.get(BindingOperation, (scope["tenant_id"], "operation-a"))
                assert operation.state == "outcome_unknown" and operation.attempts == 1
                assert operation.readback_ref["intent_sha256"] == digest(kwargs["intent"])
            sends.append(kwargs["intent"])
            if outcome == "uncertain":
                raise TimeoutError("lost native acknowledgment")

        async def completed_observation(self, **kwargs):
            if outcome == "deadline":
                await asyncio.Event().wait()
            return native

    monkeypatch.setattr(
        "l5_services.adapters.transform.pod_control.TransformPodControl", lambda *args, **kwargs: Pods()
    )

    async def verify_checks(*args, **kwargs):
        return {"tests_before": [{"status": "passed"}], "tests_after": [{"status": "passed"}]}

    monkeypatch.setattr("l5_services.adapters.transform.qualification_worker.verify_detached_checks", verify_checks)

    class Artifacts:
        async def put(self, **kwargs):
            reports.append(json.loads(kwargs["contents"]))
            return {"artifact_id": "retained-candidate", "version": "1"}

    def respond(request):
        if request.url.path.endswith("credential-session") and outcome == "broker_denied":
            return httpx.Response(403, json={"detail": "revoked"})
        if request.url.path.endswith("qualification-source"):
            return httpx.Response(200, json=capture)
        if request.url.path.endswith("qualification-authority"):
            return httpx.Response(
                403 if outcome == "revoked" else 200, json={"setup_verified": {"transform_candidate": selected}}
            )
        return httpx.Response(
            200,
            json={
                "operation_id": "operation-a",
                "attempt_id": "work-a",
                "delegation_revision": 1,
                "setup_verified": {"transform_candidate": selected, "authorization": setup.authorization},
                "provider_identity": selected["provider_identity"],
                "expires_at": selected["deadline_at"],
                "access_key_id": "fixture-access",
                "secret_access_key": "fixture-secret",
                "session_token": "fixture-token",
            },
        )

    try:
        async with httpx.AsyncClient(
            base_url="https://gateway.invalid", transport=httpx.MockTransport(respond)
        ) as transport:
            worker = OperatorQualificationWorker(
                sessions, transport, Pods(), SimpleNamespace(image=selected["pins"]["check_image"]), Artifacts()
            )
            envelope = {"schema_version": "1.0", "work_id": "work-a", "generation": 1}
            timing = {}
            if outcome in {"deadline", "expired"}:
                # Queue delay consumes the original allowance. Start the claim
                # at its final second after fixture setup, avoiding timing races.
                claim_now = datetime.fromisoformat(selected["deadline_at"]) + timedelta(seconds=-1 if outcome == "deadline" else 1)
                timing = {"now": claim_now, "clock": lambda: claim_now}
            if dispatch == "queue":
                result = await execute_setup_work(sessions, envelope, None, transform_qualification_execute=worker, **timing)
                assert result is (outcome == "completed")
                await execute_setup_work(sessions, envelope, None, transform_qualification_execute=worker, **timing)
            else:
                from l5_services.workers.transform_candidate_dispatch import dispatch_candidate, request_from_observation, validate_response

                request = request_from_observation({"operation_id": setup.operation_id, "action": ACTION,
                    "selection": selected, "qualified": False, "normal_run_admitted": False})
                service = SimpleNamespace(service_id="transform", sessions=sessions, binding_authorize=None,
                    clock=timing.get("clock", lambda: datetime.now(UTC)), transform_qualification_execute=worker)
                context = SimpleNamespace(get_remaining_time_in_millis=lambda: 300000)
                if outcome == "expired":
                    for _ in range(2):
                        with pytest.raises(ValueError, match="deadline"):
                            await dispatch_candidate(request, service, context)
                else:
                    result = validate_response(await dispatch_candidate(request, service, context), request)
                    assert (result["state"] == "succeeded") is (outcome == "completed")
                    assert await dispatch_candidate(request, service, context) == result
        assert len(sends) == (1 if outcome in {"completed", "uncertain", "deadline", "runtime_wrong_target"} else 0)
        assert len(reports) == (1 if outcome == "completed" else 0)
        async with sessions() as session:
            assert not (await session.scalars(select(Run))).all() and not (await session.scalars(select(Binding))).all()
            operation = await session.get(BindingOperation, (scope["tenant_id"], "operation-a"))
            assert (
                operation.state
                == {
                    "completed": "succeeded",
                    "uncertain": "outcome_unknown",
                    "deadline": "outcome_unknown",
                    "expired": "accepted" if dispatch == "direct" else "blocked",
                    "tampered_source": "blocked",
                    "revoked": "blocked",
                    "broker_denied": "blocked",
                    "runtime_wrong_target": "outcome_unknown",
                    "runtime_unpinned": "blocked",
                }[outcome]
            )
            if outcome == "deadline":
                work = await session.get(SetupWork, (scope["tenant_id"], "work-a"))
                assert work.blocked_at is not None and work.completed_at is None
                assert work.fence == 1 and operation.attempts == 1
                assert operation.readback_ref["intent_sha256"] == digest(sends[0])
        if reports:
            assert reports[0]["qualified"] is False and reports[0]["normal_run_admitted"] is False
            assert reports[0]["native_observation"] == native
            assert reports[0]["dependency_comparison"]["status"] == ("passed" if runtime else "not_applicable")
    finally:
        await engine.dispose()
