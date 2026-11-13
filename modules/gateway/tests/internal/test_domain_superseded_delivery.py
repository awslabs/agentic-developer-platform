# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""A consumed retry's older execution delivery must not starve its observer."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from src.internal import domain_operation_dispatch as dispatcher
from src.internal import domain_provider_recovery as owner
from src.internal.domain_operation_runtime import tasks
from src.internal.domain_operation_store import binding_for
from tests.internal.test_domain_provider_recovery import (
    interrupted as interrupted,
)
from tests.internal.test_domain_provider_recovery import (
    kubernetes as kubernetes,
)
from tests.internal.test_domain_provider_recovery import (
    paid as paid,
)
from tests.internal.test_domain_provider_recovery import (
    pg_server as pg_server,
)
from tests.internal.test_domain_provider_recovery import (
    pg_url as pg_url,
)
from tests.internal.test_domain_provider_recovery import (
    recovery as recovery,
)
from tests.internal.test_domain_provider_recovery import (
    store as store,
)
from tests.internal.test_domain_provider_recovery import (
    unstarted as unstarted,
)
from tests.internal.test_paid_domain_operation_postgres import ORG, start


@pytest.fixture
async def superseded(unstarted, monkeypatch):
    paid, body, *_ = unstarted
    assert (await paid.post("/recover-unstarted-planning", body, role="producer")).status_code == 200
    paid.kubernetes[1].update(uid="pod-retry-execution", token_uid="pod-retry-execution")
    dispatched, credential = await start(paid)
    result = await paid.post("/lease", {"operation_id": body["operation_id"]}, credential=credential)
    assert result.status_code == 200, result.text
    invocation = dispatched["invocation_id"]
    item = next(
        row
        for row in paid.store.client.scan(TableName=paid.store.table)["Items"]
        if row["sk"]["S"].startswith("DOMAIN_OPERATION#") and json.loads(row["mapping"]["S"])["envelope"]["message_id"] == invocation
    )
    envelope = json.loads(item["mapping"]["S"])["envelope"]
    # Isolated PostgreSQL: represent the next native claim, without issuing a
    # new recovery receipt covering this execution. Its real acquire audit stays.
    async with paid.connect() as connection:
        await connection.execute(
            "UPDATE harness_operation_leases SET fence_token=fence_token+1,holder='newer-native-holder',"
            "attempt_id='newer-native-holder',expires_at=clock_timestamp()-interval '1 second'"
        )
    future = datetime.now(UTC) + timedelta(hours=2)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    monkeypatch.setattr(owner, "datetime", Clock)
    paid.sqs.purge_queue(QueueUrl=paid.queue)  # Test queue only.
    return paid, envelope, item, future


@pytest.mark.parametrize(
    "fault",
    [None, "no-audit", "denied-audit", "current-holder", "same-fence", "live-grant", "missing-mapping", "approval", "envelope", "no-workload"],
)
async def test_expired_acquired_delivery_needs_exact_supersession(superseded, fault):
    paid, envelope, item, future = superseded
    invocation = envelope["message_id"]
    principal = invocation + "#1"
    async with paid.connect() as connection:
        if fault == "no-audit":
            await connection.execute("DELETE FROM harness_execution_audit WHERE actor=$1", principal)
        elif fault == "denied-audit":
            await connection.execute("UPDATE harness_execution_audit SET allowed=false WHERE actor=$1", principal)
        elif fault == "current-holder":
            await connection.execute("UPDATE harness_operation_leases SET holder=$1", principal)
        elif fault == "same-fence":
            await connection.execute("UPDATE harness_operation_leases SET fence_token=fence_token-1")
    if fault == "live-grant":
        grant = paid.store._read("TENANT#tenant", "GRANT#" + principal)
        grant["expires_at"] = {"S": (future + timedelta(hours=1)).isoformat()}
        paid.store.client.put_item(TableName=paid.store.table, Item=grant)
    elif fault == "missing-mapping":
        paid.store.client.delete_item(TableName=paid.store.table, Key={k: item[k] for k in ("pk", "sk")})
    elif fault in {"approval", "envelope"}:
        mapping = json.loads(item["mapping"]["S"])
        if fault == "approval":
            mapping["approval_id"] = "another-approval"
        else:
            mapping["envelope"]["persona"] = "another-persona"
        item["mapping"]["S"] = json.dumps(mapping)
        paid.store.client.put_item(TableName=paid.store.table, Item=item)
    elif fault == "no-workload":
        raw = paid.store._read("TENANT#tenant", "EXEC#" + invocation)
        raw.pop("workload_binding")
        paid.store.client.put_item(TableName=paid.store.table, Item=raw)
    native_tables = (
        "harness_operations",
        "harness_operation_leases",
        "harness_provider_retries",
        "harness_provider_call_intent",
        "harness_approval_consumption",
        "operation_budget_reservations",
    )

    async def snapshot():
        async with paid.connect() as connection:
            return {table: [dict(r) for r in await connection.fetch("SELECT * FROM " + table)] for table in native_tables}

    before = await snapshot()
    authority = paid.store.client.scan(TableName=paid.store.table)["Items"]
    assert await owner.recovered_delivery(binding_for("superplane", ORG), envelope, paid.store) is (fault is None)
    assert await snapshot() == before
    assert paid.store.client.scan(TableName=paid.store.table)["Items"] == authority


