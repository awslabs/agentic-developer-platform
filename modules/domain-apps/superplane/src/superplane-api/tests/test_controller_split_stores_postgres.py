"""Controller admission must work with independently authorized database stores."""

import json
import uuid

import pytest
from asyncpg import InsufficientPrivilegeError, UndefinedTableError
from harness_jobs.leases import acquire, close
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.adapters.harness_connection import HarnessConnections
from app.adapters.operation_budget_ledger import OperationBudgetLedger
from app.adapters.operation_dispatch import OperationDispatcher
from app.models.capacity_request import CapacityRequest, CapacityAllocation, CapacitySlot
from app.models.operation_approval import OperationSettlementReceipt
from app.operation_activation import expected_lifecycle_binding
from app.services import provisioning
from tests.test_controller_deployment_postgres import workload as workload
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
    postgres_available,
)
from tests.test_operation_dispatch_postgres import GatewayTransport
from tests.test_registered_admission_postgres import registered as registered

pytestmark = postgres_available


@pytest.fixture
async def split_registered(registered, installation_postgres_url):  # noqa: F811
    """Move only harness tables, then exercise real non-owner login connections.

    No connection has both schemas in search_path or access to the other role's
    tables. Fixtures create initial domain metadata before reducing privileges.
    """
    context = registered
    original_engine = context.sessions.kw["bind"]
    async with original_engine.begin() as connection:
        await connection.run_sync(OperationSettlementReceipt.__table__.create)
        for model in (CapacityRequest, CapacityAllocation, CapacitySlot):
            await connection.run_sync(model.__table__.create)
    suffix = uuid.uuid4().hex
    operation_schema = "controller_operations_" + suffix
    domain_role, operation_role = "controller_d_" + suffix, "controller_o_" + suffix
    async with context.connections.connect() as admin:
        domain_schema = await admin.fetchval("SELECT current_schema()")
        await admin.execute(f'CREATE ROLE "{domain_role}" LOGIN')
        await admin.execute(f'CREATE ROLE "{operation_role}" LOGIN')
        await admin.execute(
            f'CREATE SCHEMA "{operation_schema}" AUTHORIZATION "{operation_role}"'
        )
        tables = await admin.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname=$1 AND tablename LIKE 'harness_%'",
            domain_schema,
        )
        assert tables
        for row in tables:
            await admin.execute(
                f'ALTER TABLE "{domain_schema}"."{row["tablename"]}" SET SCHEMA "{operation_schema}"'
            )
        await admin.execute("""
            CREATE TABLE IF NOT EXISTS controller_provider_requests(idempotency_key text PRIMARY KEY,operation_id text,org_id text,workspace_id text,cluster_name text);
            CREATE TABLE IF NOT EXISTS controller_capacity(org_id text,workspace_id text,cluster_name text,state text);
            CREATE TABLE IF NOT EXISTS controller_workload_submissions(operation_id text,org_id text,workspace_id text,allocation_id text);
        """)
        for role, schema in (
            (domain_role, domain_schema),
            (operation_role, operation_schema),
        ):
            await admin.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
            await admin.execute(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{schema}" TO "{role}"'
            )
            await admin.execute(
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA "{schema}" TO "{role}"'
            )
    pools = []
    engine = None
    try:
        urls = [
            make_url(installation_postgres_url)
            .set(username=role)
            .render_as_string(hide_password=False)
            for role in (domain_role, operation_role)
        ]
        for url, schema in zip(urls, (domain_schema, operation_schema), strict=True):
            pool = HarnessConnections(
                url.replace("postgresql+asyncpg://", "postgresql://", 1),
                {
                    "server_settings": {
                        "search_path": schema,
                        "statement_timeout": "10000",
                    },
                    "ssl": "disable",
                },
            )
            await pool.open()
            pools.append(pool)
        domain, operations = pools
        engine = create_async_engine(
            urls[0],
            connect_args={
                "server_settings": {
                    "search_path": domain_schema,
                    "statement_timeout": "10000",
                }
            },
        )
        context.sessions.configure(bind=engine)
        context.composition.domain_connect = domain.connect
        context.composition.operation_connect = operations.connect
        service = provisioning._facade._service
        service.connect = operations.connect
        service.ledger = OperationBudgetLedger(
            domain.connect, operation_connect=operations.connect
        )
        context.domain_connections, context.operation_connections = domain, operations
        context.store_names = (
            domain_schema,
            operation_schema,
            domain_role,
            operation_role,
        )
        yield context
    finally:
        context.sessions.configure(bind=original_engine)
        if engine:
            await engine.dispose()
        for pool in pools:
            await pool.aclose()
        async with context.connections.connect() as admin:
            await admin.execute(f'DROP SCHEMA "{operation_schema}" CASCADE')
            for role in (domain_role, operation_role):
                await admin.execute(f'DROP OWNED BY "{role}"')
                await admin.execute(f'DROP ROLE "{role}"')


