from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agentauth import task_release_target
from src.agentauth.github_operations import OperationRefusedError
from src.products.models import Product
from src.products.shared_profile import resource_id
from src.shared.models.vault import UserCredential
from tests.agentauth import test_task_tool_authorization
from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT

authority = test_task_tool_authorization.authority

SCOPE = {"tenant_id": "tenant", "product_id": "product", "project_id": "project"}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_state", ["unknown", "in_progress", "completed"])
async def test_next_authorized_task_reconciles_cancelled_owner_without_replaying_dispatch(authority, monkeypatch, provider_state):
    from src.tasks.store import _protected_grant_digest
    from tests.agentauth.test_task_release_routes import release_authority

    frozen, repository = release_authority(authority)
    authority.task["state"] = "cancelled"
    source = frozen["configuration"]["sources"][0]["record_revision"]
    physical = SimpleNamespace(canonical_key="v1:" + "a" * 64)
    lease = SimpleNamespace(
        state="held",
        owner_org_id=authority.identity.tenant,
        owner_action_id="task:" + authority.identity.task_id,
        owner_generation=1,
        release_ref=source,
    )
    binding = {
        "task_id": authority.identity.task_id,
        "invocation_id": authority.identity.invocation_id,
        "grant_digest": _protected_grant_digest(authority.grant),
        "source_revision": source,
        "target_key": physical.canonical_key,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_blob": "b" * 40,
        "dispatch_revision": "c" * 40,
        "contract_digest": "d" * 64,
    }
    authority.repo._get.side_effect = lambda partition, key: {"binding": binding} if key == "RELEASE#DISPATCH#" + source else None
    current = SimpleNamespace(tenant=authority.identity.tenant, canonical_principal=authority.identity.canonical_principal, task_id="next-task")
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: lease)), rollback=AsyncMock(), commit=AsyncMock())
    observed = {key: binding[key] for key in ("source_revision", "workflow_path", "workflow_blob", "dispatch_revision", "contract_digest")}
    if provider_state != "unknown":
        observed["observed_run"] = {
            "run_id": 456,
            "run_attempt": 1,
            "status": provider_state,
            "conclusion": "cancelled" if provider_state == "completed" else None,
        }
    inspect = AsyncMock(return_value=observed)
    release = AsyncMock()
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_release", inspect)
    monkeypatch.setattr("src.orchestration.environment_leases.release_lease", release)
    await task_release_target.reconcile_previous_target(
        db, repository_store=authority.repo, identity=current, physical=physical, repository=repository, reauthorize=AsyncMock()
    )
    inspect.assert_awaited_once()
    assert inspect.call_args.kwargs["correlation"] == authority.identity.task_id
    assert release.await_count == (1 if provider_state == "completed" else 0)
    if provider_state == "completed":
        assert release.call_args.kwargs["holder"].action_id == "task:" + authority.identity.task_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,conclusion,reconciled,source_matches,released",
    [
        ("completed", "success", "observed", True, True),
        ("completed", "failure", "observed", True, True),
        ("completed", "cancelled", "observed", True, True),
        ("in_progress", None, "observed", True, False),
        ("completed", "success", "unknown", True, False),
        ("completed", "success", "observed", False, False),
    ],
)
async def test_successive_tasks_share_target_only_after_terminal_reconciliation(state, conclusion, reconciled, source_matches, released):
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.orchestration.deployment_manifest import PhysicalTarget, TargetEvidence
    from src.orchestration.environment_leases import LeaseHolder, LeaseOutcomeKind, acquire_lease
    from src.orchestration.models import OrchestrationEnvironmentLease

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def transaction_mode(connection, record):
        connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def begin(connection):
        connection.exec_driver_sql("BEGIN")

    async with engine.begin() as connection:
        await connection.run_sync(OrchestrationEnvironmentLease.__table__.create)
    target = PhysicalTarget(
        provider="aws",
        account_id="000000000000",
        region="us-east-1",
        resource_kind="eks-namespace",
        resource_id="cluster/service",
        evidence=TargetEvidence(source="fixture", verified_at="2026-11-30T00:00:00Z", detail="fixture readback"),
    )
    first = SimpleNamespace(tenant="tenant", task_id="first", generation=1)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        await acquire_lease(session, target=target, holder=LeaseHolder("tenant", "task:first", 1), manifest_entry_id="release", release_ref="a" * 40)
        await session.commit()
        await task_release_target.release_terminal_target(
            session,
            identity=first,
            observation={
                "source_revision": ("a" if source_matches else "b") * 40,
                "physical_identity": {"target_key": target.canonical_key},
                "observed_run": {"run_id": 456, "run_attempt": 1, "status": state, "conclusion": conclusion},
                "dispatch_reconciliation": {"status": reconciled, "run_id": 456},
            },
        )
        result = await acquire_lease(
            session, target=target, holder=LeaseHolder("tenant", "task:second", 1), manifest_entry_id="release", release_ref="b" * 40
        )
        assert (result.kind is LeaseOutcomeKind.APPLIED) is released
    await engine.dispose()