async def fresh_recovery(paid, future, monkeypatch):
    # The recovery being admitted must be fresh at the same clock used to prove
    # its predecessor expired. Keep its real immutable mapping and grant paired.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    with monkeypatch.context() as patch:
        patch.setattr(dispatcher, "datetime", Clock)
        return await paid.post("/dispatch", {**paid.body, "mode": "recovery"}, role="producer")


async def test_obsolete_execution_is_archived_before_assigning_native_observer(superseded, monkeypatch):
    paid, envelope, _, future = superseded
    paid.sqs.send_message(QueueUrl=paid.queue, MessageBody=json.dumps(envelope))
    response = await fresh_recovery(paid, future, monkeypatch)
    assert response.status_code == 200, response.text
    fresh = response.json()["invocation_id"]
    paid.kubernetes[1].update(uid="pod-observer", token_uid="pod-observer")
    response = await paid.post("/task/acquire")
    assert response.status_code == 200, response.text
    assert json.loads(response.json()["body"])["message_id"] == fresh
    journal = tasks(paid.runtime, binding_for("superplane", ORG)).read("pod-observer")
    assert len(journal["discarded_acknowledgements"]) == 1
    archive = paid.store._read("PODTASK#pod-observer", "DISCARDED#" + journal["discarded_acknowledgements"][0])
    assert archive["invocation_id"] == {"S": envelope["message_id"]}
    assert archive["sqs_http_status"] == {"N": "200"}
    assert paid.store._read("POD#pod-observer", "BINDING") is None


@pytest.fixture
async def expired_current(superseded):
    paid, envelope, item, future = superseded
    principal = envelope["message_id"] + "#1"
    async with paid.connect() as connection:
        fence = await connection.fetchval(
            "SELECT fence_token FROM harness_execution_audit WHERE event='lease.acquire' AND actor=$1 AND allowed=true", principal
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET fence_token=$1,holder=$2,attempt_id=$2,expires_at=clock_timestamp()-interval '1 second'",
            fence,
            principal,
        )
    return paid, envelope, item, future


@pytest.mark.parametrize("fault", [None, "live-lease", "live-grant", "wrong-attempt", "wrong-holder", "closed-lease"])
async def test_expired_current_delivery_does_not_close_or_change_native_authority(expired_current, fault):
    paid, envelope, _, future = expired_current
    async with paid.connect() as connection:
        if fault == "live-lease":
            await connection.execute("UPDATE harness_operation_leases SET expires_at=$1", future + timedelta(hours=1))
        elif fault == "wrong-attempt":
            await connection.execute("UPDATE harness_operation_leases SET attempt_id='another-attempt'")
        elif fault == "wrong-holder":
            await connection.execute("UPDATE harness_operation_leases SET holder='another-holder'")
        elif fault == "closed-lease":
            await connection.execute("UPDATE harness_operation_leases SET closed_at=clock_timestamp()")
    if fault == "live-grant":
        grant = paid.store._read("TENANT#tenant", "GRANT#" + envelope["message_id"] + "#1")
        grant["expires_at"] = {"S": (future + timedelta(hours=1)).isoformat()}
        paid.store.client.put_item(TableName=paid.store.table, Item=grant)

    async def snapshot():
        async with paid.connect() as connection:
            return {
                table: [dict(row) for row in await connection.fetch("SELECT * FROM " + table)]
                for table in (
                    "harness_operations",
                    "harness_operation_leases",
                    "harness_provider_retries",
                    "harness_provider_call_intent",
                    "harness_approval_consumption",
                    "operation_budget_reservations",
                )
            }

    before = await snapshot()
    authority = paid.store.client.scan(TableName=paid.store.table)["Items"]
    assert await owner.recovered_delivery(binding_for("superplane", ORG), envelope, paid.store) is (fault is None)
    assert await snapshot() == before
    assert paid.store.client.scan(TableName=paid.store.table)["Items"] == authority


