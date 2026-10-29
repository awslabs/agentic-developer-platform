# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Fresh review, native closure, acquisition proof and dispatch agree end to end."""

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from src.internal.domain_bootstrap_recovery import read_evidence as protected_read
from tests.internal.test_domain_bootstrap_retry import bootstrap_interrupted as bootstrap_interrupted
from tests.internal.test_domain_bootstrap_retry import denied_bootstrap as denied_bootstrap
from tests.internal.test_domain_bootstrap_retry import unstarted_bootstrap as unstarted_bootstrap
from tests.internal.test_domain_bootstrap_retry_registrar import acquisition_row, registrar_row
from tests.internal.test_domain_bootstrap_runtime import amendment, review
from tests.internal.test_domain_dispatch_reauthorization import recovery as recovery
from tests.internal.test_paid_domain_operation_postgres import kubernetes as kubernetes
from tests.internal.test_paid_domain_operation_postgres import paid as paid
from tests.internal.test_paid_domain_operation_postgres import pg_server as pg_server
from tests.internal.test_paid_domain_operation_postgres import pg_url as pg_url
from tests.internal.test_paid_domain_operation_postgres import store as store


@pytest.fixture
async def settled_bootstrap(denied_bootstrap, monkeypatch):
    from harness_jobs.identity import ResolvedPrincipal
    from harness_jobs.recovery import sweep_scoped_expired_leases
    from harness_jobs.settled_bootstrap import digest, read, review_terms

    from src.internal import domain_bootstrap_recovery as bootstrap
    from src.internal.domain_operation_dispatch import paid_operation
    from src.internal.domain_operation_store import binding_for
    from src.shared.domain_bootstrap_boundary import qualified_source

    paid, body, evidence, old = denied_bootstrap
    row = registrar_row(old)
    plan = json.loads(row["plan_json"])
    plan["grants"][2].update(actor="registrar", lifetime="resource")
    plan["grants"][2]["body"].update(apiVersion="v1", metadata={"name": "superplane-system"})
    row["plan_json"] = json.dumps(plan)
    row = acquisition_row(row, complete=True)
    monkeypatch.setattr(bootstrap, "operation_connect", paid.connect)

    async def retained(connection, lease, result):
        operation = await connection.fetchrow("SELECT * FROM harness_operations")
        accounting = {
            "action": "unknown",
            "budget": "retain",
            "release_permitted": False,
            "partial_lifecycle": {
                "phase": "bootstrap-workspace",
                "workflow_complete": False,
                "source_artifact_id": "f" * 64,
                "authority_generations": [{"generation": row["generation"], "claim": row["claim"], "plan_sha256": digest(row["plan_json"])}],
            },
        }
        await connection.execute(
            "INSERT INTO harness_recovery_settlements(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
            "claim_holder,claim_attempt_id,claim_fence_token,payload_digest,accounting) "
            "VALUES('closed-fixture',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)",
            operation["operation_id"],
            operation["org_id"],
            operation["workspace_id"],
            operation["job_id"],
            operation["attempt_id"],
            lease.holder,
            lease.attempt_id,
            lease.fence_token,
            "a" * 64,
            json.dumps(accounting),
        )

    async with paid.connect() as connection:
        await connection.execute("DELETE FROM workspace_bootstrap_authority")
        await connection.execute(
            "INSERT INTO workspace_bootstrap_authority VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            *[
                row[k]
                for k in ("workspace_id", "operation_id", "org_id", "cluster_arn", "generation", "claim", "revoked", "plan_json", "progress_json")
            ],
        )
        result = await sweep_scoped_expired_leases(
            connection,
            principal=ResolvedPrincipal(body["org_id"], body["workspace_id"], "observer", frozenset({"workspace:recover"})),
            max_reconcile_attempts=1,
            on_settled=retained,
        )
        assert result.results[0].action == "unknown"
        await connection.execute("UPDATE harness_recovery_settlements SET delivered_at=clock_timestamp()")
        operation = dict(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
        call = dict(await connection.fetchrow("SELECT * FROM harness_provider_call_intent"))
        closure = await read(connection, operation, lease, call)
        body["expected_version"] = operation["version"]
        await connection.execute("UPDATE operation_reauthorizations SET expected_version=$1", operation["version"])
    binding = binding_for("superplane", body["org_id"])
    operation = await paid_operation(binding, body["operation_id"])
    observed = await bootstrap.registrar_snapshot(binding, operation, call["idempotency_key"], call["fence_token"], acquisition=True)
    image = "qualified@sha256:9fd2a13be7c5e147fe00cf5433fcd792ab751d27cd5ce86206c1d9bc326212bb"
    qualified = qualified_source(image)
    evidence.pop("denied_grant")
    evidence.pop("denial_source_hashes")
    evidence.update(
        evidence_kind="bootstrap-acquisition-revoked-v1",
        settled_bootstrap=closure,
        source_acquired_at=closure["source_audit"]["recorded_at"],
        source_image=image,
        source_revision=qualified["revision"],
        source_hashes=qualified["hashes"],
        revoked_bootstrap=observed["revoked_bootstrap"],
    )
    await review(paid, review_terms(closure, amendment()))
    return paid, body, evidence


@pytest.mark.parametrize("fault", [None, "legacy-route", "foreign-closure", "changed-journal", "different-review", "original-phase"])
async def test_settled_boundary_is_approved_and_dispatched_for_three_hours(settled_bootstrap, fault):
    paid, body, evidence = settled_bootstrap
    async with paid.connect() as connection:
        original = dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption"))
        closed = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
        if fault == "foreign-closure":
            evidence["settled_bootstrap"]["operation"]["workspace_id"] = "foreign"
        elif fault == "changed-journal":
            await connection.execute("UPDATE workspace_bootstrap_authority SET claim=$1", "f" * 64)
        elif fault == "different-review":
            terms = json.loads(await connection.fetchval("SELECT amendment_json FROM operation_reauthorizations"))
            terms["closure_sha256"] = "0" * 64
            await connection.execute("UPDATE operation_reauthorizations SET amendment_json=$1", json.dumps(terms))
        elif fault == "original-phase":
            await connection.execute("UPDATE harness_operations SET state='failed'")
    result = await paid.post("/recover-unstarted-bootstrap" if fault == "legacy-route" else "/recover-settled-bootstrap", body, role="producer")
    if fault:
        assert result.status_code in {403, 409}, result.text
        async with paid.connect() as connection:
            assert not await connection.fetchval("SELECT count(*) FROM harness_provider_retries")
            assert dict(await connection.fetchrow("SELECT * FROM harness_operation_leases")) == closed
        return
    assert result.status_code == 200, result.text
    dispatched = await paid.post("/dispatch", paid.body, role="producer")
    assert dispatched.status_code == 200, dispatched.text
    remaining = (datetime.fromisoformat(dispatched.json()["not_after"].replace("Z", "+00:00")) - datetime.now(UTC)).total_seconds()
    assert 10000 < remaining <= 10800
    async with paid.connect() as connection:
        proof = json.loads(await connection.fetchval("SELECT proof FROM harness_provider_retries"))
        assert proof["settled_bootstrap"] == evidence["settled_bootstrap"]
        assert proof["runtime_amendment"] == amendment()
        assert dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption")) == original


@pytest.mark.parametrize("race", [None, "changed-child", "appended-child"])
async def test_settled_recovery_consumes_successor_once_and_rereads_full_chain(settled_bootstrap, monkeypatch, race):
    from src.internal import domain_bootstrap_recovery as bootstrap
    from src.shared import domain_bootstrap_evidence as contract

    paid, body, fresh = settled_bootstrap
    fresh["source_audit"]["log_group"] = "original-logs"
    base = copy.deepcopy(fresh)
    now = datetime.now(UTC)
    base.update(checked_at=(now - timedelta(hours=2)).isoformat(), expires_at=(now - timedelta(hours=1)).isoformat())
    successor = contract.renew(fresh, base)

    def item(value):
        return {"record_id": {"S": value["record_id"]}, "document": {"S": contract.canonical(value)}, "revision": {"S": contract.digest(value)}}

    originals = [item(base), item(successor)]
    items = {value["record_id"]["S"]: copy.deepcopy(value) for value in originals}
    roots = 0

    class Client:
        def get_item(self, **kwargs):
            nonlocal roots
            assert kwargs["ConsistentRead"] is True
            key = kwargs["Key"]["record_id"]["S"]
            if key == base["record_id"]:
                roots += 1
                if roots == 2 and race == "changed-child":
                    changed = copy.deepcopy(successor)
                    changed["source_audit"]["historical_environment"] = {"changed": True}
                    items[successor["record_id"]] = item(changed)
                elif roots == 2 and race == "appended-child":
                    items[contract.successor(successor)[0]] = {}
            value = items.get(key)
            return {} if value is None else {"Item": copy.deepcopy(value)}

    monkeypatch.setattr(bootstrap, "read_evidence", protected_read)
    monkeypatch.setattr(bootstrap, "aws_client", lambda _: Client())
    monkeypatch.setattr(bootstrap, "tables", lambda: ("authority", "unused"))
    async with paid.connect() as connection:
        original_approval = dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption"))
        original_lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    result = await paid.post("/recover-settled-bootstrap", body, role="producer")
    assert roots == 2
    if race:
        assert result.status_code in {403, 409}, result.text
        async with paid.connect() as connection:
            assert not await connection.fetchval("SELECT count(*) FROM harness_provider_retries")
            assert dict(await connection.fetchrow("SELECT * FROM harness_operation_leases")) == original_lease
        return
    assert result.status_code == 200, result.text
    async with paid.connect() as connection:
        proof = json.loads(await connection.fetchval("SELECT proof FROM harness_provider_retries"))
        assert proof["owner_evidence_id"] == successor["record_id"]
        assert proof["owner_evidence"]["renewal"]["generation"] == 1
        assert dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption")) == original_approval
        resumed_lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    replay = await paid.post("/recover-settled-bootstrap", body, role="producer")
    assert replay.status_code == 200 and replay.json() == result.json(), replay.text
    async with paid.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == 1
        assert dict(await connection.fetchrow("SELECT * FROM harness_operation_leases")) == resumed_lease
    dispatched = await paid.post("/dispatch", paid.body, role="producer")
    assert dispatched.status_code == 200, dispatched.text
    assert list(items.values()) == originals
