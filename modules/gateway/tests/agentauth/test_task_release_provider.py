import base64
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime

import httpx
import pytest

from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_release_provider import dispatch_github_release, inspect_github_release
from src.orchestration.delivery_contract import DeliveryContract
from src.orchestration.review_cycle import CycleBlockedError
from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT

SOURCE_SHA = "a" * 40
DISPATCH_SHA = "b" * 40
REPOSITORY = {
    "binding": {
        "provider": "github",
        "repository_id": "123",
        "repository": "example/release",
        "base_branch": "main",
        "connection_id": "installation:42",
        "source_revision": SOURCE_SHA,
    }
}
RELEASE = {
    "pipeline": {"purpose": "deployment", "workflow_id": "release.yml", "environment_id": "staging", "deployment_environment": "staging"},
    "configuration": {
        "sources": [{"record_type": "repository_commit", "record_id": "123", "record_revision": SOURCE_SHA}],
        "critical_suites": [{"record_id": "integration"}],
    },
}


@pytest.mark.asyncio
async def test_journaled_run_remains_visible_after_default_branch_advances(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml@main",
        "status": "in_progress",
        "conclusion": None,
    }
    client, _ = fixture(runs=[run])
    async with client:
        before = await inspect(monkeypatch, client, correlation="task-123")
    journal = {
        "binding": {key: before[key] for key in ("source_revision", "workflow_path", "workflow_blob", "dispatch_revision")},
        "observed": {"run_id": 456, "run_attempt": 1},
    }
    client, requested = fixture(runs=[], current_run=run, branch_revision="c" * 40, dispatch="changed default branch workflow")
    async with client:
        with pytest.raises(OperationRefusedError, match="definition changed"):
            await inspect(monkeypatch, client, correlation="task-123", journal=journal)
    client, requested = fixture(runs=[], current_run=run, branch_revision="c" * 40)
    async with client:
        after = await inspect(monkeypatch, client, correlation="task-123", journal=journal)
    assert after["observed_run"]["run_id"] == 456
    assert after["dispatch_revision"] == DISPATCH_SHA
    assert not any(request.url.path.endswith("/branches/main") or request.url.path.endswith("/actions/runs") for request in requested)
    client, _ = fixture(current_run=run | {"run_attempt": 2}, branch_revision="c" * 40)
    async with client:
        with pytest.raises(OperationRefusedError, match="run identity changed"):
            await inspect(monkeypatch, client, correlation="task-123", journal=journal)


def fixture(
    *,
    workflow_id=77,
    workflow_path=".github/workflows/release.yml",
    source=None,
    dispatch=None,
    environment="staging",
    runs=None,
    context=None,
    jobs=None,
    delivery=None,
    dispatch_status=204,
    log_archive=None,
    current_run=None,
    branch_revision=DISPATCH_SHA,
):
    source = source or (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      environment:\n        default: staging\n"
    )
    dispatch = dispatch or source
    requested = []
    archive = io.BytesIO()
    if context is not None:
        with zipfile.ZipFile(archive, mode="w") as bundle:
            bundle.writestr("deployment-context.json", json.dumps(context))
    archive_bytes = archive.getvalue()
    delivery_archive = io.BytesIO()
    if delivery is not None:
        with zipfile.ZipFile(delivery_archive, mode="w") as bundle:
            bundle.writestr("delivery.json", json.dumps(delivery))
    delivery_bytes = delivery_archive.getvalue()
    artifacts = []
    if context is not None:
        artifacts.append(
            {
                "id": 88,
                "name": "adp-deployment-context-release.yml-1",
                "expired": False,
                "size_in_bytes": len(archive_bytes),
                "digest": "sha256:" + hashlib.sha256(archive_bytes).hexdigest(),
            }
        )
    if delivery is not None:
        artifacts.append(
            {
                "id": 89,
                "name": "delivery-evidence-1",
                "expired": False,
                "size_in_bytes": len(delivery_bytes),
                "digest": "sha256:" + hashlib.sha256(delivery_bytes).hexdigest(),
            }
        )

    def respond(request):
        requested.append(request)
        path = request.url.path
        if path.endswith("/actions/workflows/release.yml/dispatches"):
            return httpx.Response(dispatch_status)
        if path.endswith("/actions/workflows/release.yml") or path.endswith("/actions/workflows/77"):
            return httpx.Response(200, json={"id": workflow_id, "path": workflow_path, "state": "active"})
        if path == "/repos/example/release":
            return httpx.Response(200, json={"id": 123, "default_branch": "main"})
        if path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"sha": branch_revision}})
        if path.endswith("/contents/.github/workflows/release.yml"):
            content = source if request.url.params["ref"] == SOURCE_SHA else dispatch
            raw = content.encode()
            digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False).hexdigest()
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "size": len(raw), "sha": digest, "content": base64.b64encode(raw).decode()}
            )
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": runs or []})
        if path.endswith("/actions/runs/456/logs"):
            return httpx.Response(200, content=log_archive) if log_archive is not None else httpx.Response(404)
        if path.endswith("/actions/runs/456"):
            return httpx.Response(200, json=current_run or (runs or [{}])[0])
        if path.endswith("/actions/runs/456/artifacts"):
            return httpx.Response(200, json={"artifacts": artifacts})
        if path.endswith("/actions/runs/456/jobs"):
            return httpx.Response(200, json={"jobs": jobs or []})
        if path.endswith("/actions/artifacts/88/zip"):
            return httpx.Response(200, content=archive_bytes)
        if path.endswith("/actions/artifacts/89/zip"):
            return httpx.Response(200, content=delivery_bytes)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(respond)), requested