async def test_current_expired_execution_does_not_starve_its_recovery(expired_current, monkeypatch):
    paid, envelope, _, future = expired_current
    paid.sqs.send_message(QueueUrl=paid.queue, MessageBody=json.dumps(envelope))
    dispatched = await fresh_recovery(paid, future, monkeypatch)
    assert dispatched.status_code == 200, dispatched.text
    paid.kubernetes[1].update(uid="pod-current-observer", token_uid="pod-current-observer")
    async with paid.connect() as connection:
        before = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    result = await paid.post("/task/acquire")
    assert result.status_code == 200, result.text
    assert json.loads(result.json()["body"])["message_id"] == dispatched.json()["invocation_id"]
    journal = tasks(paid.runtime, binding_for("superplane", ORG)).read("pod-current-observer")
    assert len(journal["discarded_acknowledgements"]) == 1
    archived = paid.store._read("PODTASK#pod-current-observer", "DISCARDED#" + journal["discarded_acknowledgements"][0])
    assert archived["invocation_id"] == {"S": envelope["message_id"]}
    assert archived["sqs_http_status"] == {"N": "200"}
    assert paid.store._read("POD#pod-current-observer", "BINDING") is None
    async with paid.connect() as connection:
        assert dict(await connection.fetchrow("SELECT * FROM harness_operation_leases")) == before


@pytest.fixture
async def unused_recovery(superseded):
    paid, _, _, future = superseded
    response = await paid.post("/dispatch", {**paid.body, "mode": "recovery"}, role="producer")
    assert response.status_code == 200, response.text
    invocation = response.json()["invocation_id"]
    grant = paid.store.authority.load_grant(principal=invocation + "#1", tenant_id="tenant")
    item = paid.store._read("TENANT#tenant", "DOMAIN_OPERATION#" + grant.authority.reference_id.split(":", 1)[1])
    return paid, json.loads(item["mapping"]["S"])["envelope"], item, future


@pytest.mark.parametrize("fault", [None, "bound", "active", "holder", "live-grant", "missing-mapping", "approval", "plan", "envelope", "audit"])
async def test_expired_unused_recovery_requires_original_unbound_mapping(unused_recovery, fault):
    paid, envelope, item, future = unused_recovery
    invocation = envelope["message_id"]
    if fault in {"bound", "active"}:
        raw = paid.store._read("TENANT#tenant", "EXEC#" + invocation)
        raw["workload_binding" if fault == "bound" else "status"] = {"S": "bound-worker" if fault == "bound" else "active"}
        paid.store.client.put_item(TableName=paid.store.table, Item=raw)
    elif fault == "holder":
        async with paid.connect() as connection:
            await connection.execute("UPDATE harness_operation_leases SET holder=$1", invocation + "#1")
    elif fault == "live-grant":
        raw = paid.store._read("TENANT#tenant", "GRANT#" + invocation + "#1")
        raw["expires_at"] = {"S": (future + timedelta(hours=1)).isoformat()}
        paid.store.client.put_item(TableName=paid.store.table, Item=raw)
    elif fault == "missing-mapping":
        paid.store.client.delete_item(TableName=paid.store.table, Key={key: item[key] for key in ("pk", "sk")})
    elif fault in {"approval", "plan", "envelope"}:
        value = json.loads(item["mapping"]["S"])
        if fault == "envelope":
            value["envelope"]["persona"] = "another-persona"
        else:
            value["approval_id" if fault == "approval" else "plan_digest"] = "changed"
        item["mapping"]["S"] = json.dumps(value)
        paid.store.client.put_item(TableName=paid.store.table, Item=item)
    elif fault == "audit":
        async with paid.connect() as connection:
            await connection.execute("UPDATE harness_execution_audit SET actor=$1 WHERE allowed", invocation + "#1")

    async def snapshot():
        async with paid.connect() as connection:
            return {
                table: [dict(row) for row in await connection.fetch("SELECT * FROM " + table)]
                for table in (
                    "harness_operations",
                    "harness_operation_leases",
                    "harness_provider_retries",
                    "harness_provider_call_intent",
                    "harness_approval_consumption",
                    "operation_budget_reservations",
                )
            }

    before = await snapshot()
    authority = paid.store.client.scan(TableName=paid.store.table)["Items"]
    assert await owner.recovered_delivery(binding_for("superplane", ORG), envelope, paid.store) is (fault is None)
    assert await snapshot() == before
    assert paid.store.client.scan(TableName=paid.store.table)["Items"] == authority


async def test_expired_unbound_recovery_is_discarded_before_its_fresh_successor(unused_recovery, monkeypatch):
    paid, envelope, _, future = unused_recovery
    response = await fresh_recovery(paid, future, monkeypatch)
    assert response.status_code == 200, response.text
    fresh = response.json()["invocation_id"]
    assert fresh != envelope["message_id"]
    paid.kubernetes[1].update(uid="fresh-observer", token_uid="fresh-observer")
    result = await paid.post("/task/acquire")
    assert result.status_code == 200, result.text
    assert json.loads(result.json()["body"])["message_id"] == fresh
    task = tasks(paid.runtime, binding_for("superplane", ORG)).read("fresh-observer")
    assert len(task["discarded_acknowledgements"]) == 1
    assert paid.store._read("POD#fresh-observer", "BINDING") is None