@pytest.fixture
def target(monkeypatch):
    source = SimpleNamespace(
        id="env-binding",
        kind="environment",
        provider="aws",
        status="healthy",
        project_id="project",
        namespace="000000000000",
        native_id="us-east-1",
        credential_id="connection",
        observed={"source_revision": "verified-version"},
    )
    product = SimpleNamespace(
        tenant_id="tenant",
        id="product",
        archived_at=None,
        revision=3,
        profile_configuration={
            "environments": {"staging": {"resource_id": resource_id(source), "deployment_target": RELEASE_CONTRACT["resource_id"]}}
        },
    )
    credential = SimpleNamespace(
        id="connection",
        org_id="tenant",
        product_id="product",
        user_id=None,
        deletion_completed_at=None,
        service="aws",
        credential_type="aws_role",
    )
    identity = SimpleNamespace(tenant="tenant", canonical_principal="human:owner")
    frozen = {
        "configuration_revision": 3,
        "configuration": {"critical_suites": [{"record_id": "integration"}]},
        "pipeline": {"environment_id": "staging", "release_contract": RELEASE_CONTRACT},
    }
    observation = {
        "status": "healthy",
        "observed": {
            "observed_at": "2026-11-30T00:00:00+00:00",
            "source_revision": "verified-version",
            "verified_environment": {"account_id": source.namespace, "regions": [source.native_id]},
        },
    }

    class Database:
        async def get(self, model, key):
            if model is Product:
                assert key == ("tenant", "product")
                return product
            assert model is UserCredential and key == "connection"
            return credential

        async def execute(self, query):
            return SimpleNamespace(all=lambda: [(source, object())])

    observe = AsyncMock(return_value=observation)
    monkeypatch.setattr(task_release_target, "observe_aws_environment", observe)
    return Database(), identity, frozen, source, product, credential, observe


@pytest.mark.asyncio
async def test_release_target_is_derived_from_live_product_bound_aws_identity(target):
    db, identity, frozen, source, _, credential, observe = target
    physical = await task_release_target.resolve_release_target(db, identity=identity, frozen=frozen, scope=SCOPE)
    assert physical.provider == "aws"
    assert (physical.account_id, physical.region, physical.resource_kind, physical.resource_id) == (
        source.namespace,
        source.native_id,
        RELEASE_CONTRACT["resource_kind"],
        RELEASE_CONTRACT["resource_id"],
    )
    assert physical.evidence.source == "product-environment:env-binding"
    observe.assert_awaited_once_with(source, credential)


@pytest.mark.asyncio
async def test_workflow_report_requires_fresh_physical_target_binding(target):
    db, identity, frozen, source, _, _, _ = target
    physical = await task_release_target.resolve_release_target(db, identity=identity, frozen=frozen, scope=SCOPE)
    result = {
        "source_revision": RELEASE_CONTRACT["baseline_revision"],
        "observed_run": {
            "revision_evidence": {"status": "verified"},
            "critical_suite_reports": [{"suite_id": "integration", "status": "verified"}],
            "delivery_evidence": {
                "status": "workflow_verified",
                "account_id": source.namespace,
                "region": source.native_id,
                "target_resource_kind": RELEASE_CONTRACT["resource_kind"],
                "target_resource_id": RELEASE_CONTRACT["resource_id"],
                "actual_revision": RELEASE_CONTRACT["baseline_revision"],
            },
        },
    }
    assert task_release_target.bind_release_observation(result, physical, frozen)["observed_run"]["target_binding"] == "verified"
    assert result["observed_run"]["verification"] == "verified"
    assert result["physical_identity"]["target_key"] == physical.canonical_key
    for field in ("account_id", "region", "target_resource_id", "actual_revision"):
        different = {**result, "observed_run": {"delivery_evidence": result["observed_run"]["delivery_evidence"] | {field: "other"}}}
        with pytest.raises(OperationRefusedError, match="observed physical target"):
            task_release_target.bind_release_observation(different, physical, frozen)
    missing = {"observed_run": {"delivery_evidence": {"status": "missing_report"}}}
    assert "target_binding" not in task_release_target.bind_release_observation(missing, physical, frozen)["observed_run"]
    missing_check = {**result, "observed_run": result["observed_run"] | {"critical_suite_reports": []}}
    missing_check["observed_run"].pop("verification")
    assert "verification" not in task_release_target.bind_release_observation(missing_check, physical, frozen)["observed_run"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["product_revision", "product_target", "source_status", "credential_owner", "connection_changed"])
async def test_release_target_refuses_changed_or_unauthorized_source(target, change):
    db, identity, frozen, source, product, credential, observe = target
    if change == "product_revision":
        product.revision = 4
    elif change == "product_target":
        product.profile_configuration["environments"]["staging"]["deployment_target"] = "other"
    elif change == "source_status":
        source.status = "revoked"
    elif change == "credential_owner":
        credential.product_id = None
        credential.user_id = "other"
    elif change == "connection_changed":
        source.observed = {"source_revision": "old-version"}
    with pytest.raises(OperationRefusedError):
        await task_release_target.resolve_release_target(db, identity=identity, frozen=frozen, scope=SCOPE)
    if change != "connection_changed":
        observe.assert_not_awaited()