@pytest.mark.parametrize("lost_commit", [False, True])
async def test_registered_batch_admission_dispatch_status_and_teardown_use_isolated_stores(
    split_registered,
    lost_commit,
):
    from app.routers.proxy import create_batch, get_batch, list_batch, preview_batch
    from app.services.deployment_operations import delete, preview_delete
    from app.schemas.proxy import CreateBatchRequest, DeleteDeploymentRequest
    from superplane_executor.deployment_plan import BATCH_FIELDS

    context = split_registered
    domain_schema, operation_schema, domain_role, operation_role = context.store_names
    async with (
        context.domain_connections.connect() as domain,
        context.operation_connections.connect() as operations,
    ):
        assert await domain.fetchval("SELECT current_user") == domain_role
        assert await operations.fetchval("SELECT current_user") == operation_role
        for connection, absent, qualified in (
            (domain, "harness_operations", f'"{operation_schema}".harness_operations'),
            (operations, "deployments", f'"{domain_schema}".deployments'),
        ):
            with pytest.raises(UndefinedTableError):
                await connection.fetchval(f"SELECT count(*) FROM {absent}")
            with pytest.raises(InsufficientPrivilegeError):
                await connection.fetchval(f"SELECT count(*) FROM {qualified}")

    policy = json.loads(context.policy_path.read_text())
    plan = policy["tenants"][str(context.org_id)]["registered_profiles"][
        "approved-model"
    ]["plan"]
    plan["model_options"] = {}
    plan["serving_auth_contract"] = None
    plan["workload"].update(
        kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
    )
    context.policy_path.write_text(json.dumps(policy))
    original = context.registered_body
    body = CreateBatchRequest(
        operation_id=original.operation_id,
        profile_id=original.profile_id,
        name="gpu-check",
        planning=original.planning,
        product_run_id=original.product_run_id,
        batch_options={key: plan["workload"][key] for key in BATCH_FIELDS},
    )
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            preview = await preview_batch(context.workload_id, body, context.org_id, db)
    body.approval_id = await context.approve(preview)
    body.plan_revision = preview["revision"]
    if lost_commit:
        with context.actor(workspace_id=context.workload_id):
            async with context.sessions() as db:
                commit = db.commit

                async def lose_registration_commit():
                    async with context.operation_connections.connect() as connection:
                        admitted = await connection.fetchval(
                            "SELECT count(*) FROM harness_operations"
                        )
                    if admitted:
                        raise RuntimeError("lost domain commit")
                    await commit()

                db.commit = lose_registration_commit
                with pytest.raises(RuntimeError, match="lost domain commit"):
                    await create_batch(
                        context.workload_id,
                        body,
                        context.api_request,
                        context.org_id,
                        db,
                    )
        async with context.operation_connections.connect() as connection:
            assert (
                await connection.fetchval("SELECT count(*) FROM harness_operations")
                == 1
            )
        async with context.domain_connections.connect() as connection:
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM controller_deployment_operations"
                )
                == 0
            )
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            created = await create_batch(
                context.workload_id, body, context.api_request, context.org_id, db
            )
        async with context.sessions() as db:
            replayed = await create_batch(
                context.workload_id, body, context.api_request, context.org_id, db
            )
    assert replayed["operation_id"] == created["operation_id"]
    transport = GatewayTransport(expected_lifecycle_binding(), adp_org_id="adp-test")
    dispatcher = OperationDispatcher(
        context.operation_connections.connect,
        transport,
        domain_connect=context.domain_connections.connect,
    )
    async with context.domain_connections.connect() as connection:
        endpoint = await connection.fetchval("SELECT endpoint FROM clusters")
        await connection.execute(
            "UPDATE clusters SET endpoint='https://replacement.invalid'"
        )
    assert (await dispatcher.drain_once()).delivered == 0
    assert transport.calls == []
    async with context.domain_connections.connect() as connection:
        await connection.execute("UPDATE clusters SET endpoint=$1", endpoint)
    assert (await dispatcher.drain_once()).delivered == 1
    assert (await dispatcher.drain_once()).handled == 0
    async with context.operation_connections.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 1
        lease = await acquire(
            connection,
            operation_id=created["operation_id"],
            holder="original#1",
            attempt_id="original-attempt",
        )
        from harness_jobs.execution_rpc import ExecutionGrant
        from harness_jobs.identity import ResolvedPrincipal
        from superplane_executor.authority import VerifiedOperation
        from superplane_executor.deployment_registry import (
            require_deployment_registration,
        )

        row = await connection.fetchrow(
            "SELECT o.job_id,o.plan_digest,o.request_payload,a.reservation_state,a.max_resource_units,a.max_runtime_seconds,a.max_cost_micros FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) WHERE o.operation_id=$1",
            created["operation_id"],
        )
        operation = VerifiedOperation(
            ExecutionGrant(
                ResolvedPrincipal(
                    lease.org_id,
                    lease.workspace_id,
                    lease.holder,
                    frozenset({"workspace:provision"}),
                ),
                lease,
            ),
            **dict(row),
        )
        async with context.domain_connections.connect() as domain:
            await require_deployment_registration(
                domain, operation, operation_connection=connection
            )
        await connection.execute(
            "UPDATE harness_operations SET state='succeeded' WHERE operation_id=$1",
            created["operation_id"],
        )
        assert await close(
            connection,
            operation_id=created["operation_id"],
            reason="completed fixture source",
            fence_token=lease.fence_token,
            holder=lease.holder,
        )
    async with context.domain_connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM operation_budget_reservations"
            )
            == 1
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM controller_deployment_operations"
            )
            == 1
        )
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            status = await get_batch(
                context.workload_id,
                created["job_id"],
                context.api_request,
                context.org_id,
                db,
            )
        async with context.sessions() as db:
            listing = await list_batch(
                context.workload_id, context.api_request, context.org_id, db
            )
    assert status["operation_id"] == created["operation_id"]
    assert listing["jobs"][0]["operation_id"] == created["operation_id"]
    stop = DeleteDeploymentRequest(operation_id=uuid.uuid4())
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            teardown = await preview_delete(
                context.api_request,
                db,
                context.org_id,
                context.workload_id,
                created["job_id"],
                stop,
                workload_kind="batch",
            )
    review = teardown.public(str(context.workload_id))
    stop.approval_id = await context.approve(review)
    stop.plan_revision = review["revision"]
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            await delete(
                context.api_request,
                db,
                context.org_id,
                context.workload_id,
                created["job_id"],
                stop,
                workload_kind="batch",
            )
    assert (await dispatcher.drain_once()).delivered == 1
    async with context.operation_connections.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 2


