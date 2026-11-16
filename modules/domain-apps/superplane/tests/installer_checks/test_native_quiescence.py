"""Stale labels never substitute for closed native and settled budget evidence."""

import copy
import hashlib
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import pytest_asyncio

from installation import adapter_staging, lifecycle_worker, native_quiescence
from installation.config import LABEL, Refusal


def rows(status="Provisioning", state="unknown"):
    from harness_jobs.identity import OperationRequest, encode_payload, payload_digest

    identity = {
        "operation_id": "operation-1",
        "org_id": "org-1",
        "workspace_id": "workspace-1",
    }
    job = {"job_id": "job-1", "attempt_id": "attempt-1"}
    limits = {
        "max_resource_units": 1,
        "max_runtime_seconds": 3600,
        "max_cost_micros": 100,
    }
    now = datetime.now(UTC)
    claim = {"holder": "original-worker", "attempt_id": "claim-1", "fence_token": 4}
    request = OperationRequest(
        action="provision" if status == "Provisioning" else "teardown",
        idempotency_key="original-request",
        parameters={},
    )
    payload = {"action": request.action, "request_payload": encode_payload(request)}
    accounting = {
        **identity,
        **job,
        "version": 1,
        "action": state,
        "claim": claim,
        "budget": "retain",
    }
    encoded = native_quiescence.canonical(accounting)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    receipt_id = "recovery:" + digest
    return {
        "workspaces": {
            "id": identity["workspace_id"],
            "org_id": identity["org_id"],
            "status": status,
            "provisioning_operation_id": identity["operation_id"]
            if status == "Provisioning"
            else "original-provision",
            "teardown_operation_id": identity["operation_id"]
            if status == "Teardown"
            else None,
        },
        "harness_operations": {
            **identity,
            **job,
            **payload,
            "plan_digest": payload_digest(request),
            "state": state,
            "cleanup_required": False,
            "version": 3,
        },
        "harness_operation_leases": {
            **identity,
            "closed_at": now,
            "holder": None,
            "closed_holder": claim["holder"],
            "closed_attempt_id": claim["attempt_id"],
            "fence_token": claim["fence_token"],
        },
        "harness_dispatch_outbox": {
            **identity,
            **job,
            **payload,
            "delivered_at": now - timedelta(minutes=1),
            "abandoned_at": None,
        },
        "harness_approval_consumption": {
            **identity,
            **job,
            **limits,
            "reservation_id": "reservation-1",
            "reservation_state": "confirmed",
            "plan_digest": payload_digest(request),
        },
        "harness_recovery_settlements": {
            **identity,
            **job,
            "receipt_id": receipt_id,
            "claim_holder": claim["holder"],
            "claim_attempt_id": claim["attempt_id"],
            "claim_fence_token": claim["fence_token"],
            "accounting": encoded,
            "payload_digest": digest,
            "delivered_at": now + timedelta(seconds=2),
        },
        "operation_settlement_receipts": {
            "operation_id": identity["operation_id"],
            "receipt_id": receipt_id,
            "claim_fence_token": claim["fence_token"],
            "reservation_id": "reservation-1",
            "payload_json": encoded,
            "payload_digest": digest,
            "disposition": "retained",
            "accepted_at": now + timedelta(seconds=1),
        },
        "operation_budget_reservations": {
            "org_id": identity["org_id"],
            "workspace_id": identity["workspace_id"],
            **job,
            **limits,
            "reservation_id": "reservation-1",
            "state": "retained",
        },
    }


def classify(value):
    workspace = dict(value["workspaces"])
    workspace["linked_operation_id"] = (
        workspace["provisioning_operation_id"]
        if workspace["status"] == "Provisioning"
        else workspace["teardown_operation_id"]
    )
    return native_quiescence.closed_projection(
        workspace,
        *(
            value[key]
            for key in (
                "harness_operations",
                "harness_operation_leases",
                "harness_dispatch_outbox",
                "harness_approval_consumption",
                "harness_recovery_settlements",
                "operation_settlement_receipts",
                "operation_budget_reservations",
            )
        ),
    )


@pytest.mark.parametrize("status", ["Provisioning", "Teardown"])
@pytest.mark.parametrize("state", ["succeeded", "failed", "cancelled", "unknown"])
def test_closed_settled_projection_is_dormant_without_changing_outcome(status, state):
    value = rows(status, state)
    before = copy.deepcopy(value)
    result = classify(value)
    assert result["projection_status"] == status and result["operation_state"] == state
    assert result["budget_state"] == "retained"
    assert value == before
    assert "workspace_ready" not in result and "activation" not in result