@pytest.mark.asyncio
async def test_failed_release_returns_bounded_redacted_diagnostics_from_correlated_run(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml@main",
        "status": "completed",
        "conclusion": "failure",
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("failed-job.txt", "before\n##[error] token=private-value\n" + "last\n" * 3000)
    selected = RELEASE | {"configuration": RELEASE["configuration"] | {"allow_repair": True, "max_repair_attempts": 1}}
    client, requested = fixture(runs=[run], log_archive=archive.getvalue())
    async with client:
        result = await inspect(monkeypatch, client, release=selected, correlation="task-123")
    diagnostics = result["observed_run"]["diagnostics"]
    assert diagnostics["status"] == "observed"
    assert diagnostics["truncated"] is True
    assert "##[error]" in diagnostics["excerpt"]
    assert "[REDACTED]" in diagnostics["excerpt"]
    assert "private-value" not in diagnostics["excerpt"]
    assert len(diagnostics["excerpt"].encode()) <= 8192
    assert any(request.url.path.endswith("/actions/runs/456/logs") for request in requested)
    assert result["observed_run"]["verification"] == "unverified"
    assert result["observed_run"]["repair_policy"] == {"allowed": True, "max_attempts": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed, expected",
    [
        (None, "run_logs_unavailable"),
        ({"run_attempt": 2}, "run_changed_during_inspection"),
        ({"head_sha": "f" * 40}, "run_changed_during_inspection"),
        ({"repository": {"id": 333}}, "run_changed_during_inspection"),
    ],
)
async def test_failed_release_diagnostics_refuse_missing_logs_or_changed_attempt(monkeypatch, changed, expected):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "failure",
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("failed-job.txt", "##[error] failed")
    client, _ = fixture(runs=[run], log_archive=archive.getvalue() if changed else None, current_run=run | (changed or {}))
    async with client:
        result = await inspect(monkeypatch, client, correlation="task-123")
    assert result["observed_run"]["diagnostics"] == {"status": "unavailable", "reason": expected}


@pytest.mark.asyncio
async def test_release_does_not_read_logs_for_uncorrelated_or_successful_run(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "success",
    }
    client, requested = fixture(runs=[run | {"display_title": "other"}])
    async with client:
        assert "observed_run" not in await inspect(monkeypatch, client, correlation="task-123")
    assert not any(request.url.path.endswith("/logs") for request in requested)
    client, requested = fixture(runs=[run])
    async with client:
        result = await inspect(monkeypatch, client, correlation="task-123")
    assert "diagnostics" not in result["observed_run"]
    assert not any(request.url.path.endswith("/logs") for request in requested)


@pytest.mark.asyncio
async def test_release_diagnostics_stop_if_connection_is_revoked_after_log_read(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "failure",
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("failed-job.txt", "##[error] failed")
    client, requested = fixture(runs=[run], log_archive=archive.getvalue())

    async def authorize():
        if any(request.url.path.endswith("/logs") for request in requested):
            raise OperationRefusedError("Revoked")

    async with client:
        with pytest.raises(OperationRefusedError, match="Revoked"):
            await inspect(monkeypatch, client, correlation="task-123", reauthorize=authorize)


@pytest.mark.asyncio
async def test_release_dispatch_uses_only_frozen_inputs_and_scoped_write_connection(monkeypatch):
    from src.agentauth import task_release_provider

    workflow = (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      adp_contract_digest: {}\n      environment:\n        default: staging\n"
    )
    release = RELEASE | {"pipeline": RELEASE["pipeline"] | {"release_contract": RELEASE_CONTRACT}}
    client, requested = fixture(source=workflow)
    async with client:
        preflight = await inspect(monkeypatch, client, release=release, correlation="task-123")
        requests_before_dispatch = len(requested)

        async def token(**kwargs):
            assert kwargs["permissions"] == {"actions": "write", "contents": "read", "metadata": "read"}
            return "offline-fixture"

        monkeypatch.setattr(task_release_provider, "installation_token", token)

        async def allowed():
            return None

        await dispatch_github_release(
            db=object(),
            tenant="tenant",
            release=release,
            repository=REPOSITORY,
            preflight=preflight,
            reauthorize=allowed,
            correlation="task-123",
            provider_client=client,
        )
    writes = requested[requests_before_dispatch:]
    assert len(writes) == 1 and writes[0].method == "POST"
    assert writes[0].url.path == "/repos/example/release/actions/workflows/release.yml/dispatches"
    assert json.loads(writes[0].content) == {
        "ref": "main",
        "inputs": {
            "environment": "staging",
            "adp_contract_digest": DeliveryContract.model_validate(RELEASE_CONTRACT).digest,
            "adp_correlation": "task-123",
            "adp_source_revision": SOURCE_SHA,
            "adp_definition_revision": DISPATCH_SHA,
        },
    }


@pytest.mark.asyncio
async def test_release_dispatch_refuses_changed_preflight_before_any_write(monkeypatch):
    workflow = (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      adp_contract_digest: {}\n      environment:\n        default: staging\n"
    )
    release = RELEASE | {"pipeline": RELEASE["pipeline"] | {"release_contract": RELEASE_CONTRACT}}
    client, requested = fixture(source=workflow)
    async with client:
        preflight = await inspect(monkeypatch, client, release=release, correlation="task-123")
        for change in ({"source_revision": "f" * 40}, {"dispatch_ref": "other"}, {"observed_run": {"status": "queued"}}):
            with pytest.raises(OperationRefusedError, match="frozen preflight"):
                await dispatch_github_release(
                    db=object(),
                    tenant="tenant",
                    release=release,
                    repository=REPOSITORY,
                    preflight=preflight | change,
                    reauthorize=lambda: None,
                    correlation="task-123",
                    provider_client=client,
                )
    assert all(request.method == "GET" for request in requested)


@pytest.mark.parametrize("reason", ["cancelled", "revoked"])
@pytest.mark.asyncio
async def test_release_dispatch_stops_when_authority_changes_after_token_issuance(monkeypatch, reason):
    from src.agentauth import task_release_provider

    workflow = (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      adp_contract_digest: {}\n      environment:\n        default: staging\n"
    )
    release = RELEASE | {"pipeline": RELEASE["pipeline"] | {"release_contract": RELEASE_CONTRACT}}
    client, requested = fixture(source=workflow)
    async with client:
        preflight = await inspect(monkeypatch, client, release=release, correlation="task-123")
        before = len(requested)

        async def token(**kwargs):
            return "offline-fixture"

        monkeypatch.setattr(task_release_provider, "installation_token", token)
        calls = 0

        async def reauthorize():
            nonlocal calls
            calls += 1
            if calls > 1:
                raise OperationRefusedError(reason)

        with pytest.raises(OperationRefusedError, match=reason):
            await dispatch_github_release(
                db=object(),
                tenant="tenant",
                release=release,
                repository=REPOSITORY,
                preflight=preflight,
                reauthorize=reauthorize,
                correlation="task-123",
                provider_client=client,
            )
    assert calls > 1
    assert requested[before:] == []


async def inspect(monkeypatch, client, *, release=RELEASE, repository=REPOSITORY, reauthorize=None, correlation=None, journal=None):
    from src.agentauth import task_release_provider

    async def connection(**kwargs):
        return 42

    async def token(**kwargs):
        assert kwargs["permissions"] == {"actions": "read", "contents": "read", "metadata": "read"}
        return "offline-fixture"

    async def allowed():
        return None

    monkeypatch.setattr(task_release_provider, "authorize_source_connection", connection)
    monkeypatch.setattr(task_release_provider, "installation_token", token)
    return await inspect_github_release(
        db=object(),
        tenant="tenant",
        release=release,
        repository=repository,
        journal=journal,
        reauthorize=reauthorize or allowed,
        correlation=correlation,
        provider_client=client,
    )


@pytest.mark.asyncio
async def test_release_preflight_pins_workflow_bytes_source_revision_and_product_target(monkeypatch):
    async with fixture()[0] as client:
        result = await inspect(monkeypatch, client)
    assert result == {
        "provider": "github",
        "repository_id": "123",
        "source_revision": SOURCE_SHA,
        "workflow_id": 77,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_blob": result["workflow_blob"],
        "dispatch_ref": "main",
        "dispatch_revision": DISPATCH_SHA,
        "environment": "staging",
        "deployment_environment": "staging",
    }
    assert len(result["workflow_blob"]) == 40


@pytest.mark.asyncio
async def test_release_preflight_binds_product_signed_delivery_contract(monkeypatch):
    workflow = (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      adp_contract_digest: {}\n      environment:\n        default: staging\n"
    )
    release = RELEASE | {"pipeline": RELEASE["pipeline"] | {"release_contract": RELEASE_CONTRACT}}
    client, _ = fixture(source=workflow)
    async with client:
        result = await inspect(monkeypatch, client, release=release)
    assert result["contract_digest"] == DeliveryContract.model_validate(RELEASE_CONTRACT).digest
    assert result["target_resource_kind"] == "eks-deployment"
    assert result["target_resource_id"] == "fixture-cluster/staging/api"

    client, _ = fixture()
    async with client:
        with pytest.raises(OperationRefusedError, match="cannot safely dispatch"):
            await inspect(monkeypatch, client, release=release)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["resource_kind", "resource_id", "adp_contract_digest"])
async def test_release_refuses_context_from_other_target_or_contract(monkeypatch, changed):
    contract = DeliveryContract.model_validate(RELEASE_CONTRACT)
    release = RELEASE | {"pipeline": RELEASE["pipeline"] | {"release_contract": RELEASE_CONTRACT}}
    workflow = (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      adp_contract_digest: {}\n      environment:\n        default: staging\n"
    )
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "success",
    }
    context = {
        "schema_version": 1,
        "repository_id": 123,
        "run_id": 456,
        "run_attempt": 1,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_revision": DISPATCH_SHA,
        "source_revision": SOURCE_SHA,
        "account_id": "000000000000",
        "region": "us-east-1",
        "resource_kind": contract.resource_kind,
        "resource_id": contract.resource_id,
        "inputs": {"environment": "staging", "adp_contract_digest": contract.digest},
        "correlation": "task-123",
    }
    if changed == "adp_contract_digest":
        context["inputs"][changed] = "0" * 64
    else:
        context[changed] = "other"
    client, _ = fixture(source=workflow, runs=[run], context=context)
    async with client:
        with pytest.raises(OperationRefusedError, match="context differs"):
            await inspect(monkeypatch, client, release=release, correlation="task-123")