@pytest.mark.parametrize("held,retry_before_cancel", [(False, False), (True, False), (True, True)])
async def test_registered_batch_cancellation_preserves_separate_budget_authority(
    split_registered, monkeypatch, held, retry_before_cancel
):
    from app.routers.proxy import create_batch, preview_batch, cancel_batch
    from app.schemas.proxy import CreateBatchRequest, CancelWorkloadRequest
    from app.services import workload_cancellation
    from app.services.quota import count_workspace_deployment_gpus
    from superplane_executor.deployment_plan import BATCH_FIELDS

    context = split_registered
    monkeypatch.setattr(
        workload_cancellation, "async_session_factory", context.sessions
    )
    context.composition.ledger = OperationBudgetLedger(
        context.domain_connections.connect,
        operation_connect=context.operation_connections.connect,
    )
    policy = json.loads(context.policy_path.read_text())
    plan = policy["tenants"][str(context.org_id)]["registered_profiles"][
        "approved-model"
    ]["plan"]
    plan["model_options"] = {}
    plan["serving_auth_contract"] = None
    plan["workload"].update(
        kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
    )
    context.policy_path.write_text(json.dumps(policy))
    original = context.registered_body
    body = CreateBatchRequest(
        operation_id=original.operation_id,
        profile_id=original.profile_id,
        name="cancel-gpu-check",
        planning=original.planning,
        product_run_id=original.product_run_id,
        batch_options={key: plan["workload"][key] for key in BATCH_FIELDS},
    )
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            preview = await preview_batch(context.workload_id, body, context.org_id, db)
    body.approval_id = await context.approve(preview)
    body.plan_revision = preview["revision"]
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            created = await create_batch(
                context.workload_id, body, context.api_request, context.org_id, db
            )
    if held:
        dispatcher = OperationDispatcher(
            context.operation_connections.connect,
            GatewayTransport(expected_lifecycle_binding(), adp_org_id="adp-test"),
            domain_connect=context.domain_connections.connect,
        )
        assert (await dispatcher.drain_once()).delivered == 1
    async with context.operation_connections.connect() as operations:
        with pytest.raises(UndefinedTableError):
            await operations.fetchval(
                "SELECT count(*) FROM operation_budget_reservations"
            )
        if held:
            operation = await operations.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1",
                created["operation_id"],
            )
            await acquire(
                operations,
                operation_id=operation["operation_id"],
                holder="worker",
                attempt_id=operation["attempt_id"],
            )
    if retry_before_cancel:
        from harness_jobs.identity import ResolvedPrincipal
        from superplane_executor.recovery import ScopedRecovery
        from types import SimpleNamespace

        async with context.operation_connections.connect() as operations:
            await operations.execute("UPDATE harness_operations SET state='running' WHERE operation_id=$1", created["operation_id"])
            await operations.execute("UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 hour' WHERE operation_id=$1", created["operation_id"])
            original_payload = await operations.fetchval("SELECT request_payload FROM harness_operations WHERE operation_id=$1", created["operation_id"])
        provider = SimpleNamespace(
            execution_pool=SimpleNamespace(acquire=context.operation_connections.connect),
            domain_pool=SimpleNamespace(acquire=context.domain_connections.connect),
        )
        recovery = ScopedRecovery(
            provider,
            principal=ResolvedPrincipal(str(context.org_id), str(context.workload_id), "authenticated-recovery-run#1", frozenset({"workspace:recover"})),
            operation_id=created["operation_id"],
        )
        (recovered,) = await recovery.run()
        assert recovered.action == "retried"
        async with context.operation_connections.connect() as operations:
            assert await operations.fetchval("SELECT count(*) FROM harness_execution_audit WHERE event='recovery.retry' AND allowed") == 1
            assert await operations.fetchval("SELECT holder IS NULL AND closed_at IS NULL FROM harness_operation_leases")
    answers = []
    # Native unheld closure initially retains budget. A later authenticated
    # replay proves the recovered operation unused and releases its exact hold.
    for attempt in range(3 if retry_before_cancel else 2):
        with context.actor(workspace_id=context.workload_id):
            async with context.sessions() as db:
                answers.append(
                    await cancel_batch(
                        context.workload_id,
                        created["job_id"],
                        CancelWorkloadRequest(operation_id=created["operation_id"]),
                        context.api_request,
                        context.org_id,
                        db,
                    )
                )
        if retry_before_cancel and attempt == 0:
            async with context.operation_connections.connect() as operations:
                closed_lease = dict(await operations.fetchrow("SELECT * FROM harness_operation_leases"))
                assert await operations.fetchval("SELECT reservation_state FROM harness_approval_consumption") == "retained"
            async with context.domain_connections.connect() as domain:
                assert await domain.fetchval("SELECT state FROM operation_budget_reservations") == "retained"
                assert await domain.fetchval("SELECT count(*) FROM operation_settlement_receipts") == 0
    if retry_before_cancel:
        assert answers[0]["operation_state"] == "cancelled"
        assert answers[0]["status"] == "Failed"
        assert answers[0]["cleanup_status"] == "unconfirmed"
        assert answers[0]["observed_cost_micros"] is None
        assert answers[0]["budget_released"] is False
        assert answers[1] == answers[2]
        assert answers[1]["status"] == "Failed"
        assert answers[1]["cleanup_status"] == "not-required"
        assert answers[1]["observed_cost_micros"] is None
        assert answers[1]["budget_released"] is True
        async with context.sessions() as db:
            assert await count_workspace_deployment_gpus(context.workload_id, db) == 0
        async with context.operation_connections.connect() as operations:
            assert await operations.fetchval("SELECT holder IS NULL AND closed_at IS NOT NULL FROM harness_operation_leases")
            assert await operations.fetchval("SELECT request_payload FROM harness_operations") == original_payload
            assert await operations.fetchval("SELECT count(*) FROM harness_provider_call_intent") == 0
            assert await operations.fetchval("SELECT count(*) FROM harness_allocation_resource") == 0
            assert await operations.fetchval("SELECT reservation_state FROM harness_approval_consumption") == "released"
            assert dict(await operations.fetchrow("SELECT * FROM harness_operation_leases")) == closed_lease
            with pytest.raises(UndefinedTableError):
                await operations.fetchval("SELECT count(*) FROM operation_settlement_receipts")
            with pytest.raises(InsufficientPrivilegeError):
                await operations.fetchval(f'SELECT count(*) FROM "{context.store_names[0]}".operation_settlement_receipts')
        async with context.domain_connections.connect() as domain:
            assert await domain.fetchval("SELECT state FROM operation_budget_reservations") == "released"
            receipt = await domain.fetchrow("SELECT * FROM operation_settlement_receipts")
            assert await domain.fetchval("SELECT count(*) FROM operation_settlement_receipts") == 1
            assert receipt["operation_id"] == created["operation_id"]
            assert receipt["claim_fence_token"] == closed_lease["fence_token"]
            assert receipt["reservation_id"] == await domain.fetchval("SELECT reservation_id FROM operation_budget_reservations")
            assert receipt["disposition"] == "released"
        return
    assert answers[0] == answers[1]
    assert answers[0]["cancellation_requested"] is True
    assert answers[0]["operation_state"] == (
        "running" if held else "cancelled"
    )
    assert answers[0]["cleanup_status"] == ("unconfirmed" if held else "not-required")
    if not held:
        assert answers[0]["status"] == "CancelledBeforeDispatch"
    async with context.sessions() as db:
        assert await count_workspace_deployment_gpus(context.workload_id, db) == (
            1 if held else 0
        )
    async with context.domain_connections.connect() as domain:
        assert await domain.fetchval(
            "SELECT state FROM operation_budget_reservations"
        ) == ("confirmed" if held else "released")
    async with context.operation_connections.connect() as operations:
        assert await operations.fetchval("SELECT count(*) FROM harness_operations") == 1
        assert (
            await operations.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent"
            )
            == 0
        )
        assert (
            await operations.fetchval(
                "SELECT count(*) FROM harness_allocation_resource"
            )
            == 0
        )

    if held:
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from app.config import settings
        from app.services.lifecycle_observation import LifecycleObservationService
        from app.services.operation_approvals import ApprovalDenied
        from harness_jobs.identity import OperationRefused

        monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
        async with context.operation_connections.connect() as operations:
            await operations.execute(
                "UPDATE harness_operations SET state='running' WHERE operation_id=$1",
                created["operation_id"],
            )
            await operations.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 hour' WHERE operation_id=$1",
                created["operation_id"],
            )
            selected = await operations.fetchrow(
                "SELECT version,fence_token FROM harness_operations JOIN harness_operation_leases USING(operation_id) WHERE operation_id=$1",
                created["operation_id"],
            )

        async def post(route, body):
            assert route == "/dispatch" and body["mode"] == "recovery"
            return {
                **body, "version": 1, "domain_org_id": body["org_id"],
                "adp_org_id": "adp-test", "status": "pending",
                "invocation_id": "observer", "principal": "observer#1",
                "not_after": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            }

        transport = SimpleNamespace(post=AsyncMock(side_effect=post))
        context.composition.dispatcher = OperationDispatcher(
            context.operation_connections.connect, transport,
            domain_connect=context.domain_connections.connect, enabled=False,
        )
        service = LifecycleObservationService(context.sessions, context.composition)
        async def snapshot():
            result = {}
            for name, pool, tables in (
                ("domain", context.domain_connections, ("operation_budget_reservations", "controller_deployment_operations")),
                ("operations", context.operation_connections, ("harness_operations", "harness_operation_leases", "harness_provider_call_intent")),
            ):
                async with pool.connect() as connection:
                    for table in tables:
                        result[name, table] = [dict(row) for row in await connection.fetch("SELECT * FROM " + table + " ORDER BY 1")]
            return result

        before = await snapshot()
        with context.actor(workspace_id=context.workload_id):
            result = await service.observe(
                str(context.workload_id), created["operation_id"],
                expected_version=selected["version"], expected_fence=selected["fence_token"],
            )
        assert result["observer_kind"] == "cancelled-registered-controller"
        assert await snapshot() == before
        transport.post.assert_awaited_once()
        transport.post.reset_mock()
        async with context.domain_connections.connect() as domain:
            endpoint = await domain.fetchval("SELECT endpoint FROM clusters")
            await domain.execute("UPDATE clusters SET endpoint='https://changed.invalid'")
        with context.actor(workspace_id=context.workload_id), pytest.raises((ApprovalDenied, OperationRefused)):
            await service.observe(
                str(context.workload_id), created["operation_id"],
                expected_version=selected["version"], expected_fence=selected["fence_token"],
            )
        transport.post.assert_not_awaited()
        assert await snapshot() == before

        # Restore only the disposable fixture mutation; recovery reads the same
        # current cluster binding that the public observation endpoint admitted.
        async with context.domain_connections.connect() as domain:
            await domain.execute("UPDATE clusters SET endpoint=$1", endpoint)
        from harness_jobs.identity import ResolvedPrincipal
        from superplane_executor.recovery import ScopedRecovery
        provider = SimpleNamespace(
            execution_pool=SimpleNamespace(acquire=context.operation_connections.connect),
            domain_pool=SimpleNamespace(acquire=context.domain_connections.connect),
        )
        recovery = ScopedRecovery(
            provider,
            principal=ResolvedPrincipal(str(context.org_id), str(context.workload_id), "authenticated-recovery-run#1", frozenset({"workspace:recover"})),
            operation_id=created["operation_id"],
        )
        # Advance only the plan reader's clock beyond the admitted immutable
        # deadline. Neither original payload nor database timestamps are renewed.
        from dataclasses import replace
        from harness_jobs.execution_rpc import ExecutionGrant
        from superplane_executor import plan as plan_module
        paid = await recovery._paid_operation()
        original_payload = paid.request_payload
        after_deadline = datetime.strptime(paid.request.parameters["registered_deadline_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) + timedelta(seconds=1)
        class AfterOriginalDeadline(datetime):
            @classmethod
            def now(cls, tz=None):
                return after_deadline if tz is not None else after_deadline.replace(tzinfo=None)
        monkeypatch.setattr(plan_module, "datetime", AfterOriginalDeadline)
        execution_principal = replace(paid.grant.principal, subject=paid.grant.lease.holder, permissions=frozenset({"workspace:provision"}))
        execution = replace(paid, grant=ExecutionGrant(execution_principal, paid.grant.lease))
        with pytest.raises(OperationRefused, match="registered workload deadline expired"):
            plan_module.Plan.read(execution, {})
        (recovered,) = await recovery.run()
        assert recovered.action == "cancellation_ready"
        async with context.operation_connections.connect() as operations:
            assert await operations.fetchval("SELECT holder IS NULL AND closed_at IS NULL FROM harness_operation_leases")
        with context.actor(workspace_id=context.workload_id):
            async with context.sessions() as db:
                closed = await cancel_batch(
                    context.workload_id, created["job_id"],
                    CancelWorkloadRequest(operation_id=created["operation_id"]),
                    context.api_request, context.org_id, db,
                )
        assert closed["operation_state"] == "cancelled"
        assert closed["status"] == "Failed"
        assert closed["observed_cost_micros"] is None
        async with context.operation_connections.connect() as operations:
            assert await operations.fetchval("SELECT holder IS NULL AND closed_at IS NOT NULL FROM harness_operation_leases")
            assert await operations.fetchval("SELECT count(*) FROM harness_operations WHERE state IN ('pending','running') OR cleanup_required") == 0
            assert await operations.fetchval("SELECT count(*) FROM harness_provider_call_intent") == 0
            assert await operations.fetchval("SELECT reservation_state FROM harness_approval_consumption") == "retained"
        async with context.domain_connections.connect() as domain:
            assert await domain.fetchval("SELECT state FROM operation_budget_reservations") == "retained"
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("native_quiescence_test", Path(__file__).resolve().parents[3] / "installation/native_quiescence.py")
        quiescence = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(quiescence)
        async with context.domain_connections.connect() as domain, context.operation_connections.connect() as operations:
            report = await quiescence.check(domain, operations, {
                "domain_schema": context.store_names[0], "operation_schema": context.store_names[1],
                "org_id": str(context.org_id), "adp_org_id": "adp-test",
            })
        assert not any(report["counts"].values())
        async with context.operation_connections.connect() as operations:
            assert await operations.fetchval("SELECT request_payload FROM harness_operations") == original_payload