@pytest.mark.parametrize(
    "table,key,value",
    [
        ("harness_operations", "state", "running"),
        ("harness_operations", "cleanup_required", True),
        ("harness_operations", "org_id", "other"),
        ("harness_operations", "action", "teardown"),
        ("harness_operation_leases", "closed_at", None),
        ("harness_operation_leases", "holder", "active-worker"),
        ("harness_operation_leases", "workspace_id", "other"),
        ("harness_operation_leases", "fence_token", 5),
        ("harness_operation_leases", "closed_holder", "other"),
        ("harness_dispatch_outbox", "delivered_at", None),
        ("harness_dispatch_outbox", "attempt_id", "other"),
        ("harness_approval_consumption", "plan_digest", "0" * 64),
        ("harness_approval_consumption", "reservation_state", "reserved"),
        ("harness_recovery_settlements", "delivered_at", None),
        ("harness_recovery_settlements", "claim_attempt_id", "other"),
        ("harness_recovery_settlements", "receipt_id", "other"),
        ("operation_settlement_receipts", "accepted_at", None),
        ("operation_settlement_receipts", "payload_digest", "0" * 64),
        ("operation_settlement_receipts", "claim_fence_token", 3),
        ("operation_budget_reservations", "state", "released"),
        ("operation_budget_reservations", "state", "reserved"),
        ("operation_budget_reservations", "max_cost_micros", 101),
        ("operation_budget_reservations", "reservation_id", "other"),
    ],
)
def test_active_missing_or_mismatched_authority_stays_blocked(table, key, value):
    records = rows()
    records[table][key] = value
    with pytest.raises(ValueError):
        classify(records)


@pytest.mark.parametrize("table", list(rows())[1:])
def test_missing_authority_record_is_not_a_dormant_workspace(table):
    records = rows()
    records[table] = None
    with pytest.raises(ValueError):
        classify(records)


def test_abandoned_original_outbox_remains_nondeliverable():
    records = rows()
    records["harness_dispatch_outbox"]["abandoned_at"] = datetime.now(UTC)
    records["harness_dispatch_outbox"]["delivered_at"] = None
    assert classify(records)["operation_state"] == "unknown"


@pytest.mark.parametrize("state", ["confirmed", "retained", "released"])
@pytest.mark.parametrize("budget_state", ["confirmed", "retained"])
def test_shared_confirmation_and_later_native_budget_confirmation_stay_committed(
    state, budget_state
):
    records = rows()
    records["harness_approval_consumption"]["reservation_state"] = state
    records["operation_budget_reservations"]["state"] = budget_state
    before = copy.deepcopy(records)
    result = classify(records)
    assert result["settlement_disposition"] == "retained"
    assert result["budget_state"] == budget_state
    assert records == before


@pytest.mark.parametrize(
    "key", ["operation_id", "org_id", "workspace_id", "job_id", "attempt_id"]
)
def test_self_consistent_receipt_for_other_identity_still_refuses(key):
    records = rows()
    shared = records["harness_recovery_settlements"]
    accepted = records["operation_settlement_receipts"]
    accounting = json.loads(shared["accounting"])
    accounting[key] = "other"
    encoded = native_quiescence.canonical(accounting)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    shared.update(
        accounting=encoded, payload_digest=digest, receipt_id="recovery:" + digest
    )
    accepted.update(
        payload_json=encoded, payload_digest=digest, receipt_id="recovery:" + digest
    )
    with pytest.raises(ValueError):
        classify(records)


def installer(native=True):
    doc = {
        "kind": "Deployment",
        "metadata": {"name": "superplane-api", "labels": {LABEL: "owner"}},
    }
    env = {
        "namespace": "superplane",
        "org_id": "org-1",
        "adp_org_id": "tenant",
        "database": {"schema": "domain"},
    }
    if native:
        env["paid_worker"] = {
            "mode": "native-lifecycle",
            "operation_schema": "operations",
        }
    counts = {
        key: 0
        for key in (
            "harness_operations",
            "harness_operation_leases",
            "harness_dispatch_outbox",
            "workspaces",
            "deployments",
        )
    }
    report = {
        "version": 1,
        "org_id": "org-1",
        "adp_org_id": "tenant",
        "counts": counts,
        "dormant_workspaces": [classify(rows())],
        "database_row_mutations": False,
    }
    return SimpleNamespace(
        env=env,
        docs=[doc],
        existing=Mock(return_value=doc),
        owner="owner",
        json=lambda value: value,
        kube=Mock(return_value=report if native else counts),
        receipt={},
        save=Mock(),
    )


@pytest.mark.parametrize("shared", [False, True])
def test_native_read_is_bracketed_by_fresh_protected_proofs(monkeypatch, shared):
    selected = installer()
    proof = Mock()
    monkeypatch.setattr(lifecycle_worker, "proof", proof)
    adapter_staging.require_quiescent(selected, shared=shared)
    assert proof.call_args_list == [
        ((selected, "quiescent"),),
        ((selected, "quiescent"),),
    ]
    assert (
        selected.receipt["adapter_quiescence"]["dormant_native_workspaces"][0][
            "operation_state"
        ]
        == "unknown"
    )
    assert "app.composition import compose" in selected.kube.call_args.args[-1]
    assert (
        json.loads(selected.kube.call_args.kwargs["data"])["operation_schema"]
        == "operations"
    )