@pytest.mark.asyncio
async def test_release_observes_bound_context_without_claiming_target_verification(monkeypatch):
    contract = DeliveryContract.model_validate(RELEASE_CONTRACT)
    workflow = (
        "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
        "      adp_definition_revision: {}\n      adp_contract_digest: {}\n      environment:\n        default: staging\n"
    )
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "success",
    }
    context = {
        "schema_version": 1,
        "repository_id": 123,
        "run_id": 456,
        "run_attempt": 1,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_revision": DISPATCH_SHA,
        "source_revision": SOURCE_SHA,
        "account_id": "000000000000",
        "region": "us-east-1",
        "resource_kind": contract.resource_kind,
        "resource_id": contract.resource_id,
        "inputs": {"environment": "staging", "adp_contract_digest": contract.digest},
        "correlation": "task-123",
    }
    client, _ = fixture(source=workflow, runs=[run], context=context)
    async with client:
        result = await inspect(
            monkeypatch, client, release=RELEASE | {"pipeline": RELEASE["pipeline"] | {"release_contract": RELEASE_CONTRACT}}, correlation="task-123"
        )
    assert result["observed_run"]["revision_evidence"]["status"] == "verified"
    assert result["observed_run"]["verification"] == "unverified"
    assert result["observed_run"]["critical_suite_reports"] == [{"suite_id": "integration", "status": "missing_report"}]

    delivery = {
        "schema_version": 2,
        "contract_digest": contract.digest,
        "correlation": "task-123",
        "repository_id": 123,
        "run_id": 456,
        "run_attempt": 1,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_revision": DISPATCH_SHA,
        "source_revision": SOURCE_SHA,
        "actual_revision": SOURCE_SHA,
        "account_id": "000000000000",
        "region": "us-east-1",
        "resource_kind": contract.resource_kind,
        "resource_id": contract.resource_id,
        "component": "api",
        "checks": [{"id": "integration", "outcome": "passed", "evidence_ref": "github/checks/integration"}],
        "cleanup": "not_required",
        "produced_at": datetime.now(UTC).isoformat(),
    }
    release = RELEASE | {"pipeline": RELEASE["pipeline"] | {"component_id": "api", "release_contract": RELEASE_CONTRACT}}
    client, _ = fixture(source=workflow, runs=[run], context=context, delivery=delivery)
    async with client:
        verified = await inspect(monkeypatch, client, release=release, correlation="task-123")
    assert verified["observed_run"]["delivery_evidence"]["status"] == "workflow_verified"
    assert verified["observed_run"]["delivery_evidence"]["actual_revision"] == SOURCE_SHA
    assert (verified["observed_run"]["delivery_evidence"]["account_id"], verified["observed_run"]["delivery_evidence"]["region"]) == (
        "000000000000",
        "us-east-1",
    )
    assert verified["observed_run"]["critical_suite_reports"] == [
        {"suite_id": "integration", "status": "verified", "evidence_ref": "github/checks/integration"}
    ]
    assert verified["observed_run"]["verification"] == "unverified"

    failed = delivery | {"checks": [{"id": "integration", "outcome": "failed", "evidence_ref": "github/checks/integration"}]}
    client, _ = fixture(source=workflow, runs=[run], context=context, delivery=failed)
    async with client:
        observed = await inspect(monkeypatch, client, release=release, correlation="task-123")
    assert observed["observed_run"]["critical_suite_reports"] == [
        {"suite_id": "integration", "status": "failed", "evidence_ref": "github/checks/integration"}
    ]
    assert observed["observed_run"]["delivery_evidence"]["status"] == "checks_failed"
    assert observed["observed_run"]["verification"] == "unverified"

    extra = release | {"configuration": release["configuration"] | {"critical_suites": [{"record_id": "integration"}, {"record_id": "smoke"}]}}
    client, _ = fixture(source=workflow, runs=[run], context=context, delivery=delivery)
    async with client:
        incomplete = await inspect(monkeypatch, client, release=extra, correlation="task-123")
    assert incomplete["observed_run"]["critical_suite_reports"][1] == {"suite_id": "smoke", "status": "missing_report"}
    assert incomplete["observed_run"]["delivery_evidence"]["status"] == "missing_report"

    client, _ = fixture(source=workflow, runs=[run], context=context, delivery=delivery | {"resource_kind": "other"})
    async with client:
        with pytest.raises(CycleBlockedError, match="delivery_evidence_identity_mismatch"):
            await inspect(monkeypatch, client, release=release, correlation="task-123")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "release"),
    [
        ({"workflow_id": 78}, RELEASE | {"pipeline": RELEASE["pipeline"] | {"workflow_id": "77"}}),
        ({"workflow_path": ".github/workflows/other.yml"}, RELEASE),
        ({}, RELEASE | {"pipeline": RELEASE["pipeline"] | {"deployment_environment": "production"}}),
        ({"dispatch": "on:\n  workflow_dispatch:\n    inputs: {}\n"}, RELEASE),
        ({"source": "on:\n  push: {}\n"}, RELEASE),
        ({"source": "on:\n  workflow_dispatch:\n    inputs:\n      adp_approved_revision: {}\n"}, RELEASE),
        (
            {
                "source": (
                    "on:\n  workflow_dispatch:\n    inputs:\n      adp_correlation: {}\n      adp_source_revision: {}\n"
                    "      adp_definition_revision: {}\n      environment:\n        default: staging\n      skip_tests:\n        default: 'true'\n"
                )
            },
            RELEASE,
        ),
    ],
)
async def test_release_preflight_refuses_moved_or_uncorrelated_workflow(monkeypatch, overrides, release):
    async with fixture(**overrides)[0] as client:
        with pytest.raises((OperationRefusedError, CycleBlockedError, ValueError)):
            await inspect(monkeypatch, client, release=release)