@pytest.mark.parametrize("native", [False, True])
def test_other_admitted_domain_work_still_refuses(monkeypatch, native):
    selected = installer(native)
    value = selected.kube.return_value
    (value["counts"] if native else value)["deployments"] = 1
    monkeypatch.setattr(lifecycle_worker, "proof", Mock())
    with pytest.raises(Refusal, match="outstanding admitted or active work"):
        adapter_staging.require_quiescent(selected)
    selected.save.assert_not_called()


@pytest.fixture(scope="module")
def postgres(tmp_path_factory):
    if importlib.util.find_spec("pgserver") is None:
        pytest.skip("requires disposable pgserver, installed by domain CI")
    import pgserver

    server = pgserver.get_server(tmp_path_factory.mktemp("native-quiescence-pg"))
    try:
        yield server.get_uri()
    finally:
        server.cleanup()


@pytest_asyncio.fixture
async def stores(postgres):
    import asyncpg

    admin = await asyncpg.connect(postgres)
    domain_schema, operation_schema = "d_" + uuid4().hex, "o_" + uuid4().hex
    for schema in (domain_schema, operation_schema):
        await admin.execute(f'CREATE SCHEMA "{schema}"')
    records = rows()
    # Nullable production fields need an explicit type; all other types derive
    # from the real request/receipt fixture, not a fake SQL interpreter.
    for table, record in records.items():
        schema = operation_schema if table.startswith("harness_") else domain_schema

        def sql_type(key, value):
            if key.endswith("_at"):
                return "timestamptz"
            return (
                "boolean"
                if type(value) is bool
                else "bigint"
                if type(value) is int
                else "text"
            )

        columns = ",".join(
            '"' + key + '" ' + sql_type(key, value) for key, value in record.items()
        )
        await admin.execute(f'CREATE TABLE "{schema}"."{table}" ({columns})')
        parameters = ",".join("$" + str(i + 1) for i in range(len(record)))
        await admin.execute(
            f'INSERT INTO "{schema}"."{table}" VALUES({parameters})', *record.values()
        )
    await admin.execute(
        f'CREATE TABLE "{domain_schema}".organizations(id text, adp_org_id text)'
    )
    await admin.execute(
        f'INSERT INTO "{domain_schema}".organizations VALUES($1,$2)', "org-1", "tenant"
    )
    domain = await asyncpg.connect(
        postgres, server_settings={"search_path": domain_schema}
    )
    operations = await asyncpg.connect(
        postgres, server_settings={"search_path": operation_schema}
    )
    expected = {
        "org_id": "org-1",
        "adp_org_id": "tenant",
        "domain_schema": domain_schema,
        "operation_schema": operation_schema,
    }
    try:
        yield domain, operations, expected
    finally:
        await domain.close()
        await operations.close()
        for schema in (domain_schema, operation_schema):
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


@pytest.mark.asyncio
async def test_actual_two_store_read_preserves_projection_and_budget(stores):
    domain, operations, expected = stores
    before = await domain.fetchrow("SELECT * FROM workspaces")
    report = await native_quiescence.check(domain, operations, expected)
    assert report["counts"] == {key: 0 for key in report["counts"]}
    assert report["dormant_workspaces"][0]["closed_fence"] == 4
    assert await domain.fetchrow("SELECT * FROM workspaces") == before
    assert (
        await domain.fetchval("SELECT state FROM operation_budget_reservations")
        == "retained"
    )


@pytest.mark.parametrize(
    "store,sql",
    [
        ("domain", "UPDATE workspaces SET provisioning_operation_id=NULL"),
        ("domain", "UPDATE workspaces SET provisioning_operation_id='other'"),
        ("domain", "UPDATE workspaces SET org_id='other'"),
        ("domain", "UPDATE workspaces SET teardown_operation_id='other'"),
        ("domain", "DELETE FROM operation_settlement_receipts"),
        ("domain", "UPDATE operation_budget_reservations SET state='released'"),
        ("operations", "UPDATE harness_operations SET state='pending'"),
        ("operations", "UPDATE harness_operations SET cleanup_required=true"),
        ("operations", "UPDATE harness_operation_leases SET closed_at=NULL"),
        ("operations", "UPDATE harness_operation_leases SET fence_token=5"),
        ("operations", "UPDATE harness_recovery_settlements SET delivered_at=NULL"),
        ("operations", "UPDATE harness_dispatch_outbox SET delivered_at=NULL"),
    ],
)
@pytest.mark.asyncio
async def test_actual_missing_or_active_links_refuse(stores, store, sql):
    domain, operations, expected = stores
    await (domain if store == "domain" else operations).execute(sql)
    with pytest.raises(ValueError):
        await native_quiescence.check(domain, operations, expected)


@pytest.mark.asyncio
async def test_database_enforces_read_only_check(stores):
    import asyncpg

    domain, operations, expected = stores

    class AttemptedWrite:
        def transaction(self, **kwargs):
            return domain.transaction(**kwargs)

        async def fetchval(self, query, *args):
            await domain.execute("UPDATE workspaces SET status='active'")
            return await domain.fetchval(query, *args)

    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
        await native_quiescence.check(AttemptedWrite(), operations, expected)
    assert await domain.fetchval("SELECT status FROM workspaces") == "Provisioning"