@pytest.mark.asyncio
async def test_release_preflight_rechecks_access_before_each_provider_read(monkeypatch):
    count = 0

    async def reauthorize():
        nonlocal count
        count += 1
        if count == 4:
            raise OperationRefusedError("Revoked before provider read")

    client, requested = fixture()
    async with client:
        with pytest.raises(OperationRefusedError, match="Revoked"):
            await inspect(monkeypatch, client, reauthorize=reauthorize)
    assert count == 4
    assert len(requested) == 2


@pytest.mark.asyncio
async def test_inspection_reports_only_matching_provider_run_as_unverified(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml@main",
        "status": "completed",
        "conclusion": "success",
    }
    client, requested = fixture(runs=[run | {"display_title": "other"}, run])
    async with client:
        observed = await inspect(monkeypatch, client, correlation="task-123")
    assert observed["observed_run"] == {
        "run_id": 456,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "url": "https://github.com/example/release/actions/runs/456",
        "verification": "unverified",
        "revision_evidence": {"status": "missing_report"},
        "jobs": [],
        "critical_suite_reports": [{"suite_id": "integration", "status": "missing_report"}],
    }
    assert any(request.url.params.get("event") == "workflow_dispatch" for request in requested)


@pytest.mark.asyncio
async def test_inspection_refuses_ambiguous_runs_and_revoked_access(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "success",
    }
    client, _ = fixture(runs=[run, run | {"id": 457}])
    async with client:
        with pytest.raises(OperationRefusedError, match="ambiguous"):
            await inspect(monkeypatch, client, correlation="task-123")

    call_count = 0

    async def revoked():
        nonlocal call_count
        call_count += 1
        if call_count >= 7:
            raise OperationRefusedError("Revoked")

    client, _ = fixture(runs=[run])
    async with client:
        with pytest.raises(OperationRefusedError, match="Revoked"):
            await inspect(monkeypatch, client, correlation="task-123", reauthorize=revoked)


@pytest.mark.asyncio
async def test_inspection_verifies_run_bound_revision_artifact_without_declaring_deployment(monkeypatch):
    run = {
        "id": 456,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ADP deployment task-123",
        "head_sha": DISPATCH_SHA,
        "repository": {"id": 123},
        "path": ".github/workflows/release.yml",
        "status": "completed",
        "conclusion": "success",
    }
    context = {
        "schema_version": 1,
        "repository_id": 123,
        "run_id": 456,
        "run_attempt": 1,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_revision": DISPATCH_SHA,
        "source_revision": SOURCE_SHA,
        "account_id": "000000000000",
        "region": "us-east-1",
        "resource_kind": "fixture",
        "resource_id": "fixture-target",
        "inputs": {"environment": "staging"},
        "correlation": "task-123",
    }
    job = {"id": 99, "run_id": 456, "name": "integration", "status": "completed", "conclusion": "success"}
    client, _ = fixture(runs=[run], context=context, jobs=[job])
    async with client:
        observed = await inspect(monkeypatch, client, correlation="task-123")
    evidence = observed["observed_run"]["revision_evidence"]
    assert evidence == {
        "status": "verified",
        "artifact_id": 88,
        "archive_sha256": evidence["archive_sha256"],
        "source_revision": SOURCE_SHA,
        "workflow_revision": DISPATCH_SHA,
    }
    assert len(evidence["archive_sha256"]) == 64
    assert observed["observed_run"]["verification"] == "unverified"
    assert observed["observed_run"]["jobs"] == [
        {
            "job_id": 99,
            "name": "integration",
            "status": "completed",
            "conclusion": "success",
            "url": "https://github.com/example/release/actions/runs/456/job/99",
        }
    ]
    assert observed["observed_run"]["critical_suite_reports"] == [{"suite_id": "integration", "status": "missing_report"}]

    client, _ = fixture(runs=[run], context=context | {"source_revision": "f" * 40})
    async with client:
        with pytest.raises(OperationRefusedError, match="differs"):
            await inspect(monkeypatch, client, correlation="task-123")

    client, _ = fixture(runs=[run], context=context, jobs=[job | {"run_id": 457}])
    async with client:
        with pytest.raises(OperationRefusedError, match="job response"):
            await inspect(monkeypatch, client, correlation="task-123")
