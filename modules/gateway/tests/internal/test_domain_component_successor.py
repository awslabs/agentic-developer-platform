# ruff: noqa: F811 -- imported real PostgreSQL fixtures are injected by name.
"""The second component journal binds native closures and its exact predecessor."""

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from harness_jobs.execution import OperationExecutor
from harness_jobs.execution_plan import admitted_steps
from harness_jobs.identity import ResolvedPrincipal
from harness_jobs.leases import acquire
from harness_jobs.provider_retry import active_call_rows
from harness_jobs.recovery import sweep_scoped_expired_leases
from harness_jobs.settled_bootstrap import digest, read
from harness_jobs.settled_bootstrap_repeat import journals_bound
from harness_jobs.store import _record
from superplane_bootstrap.grant_plan import BootstrapRelease, compile_grants
from superplane_bootstrap.kube_grants import _digest

from src.internal import domain_bootstrap_recovery as bootstrap
from src.internal.domain_operation_dispatch import paid_operation
from src.internal.domain_operation_store import binding_for
from src.shared.domain_bootstrap_boundary import qualified_source
from src.shared.domain_bootstrap_components_repeat import KIND, transition
from src.shared.domain_bootstrap_evidence import record_id
from src.shared.domain_bootstrap_recovery import validate
from tests.internal.test_domain_settled_bootstrap import bootstrap_interrupted as bootstrap_interrupted
from tests.internal.test_domain_settled_bootstrap import denied_bootstrap as denied_bootstrap
from tests.internal.test_domain_settled_bootstrap import kubernetes as kubernetes
from tests.internal.test_domain_settled_bootstrap import management_components
from tests.internal.test_domain_settled_bootstrap import paid as paid
from tests.internal.test_domain_settled_bootstrap import pg_server as pg_server
from tests.internal.test_domain_settled_bootstrap import pg_url as pg_url
from tests.internal.test_domain_settled_bootstrap import recovery as recovery
from tests.internal.test_domain_settled_bootstrap import settled_bootstrap as settled_bootstrap
from tests.internal.test_domain_settled_bootstrap import store as store
from tests.internal.test_domain_settled_bootstrap import unstarted_bootstrap as unstarted_bootstrap


def successor_row(old, *, claim="f" * 64):
    row = copy.deepcopy(old)
    row.update(claim=claim)
    row["generation"] = hashlib.sha256((row["operation_id"] + ":" + row["claim"]).encode()).hexdigest()
    previous = json.loads(old["progress_json"])
    old_plan = json.loads(old["plan_json"])
    target = SimpleNamespace(
        account_id=row["cluster_arn"].split(":")[4], cluster_arn=row["cluster_arn"], workspace_id=row["workspace_id"], is_adopted=False
    )
    allocation_index = 21 if len(old_plan["grants"]) == 29 else 17
    journal = SimpleNamespace(
        target=target, generation=row["generation"], original_allocation_id=old_plan["grants"][allocation_index]["original_allocation_id"]
    )
    plan = compile_grants(
        journal,
        BootstrapRelease(
            "superplane-system",
            "superplane-controller",
            "superplane-controller",
            "v1.35",
            ("nodepools.superplane.ai", "superplanenodes.superplane.ai"),
            reader_renewal=True,
        ),
        {actor: f"arn:aws:iam::{target.account_id}:role/{actor}" for actor in ("registrar", "installer", "supervisor")},
    )
    progress = copy.deepcopy(previous)
    for spec in plan["grants"]:
        if spec["key"] == "workspace-namespace":
            progress[spec["key"]]["phase"] = "adopted"
            continue
        if spec["kind"].startswith("eks-"):
            identity = {k: spec[k] for k in ("generation", "groups", "username")}
            identity["arn"] = row["cluster_arn"].replace(":cluster/", ":access-entry/") + f"/role/{target.account_id}/{spec['actor']}/successor"
            if spec["kind"] == "eks-policy":
                identity.update(policy_arn=spec["policy_arn"], scope=spec["scope"], associated_at="2026-10-01T00:00:00Z")
        else:
            identity = {"uid": spec["key"] + "-next", "generation": row["generation"], "digest": _digest(spec["body"])}
        progress[spec["key"]] = {"phase": "revoked", "identity": identity}
    progress["management_observation"]["registration_claim"] = row["claim"]
    progress["system_workload_baseline"]["generation"] = row["generation"]
    next(p for p in progress["prerequisite_inventory"]["prerequisites"] if p["kind"] == "EksAccessEntry")["identifier"] = progress[
        "supervisor-entry"
    ]["identity"]["arn"]
    row.update(plan_json=json.dumps(plan), progress_json=json.dumps(progress))
    return row


@pytest.fixture
async def successor(settled_bootstrap, request):
    paid, body, evidence = settled_bootstrap
    options = getattr(request, "param", {})
    if isinstance(options, int):
        options = {"no_call_retries": options}
    source_principal = options.get("source_principal", "second-worker")
    result = await paid.post("/recover-settled-bootstrap", body, role="producer")
    assert result.status_code == 200, result.text
    async with paid.connect() as connection:
        prior = dict(await connection.fetchrow("SELECT * FROM harness_provider_retries"))
        original = dict(await connection.fetchrow("SELECT * FROM workspace_bootstrap_authority"))
        first_components = "components" not in json.loads(original["progress_json"])
        row = successor_row(management_components(original) if first_components else original)
        if first_components:
            progress = json.loads(row["progress_json"])
            progress["workspace-namespace"]["identity"] = json.loads(original["progress_json"])["workspace-namespace"]["identity"]
            row["progress_json"] = json.dumps(progress)
        for index in range(options.get("no_call_retries", 0)):
            await acquire(connection, operation_id=body["operation_id"], holder=f"no-call-{index}", attempt_id=f"no-call-{index}")
            await connection.execute(
                "UPDATE harness_operation_leases SET expires_at=now()-interval '1 hour',runtime_deadline=now()-interval '1 hour'"
            )
            released = await sweep_scoped_expired_leases(
                connection,
                principal=ResolvedPrincipal(body["org_id"], body["workspace_id"], f"no-call-observer-{index}", frozenset({"workspace:recover"})),
            )
            assert released.results[0].action == "retried"
        await connection.execute(
            "INSERT INTO workspace_bootstrap_authority VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            *[
                row[k]
                for k in ("workspace_id", "operation_id", "org_id", "cluster_arn", "generation", "claim", "revoked", "plan_json", "progress_json")
            ],
        )
        granted = await acquire(connection, operation_id=body["operation_id"], holder=source_principal, attempt_id=source_principal)
        record = _record(await connection.fetchrow("SELECT * FROM harness_operations"))
    step = admitted_steps(record)[0]
    await OperationExecutor(granted, connect=paid.connect).record_intent(
        idempotency_key=prior["replacement_key"],
        provider=step.provider,
        operation_kind=step.operation_kind,
        target=step.target,
    )

    async def retained(connection, claim, result):
        accounting = {
            "action": "unknown",
            "budget": "retain",
            "release_permitted": False,
            "partial_lifecycle": {
                "phase": "bootstrap-workspace",
                "workflow_complete": False,
                "source_artifact_id": step.target,
                "authority_generations": [
                    {"generation": j["generation"], "claim": j["claim"], "plan_sha256": digest(j["plan_json"])} for j in (original, row)
                ],
            },
        }
        await connection.execute(
            "INSERT INTO harness_recovery_settlements(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
            "claim_holder,claim_attempt_id,claim_fence_token,payload_digest,accounting) "
            "VALUES('second-close',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)",
            record.operation_id,
            record.org_id,
            record.workspace_id,
            record.job_id,
            record.attempt_id,
            claim.holder,
            claim.attempt_id,
            claim.fence_token,
            digest(accounting),
            json.dumps(accounting),
        )

    async with paid.connect() as connection:
        await connection.execute("UPDATE harness_operation_leases SET expires_at=now()-interval '1 hour',runtime_deadline=now()-interval '1 hour'")
        result = await sweep_scoped_expired_leases(
            connection,
            principal=ResolvedPrincipal(record.org_id, record.workspace_id, "second-observer", frozenset({"workspace:recover"})),
            max_reconcile_attempts=1,
            on_settled=retained,
        )
        assert result.results[0].action == "unknown"
        await connection.execute("UPDATE harness_recovery_settlements SET delivered_at=clock_timestamp() WHERE receipt_id='second-close'")
        operation = dict(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
        calls = await active_call_rows(connection, operation["operation_id"], await connection.fetch("SELECT * FROM harness_provider_call_intent"))
        closure = await read(connection, operation, lease, calls[0])
    binding = binding_for("superplane", body["org_id"])
    operation = await paid_operation(binding, body["operation_id"])
    observed = await bootstrap.registrar_snapshot(binding, operation, calls[0]["idempotency_key"], calls[0]["fence_token"], reader_components=True)
    current = journals_bound(closure, observed["journals"])
    assert current["generation"] == row["generation"]
    image = "qualified@sha256:" + (
        "91ab77776b8604a946e26b2ca541d3106538dbe83a1991b9839e0d17a1603598"
        if first_components
        else "c1c26cc85a737b818b7d2b70483de8650483d0aa6edc18be1a80728c6f5e9a6c"
    )
    source = qualified_source(image)
    value = {
        **evidence,
        "evidence_kind": KIND,
        "settled_bootstrap": closure,
        "source_key": calls[0]["idempotency_key"],
        "source_fence": calls[0]["fence_token"],
        "source_principal": source_principal,
        "source_acquired_at": closure["source_audit"]["recorded_at"],
        "source_image": image,
        "source_revision": source["revision"],
        "source_hashes": source["hashes"],
        "revoked_bootstrap": observed["revoked_bootstrap"],
    }
    value["record_id"] = record_id(value)
    return paid, binding, operation, dict(calls[0]), original, row, value


def one_reader_attempt(evidence):
    """Attach owner authorization to a real exhausted closure, retaining its history."""
    evidence = copy.deepcopy(evidence)
    closure = evidence["settled_bootstrap"]
    assert closure["lease"]["attempts"] == closure["lease"]["max_attempts"] == 5
    assert len(closure["unstarted_retries"]) == 3
    evidence["attempt_extension"] = {
        "authorized_by": closure["predecessor"]["requester"],
        "authorization": "Authorize exactly one attempt after the recorded reader cleanup",
        "previous_limit": 5,
        "recorded_attempts": 5,
        "additional_attempts": 1,
    }
    proof = json.loads(closure["predecessor"]["proof"])
    proof.update(
        evidence_kind=KIND,
        owner_evidence=evidence,
        owner_evidence_id=evidence["record_id"],
        revoked_bootstrap=copy.deepcopy(evidence["revoked_bootstrap"]),
        settled_bootstrap=copy.deepcopy(closure),
        bootstrap_components_started=True,
        bootstrap_components_retained=True,
        bootstrap_admission_started=False,
        attempt_extension=copy.deepcopy(evidence["attempt_extension"]),
    )
    return evidence, proof


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize("successor", [3], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "subject",
        "count",
        "limit",
        "plus-two",
        "bool",
        "missing-owner",
        "missing-proof",
        "owner-mismatch",
        "source",
        "old-journal",
        "component",
        "still-granted",
    ],
)
async def test_one_reader_attempt_keeps_gateway_owner_and_cleanup_boundaries(successor, fault):
    from harness_jobs.identity import OperationRefused
    from harness_jobs.provider_retry import bootstrap_boundary_identity

    paid, _, _, _, original, row, raw = successor
    evidence, proof = one_reader_attempt(raw)
    before = copy.deepcopy(raw)
    extension = evidence["attempt_extension"]
    if fault == "subject":
        extension["authorized_by"] = "another-human"
    elif fault == "count":
        extension["recorded_attempts"] = 4
    elif fault == "limit":
        extension["previous_limit"] = 6
    elif fault == "plus-two":
        extension["additional_attempts"] = 2
    elif fault == "bool":
        extension["additional_attempts"] = True
    elif fault == "source":
        evidence["source_hashes"] = {**evidence["source_hashes"], "unreviewed.py": "f" * 64}
    elif fault in {"old-journal", "component", "still-granted"}:
        generation = original["generation"] if fault == "old-journal" else row["generation"]
        journal = next(j for j in evidence["revoked_bootstrap"]["journals"] if j["generation"] == generation)
        progress = journal["retained_progress"]
        if fault == "still-granted":
            progress["installer-entry"]["phase"] = "granted"
        else:
            next(iter(progress["components"].values()))["identity"]["uid"] = "foreign-component"
        journal["revoked_progress_sha256"] = digest(progress)
    proof["attempt_extension"] = copy.deepcopy(extension)
    proof["revoked_bootstrap"] = copy.deepcopy(evidence["revoked_bootstrap"])
    if fault == "missing-owner":
        evidence.pop("attempt_extension")
    elif fault == "missing-proof":
        proof.pop("attempt_extension")
    elif fault == "owner-mismatch":
        proof["attempt_extension"]["authorization"] = "A different owner authorization"
    if fault in {"missing-owner", "missing-proof", "owner-mismatch"}:
        with pytest.raises(OperationRefused):
            bootstrap_boundary_identity(proof)
    elif fault:
        with pytest.raises((ValueError, OperationRefused)):
            validate(evidence)
    else:
        assert validate(evidence) is evidence
        assert bootstrap_boundary_identity(proof) == evidence
        assert evidence["settled_bootstrap"] == raw["settled_bootstrap"]
        async with paid.connect() as connection:
            lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
            assert lease["attempts"] == lease["max_attempts"] == 5
            assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == 1
            assert (
                dict(await connection.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", original["generation"])) == original
            )
            assert dict(await connection.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", row["generation"])) == row
    assert raw == before


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize("successor", [{"no_call_retries": 3, "source_principal": "second-worker#1"}], indirect=True)
@pytest.mark.parametrize("fault", [None, "current-owner", "current-attempts"])
async def test_gateway_prove_propagates_only_current_owner_bound_one_attempt(successor, db_session, monkeypatch, fault):
    from unittest.mock import AsyncMock, Mock

    from harness_jobs.identity import OperationRefused
    from harness_jobs.provider_retry import bootstrap_boundary_identity

    paid, binding, operation, call, original, row, raw = successor
    evidence, _ = one_reader_attempt(raw)
    identity = {k: evidence[k] for k in ("operation_id", "org_id", "workspace_id", "plan_digest", "source_key", "source_fence")}

    def protected_evidence(selected):
        assert selected == identity
        return validate(copy.deepcopy(evidence))

    monkeypatch.setattr(bootstrap, "read_evidence", protected_evidence)
    # External execution-record transport is independent of the native closure,
    # owner policy, artifact and journal validation exercised by real prove().
    mappings = AsyncMock(return_value=[])
    monkeypatch.setattr(bootstrap, "expired_execution_proof", mappings)
    store = SimpleNamespace(
        authority=SimpleNamespace(load_execution=Mock(return_value=SimpleNamespace(workload_binding=evidence["workload_binding"]))),
        _read=Mock(return_value={"pod_name": {"S": evidence["source_pod_name"]}}),
    )
    async with paid.connect() as connection:
        if fault == "current-attempts":
            await connection.execute("UPDATE harness_operation_leases SET attempts=4")
        lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    if fault == "current-owner":
        operation = {**operation, "requester": "different-current-human"}
    if fault:
        with pytest.raises((ValueError, OperationRefused, HTTPException)):
            await bootstrap.prove(db_session, store, binding, operation, lease, call, settled=True)
        mappings.assert_not_awaited()
    else:
        proof = await bootstrap.prove(db_session, store, binding, operation, lease, call, settled=True)
        assert proof["attempt_extension"] == proof["owner_evidence"]["attempt_extension"] == evidence["attempt_extension"]
        assert proof["settled_bootstrap"] == evidence["settled_bootstrap"]
        assert bootstrap_boundary_identity(proof) == evidence
        assert proof["source_artifact_id"] == call["target"] and len(proof["source_artifact_sha256"]) == 64
        mappings.assert_awaited_once_with(store, binding, operation, lease, source_principal=call["attempt_id"])
        store.authority.load_execution.assert_called_once_with(invocation_id="second-worker", tenant_id=binding.adp_org_id)
        store._read.assert_called_once_with("TENANT#" + binding.adp_org_id, "EXEC#second-worker")
        async with paid.connect() as connection:
            assert dict(await connection.fetchrow("SELECT * FROM harness_operation_leases")) == lease
            assert (
                dict(await connection.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", original["generation"])) == original
            )
            assert dict(await connection.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", row["generation"])) == row


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize("successor", [3], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "enrolled-human",
        "expiry-count",
        "expiry-limit",
        "live-session",
        "source",
        "changed-snapshot",
        "changed-expiry",
        "unrevoked",
        "old-journal",
        "planned-actor",
        "provider-verifier",
        "tagged-verifier",
        "cleanup-role",
        "cleanup-entry",
        "inventory-denied",
    ],
)
async def test_one_reader_attempt_owner_collects_actual_cleanup_and_current_expiry(successor, monkeypatch, fault):
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from unittest.mock import Mock

    from botocore.exceptions import ClientError
    from harness_jobs.identity import OperationRefused

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "modules/domain-apps/superplane"))
    from installation import bootstrap_components_repeat as owner

    _, _, operation, _, original, row, raw = successor
    evidence, _ = one_reader_attempt(raw)
    descriptor = {
        k: copy.deepcopy(evidence[k])
        for k in ("operation_id", "source_principal", "source_key", "source_fence", "settled_bootstrap", "attempt_extension")
    }
    expiry = {
        **{k: copy.deepcopy(v) for k, v in descriptor.items() if k != "attempt_extension"},
        "original_authority_expired": True,
        "issued_sessions_expired": fault != "live-session",
        "earliest_owner_evidence_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        "attempts": 4 if fault == "expiry-count" else 5,
        "max_attempts": 4 if fault == "expiry-limit" else 5,
    }
    snapshot = {
        "journal": copy.deepcopy(row),
        "journals": sorted(copy.deepcopy([original, row]), key=lambda j: j["generation"]),
        "revoked_bootstrap": copy.deepcopy(evidence["revoked_bootstrap"]),
    }
    if fault == "unrevoked":
        for journal in [snapshot["journal"], *snapshot["journals"]]:
            if journal["generation"] == row["generation"]:
                journal["revoked"] = False
    elif fault == "old-journal":
        previous = next(j for j in snapshot["journals"] if j["generation"] == original["generation"])
        progress = json.loads(previous["progress_json"])
        next(iter(progress["components"].values()))["identity"]["uid"] = "foreign-component"
        previous["progress_json"] = json.dumps(progress)
    elif fault == "source":
        evidence["source_image"] = "unqualified@sha256:" + "0" * 64
    provider = "arn:aws:iam::123456789012:role/original-provider"
    enrollment = {
        "authority": {
            "subject": "foreign-human" if fault == "enrolled-human" else operation["requester"],
            "region": row["cluster_arn"].split(":")[3],
            "role_arn": provider,
        }
    }
    plan = json.loads(row["plan_json"])
    actors = {g["principal_arn"] for g in plan["grants"] if g["kind"] == "eks-entry"}
    surviving_actor = next(iter(actors))
    cleanup = "arn:aws:iam::" + row["cluster_arn"].split(":")[4] + ":role/sp-acquisition-cleanup-" + row["generation"][:24]
    extra = provider if fault == "provider-verifier" else "arn:aws:iam::123456789012:role/tagged-verifier"
    eks, iam = Mock(), Mock()

    def describe(**request):
        assert set(request) == {"clusterName", "principalArn"}
        assert request["clusterName"] == row["cluster_arn"].split("/")[-1]
        principal = request["principalArn"]
        if fault == "inventory-denied":
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "DescribeAccessEntry")
        if (fault == "planned-actor" and principal == surviving_actor) or (fault == "cleanup-entry" and principal == cleanup):
            return {"accessEntry": {"principalArn": principal}}
        if fault in {"provider-verifier", "tagged-verifier"} and principal == extra:
            return {"accessEntry": {"principalArn": extra, "tags": {"superplane-cleanup-permit": "unclosed"} if fault == "tagged-verifier" else {}}}
        raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DescribeAccessEntry")

    eks.describe_access_entry.side_effect = describe
    eks.list_access_entries.return_value = {"accessEntries": [extra] if fault in {"provider-verifier", "tagged-verifier"} else []}
    if fault != "cleanup-role":
        iam.get_role.side_effect = ClientError({"Error": {"Code": "NoSuchEntity"}}, "GetRole")
    reads = {"snapshot": 0, "expiry": 0}

    def observed(which, value):
        reads[which] += 1
        result = copy.deepcopy(value)
        if fault == "changed-" + which and reads[which] == 2:
            result["changed"] = True
        return result

    collected = copy.deepcopy(evidence)
    collected.pop("attempt_extension")
    monkeypatch.setattr(owner, "collect", lambda *args, **kwargs: copy.deepcopy(collected))

    def collect():
        return owner.collect_components(
            enrollment,
            {},
            descriptor,
            SimpleNamespace(client=lambda service, **kwargs: eks if service == "eks" else iam),
            read_snapshot=lambda: observed("snapshot", snapshot),
            read_expiry=lambda: observed("expiry", expiry),
        )

    if fault:
        with pytest.raises((ValueError, OperationRefused, ClientError)):
            collect()
    else:
        assert collect() == evidence
        assert reads == {"snapshot": 3, "expiry": 3}
        assert {call.kwargs["principalArn"] for call in eks.describe_access_entry.call_args_list} == actors | {cleanup}
        eks.list_access_entries.assert_called_once_with(clusterName=row["cluster_arn"].split("/")[-1])
        iam.get_role.assert_called_once_with(RoleName=cleanup.rsplit("/", 1)[1])
        assert evidence["settled_bootstrap"] == raw["settled_bootstrap"]


@pytest.mark.parametrize("settled_bootstrap", ["acquisition"], indirect=True)
async def test_first_reader_roster_preserves_acquisition_and_reopens_once(successor):
    from datetime import UTC, datetime, timedelta

    from harness_jobs.provider_retry import recover_uncredentialed

    paid, _, operation, _, original, row, evidence = successor
    assert validate(evidence) is evidence
    assert "components" not in json.loads(original["progress_json"])
    assert len(json.loads(row["progress_json"])["components"]) == 5
    async with paid.connect() as connection:
        first = dict(await connection.fetchrow("SELECT * FROM harness_provider_retries"))
        budget = [dict(r) for r in await connection.fetch("SELECT * FROM operation_budget_reservations")]
        approvals = [dict(r) for r in await connection.fetch("SELECT * FROM harness_approval_consumption")]
        settlements = [dict(r) for r in await connection.fetch("SELECT * FROM harness_recovery_settlements ORDER BY receipt_id")]
    proof = json.loads(first["proof"])
    deadline = datetime.now(UTC) + timedelta(hours=3)
    proof.update(
        evidence_kind=KIND,
        owner_evidence=evidence,
        owner_evidence_id=evidence["record_id"],
        revoked_bootstrap=evidence["revoked_bootstrap"],
        settled_bootstrap=evidence["settled_bootstrap"],
        bootstrap_components_started=True,
        bootstrap_components_retained=True,
        bootstrap_admission_started=False,
        runtime_authority_expires_at=deadline.isoformat(),
    )

    async def authorize(*_):
        return deadline

    async def prove(*_):
        return proof

    async with paid.connect() as connection:
        args = dict(
            principal=ResolvedPrincipal(operation["org_id"], operation["workspace_id"], operation["requester"], frozenset({"workspace:provision"})),
            operation_id=operation["operation_id"],
            expected_version=operation["version"],
            reauthorization_id="first-reader-roster-decision",
            recovery_scope="unstarted-bootstrap",
            settled_bootstrap=True,
            authorize=authorize,
            prove_not_started=prove,
        )
        result = await recover_uncredentialed(connection, **args)
        assert await recover_uncredentialed(connection, **args) == result
        assert result["restored_version"] == operation["version"] + 1
        assert [dict(r) for r in await connection.fetch("SELECT * FROM operation_budget_reservations")] == budget
        assert [dict(r) for r in await connection.fetch("SELECT * FROM harness_approval_consumption")] == approvals
        assert [dict(r) for r in await connection.fetch("SELECT * FROM harness_recovery_settlements ORDER BY receipt_id")] == settlements
        retained = await connection.fetchrow("SELECT * FROM harness_provider_retries WHERE reauthorization_id=$1", first["reauthorization_id"])
        assert dict(retained) == first
        assert dict(await connection.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", original["generation"])) == original


@pytest.mark.parametrize("settled_bootstrap", ["acquisition"], indirect=True)
@pytest.mark.parametrize("fault", ["source", "namespace", "partial", "retain-marker", "still-granted", "allocation", "old-journal"])
async def test_first_reader_roster_refuses_unproven_boundaries(successor, fault):
    paid, _, operation, _, original, row, evidence = successor
    before = copy.deepcopy(evidence)
    if fault == "source":
        evidence["source_image"] = "qualified@sha256:c1c26cc85a737b818b7d2b70483de8650483d0aa6edc18be1a80728c6f5e9a6c"
        source = qualified_source(evidence["source_image"])
        evidence.update(source_revision=source["revision"], source_hashes=source["hashes"])
        with pytest.raises(ValueError):
            validate(evidence)
        return
    if fault == "old-journal":
        altered = copy.deepcopy(original)
        progress = json.loads(altered["progress_json"])
        progress["workspace-namespace"]["identity"]["uid"] = "foreign"
        altered["progress_json"] = json.dumps(progress)
        with pytest.raises(Exception, match="settled bootstrap provenance unavailable"):
            journals_bound(evidence["settled_bootstrap"], [altered, row])
        return
    progress = json.loads(row["progress_json"])
    if fault == "namespace":
        progress["workspace-namespace"]["identity"]["uid"] = "foreign"
    elif fault == "partial":
        progress["components"].pop(next(iter(progress["components"])))
        progress.pop("component_inventory_complete")
    elif fault == "retain-marker":
        progress["retain_workspace"] = False
    elif fault == "still-granted":
        progress["installer-entry"]["phase"] = "granted"
    elif fault == "allocation":
        progress["system_workload_baseline"]["original_allocation_id"] = "foreign"
    row["progress_json"] = json.dumps(progress)
    prior = next(j for j in evidence["revoked_bootstrap"]["journals"] if j["generation"] == original["generation"])
    with pytest.raises((ValueError, KeyError)):
        transition(row, prior, complete=True)
    assert evidence == before


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "old-journal",
        "component",
        "extra-component",
        "retain-marker",
        "generation",
        "still-granted",
        "artifact",
        "effect",
        "membership",
        "result",
    ],
)
async def test_successor_snapshot_refuses_changed_ownership_or_history(successor, fault):
    paid, binding, operation, call, old, row, evidence = successor
    assert validate(evidence) is evidence
    async with paid.connect() as connection:
        changed = copy.deepcopy(old if fault == "old-journal" else row)
        progress = json.loads(changed["progress_json"])
        if fault in {"old-journal", "component"}:
            next(iter(progress["components"].values()))["identity"]["uid"] = "changed"
        elif fault == "extra-component":
            progress["components"]["foreign"] = {}
        elif fault == "retain-marker":
            progress["retain_workspace"] = False
        elif fault == "still-granted":
            progress["supervisor-entry"]["phase"] = "granted"
        elif fault == "generation":
            progress["management_observation"]["registration_claim"] = "foreign"
        elif fault == "artifact":
            await connection.execute("UPDATE workspace_lifecycle_artifacts SET artifact_metadata_json='{}'")
        elif fault in {"effect", "membership"}:
            table = "workspace_lifecycle_effects" if fault == "effect" else "cluster_memberships"
            await connection.execute("INSERT INTO " + table + " VALUES($1)", operation["workspace_id"])
        elif fault == "result":
            await connection.execute("INSERT INTO workspace_lifecycle_artifacts(source_operation_id) VALUES($1)", operation["operation_id"])
        if fault not in {None, "artifact", "effect", "membership", "result"}:
            await connection.execute(
                "UPDATE workspace_bootstrap_authority SET progress_json=$1 WHERE generation=$2", json.dumps(progress), changed["generation"]
            )

    async def inspect():
        return await bootstrap.registrar_snapshot(binding, operation, call["idempotency_key"], call["fence_token"], reader_components=True)

    if fault:
        with pytest.raises((ValueError, KeyError, HTTPException)):
            await inspect()
    else:
        observed = await inspect()
        assert observed["journals"] == sorted([old, row], key=lambda j: j["generation"])
        assert journals_bound(evidence["settled_bootstrap"], observed["journals"]) == row
        prior = next(j for j in evidence["revoked_bootstrap"]["journals"] if j["generation"] == old["generation"])
        transition(row, prior, complete=True)


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize("fault", [None, "owner", "proof", "source", "journal"])
async def test_approved_assumption_stays_bound_to_real_successor(successor, monkeypatch, fault):
    from harness_jobs import bootstrap_provenance_assumption as assumption

    _, _, _, _, _, _, evidence = successor
    current = next(j for j in evidence["revoked_bootstrap"]["journals"] if j["generation"] == evidence["revoked_bootstrap"]["current_generation"])
    monkeypatch.setattr(assumption, "CLOSURE_SHA256", digest(evidence["settled_bootstrap"]))
    monkeypatch.setattr(assumption, "SOURCE_BINDING_SHA256", digest({k: evidence[k] for k in assumption.SOURCE_FIELDS}))
    monkeypatch.setattr(assumption, "JOURNAL_BINDING_SHA256", digest({k: current[k] for k in assumption.JOURNAL_FIELDS}))
    metadata = assumption.metadata(assumption.CLOSURE_SHA256)
    evidence[assumption.FIELD] = metadata
    evidence["source_audit"][assumption.FIELD] = metadata
    proof = {"owner_evidence": evidence, assumption.FIELD: metadata}
    if fault == "owner":
        evidence.pop(assumption.FIELD)
    elif fault == "proof":
        proof.pop(assumption.FIELD)
    elif fault == "source":
        evidence["source_pod_uid"] = "different-pod"
    elif fault == "journal":
        current["claim"] = "different-claim"
    if fault:
        with pytest.raises(ValueError):
            assumption.validate_proof(proof)
    else:
        assert validate(evidence) is evidence
        assert assumption.validate_proof(proof) == metadata
        assert metadata["executed_stdin_verified"] is False


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize("fault", [None, "owner", "proof", "source", "journal", "revoked-progress", "claimed-stdin-proof"])
async def test_owner_attestation_binds_actual_closed_successor(successor, fault):
    from harness_jobs import bootstrap_diagnostic_attestation as attestation
    from harness_jobs import bootstrap_provenance_assumption as assumption
    from harness_jobs.settled_bootstrap import review_terms

    _, _, _, _, _, _, evidence = successor
    current = next(j for j in evidence["revoked_bootstrap"]["journals"] if j["generation"] == evidence["revoked_bootstrap"]["current_generation"])
    metadata = {
        **{k: "a" * 64 for k in attestation.DIGEST_FIELDS},
        "kind": attestation.KIND,
        "classification": attestation.CLASSIFICATION,
        "executed_stdin_verified": False,
        "local_programs_reviewed_as_read_only": True,
        "closure_sha256": digest(evidence["settled_bootstrap"]),
        "source_binding_sha256": digest({k: evidence[k] for k in assumption.SOURCE_FIELDS}),
        "journal_binding_sha256": digest({k: current[k] for k in assumption.JOURNAL_FIELDS}),
        "closed_source_journal_sha256": current["revoked_progress_sha256"],
        "stdin_records": [{"audit_id": f"00000000-0000-4000-8000-{i:012d}", "program_sha256": f"{i:064x}"} for i in range(7)],
    }
    evidence[assumption.FIELD] = copy.deepcopy(metadata)
    evidence["source_audit"][assumption.FIELD] = copy.deepcopy(metadata)
    proof = {"owner_evidence": evidence, assumption.FIELD: copy.deepcopy(metadata)}
    terms = review_terms(evidence["settled_bootstrap"], None, provenance_assumption=metadata)
    assert assumption.validate_review(terms) == metadata
    if fault == "owner":
        evidence.pop(assumption.FIELD)
    elif fault == "proof":
        proof[assumption.FIELD]["manifest_sha256"] = "b" * 64
    elif fault == "source":
        evidence["source_pod_uid"] = "different-pod"
    elif fault == "journal":
        current["claim"] = "different-claim"
    elif fault == "revoked-progress":
        current["revoked_progress_sha256"] = "b" * 64
    elif fault == "claimed-stdin-proof":
        evidence[assumption.FIELD]["executed_stdin_verified"] = True
    if fault:
        with pytest.raises(ValueError):
            assumption.validate_proof(proof)
    else:
        assert validate(evidence) is evidence
        assert assumption.validate_proof(proof) == terms[assumption.FIELD]
        assert proof[assumption.FIELD]["executed_stdin_verified"] is False


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap"], indirect=True)
@pytest.mark.parametrize("fault", [None, "source", "uid", "empty", "extra", "complete-marker", "baseline-marker", "inherited-uid"])
async def test_partial_reader_preserves_only_actual_markers_and_qualified_roster(successor, fault):
    from src.shared.domain_bootstrap_components_repeat import validate as validate_reader

    _, _, _, _, old, row, value = successor
    progress = json.loads(row["progress_json"])
    progress["components"] = dict(list(progress["components"].items())[:2])
    for key in ("component_inventory_complete", "component_inventory_mode", "management_observation", "system_workload_baseline"):
        progress.pop(key)
    if fault == "uid":
        next(iter(progress["components"].values()))["identity"]["uid"] = "foreign"
    elif fault == "empty":
        progress["components"] = {}
    elif fault == "extra":
        progress["components"]["foreign"] = {}
    elif fault == "complete-marker":
        progress["component_inventory_complete"] = True
    elif fault == "baseline-marker":
        progress["system_workload_baseline"] = {}
    row["progress_json"] = json.dumps(progress)
    previous = next(j for j in value["revoked_bootstrap"]["journals"] if j["generation"] == old["generation"])
    if fault not in {None, "source", "inherited-uid"}:
        with pytest.raises((KeyError, ValueError)):
            transition(row, previous, complete=True)
        return
    identity = transition(row, previous, complete=True)
    value["revoked_bootstrap"]["journals"] = sorted([previous, identity], key=lambda j: j["generation"])
    if fault != "source":
        value["source_image"] = "qualified@sha256:12be55191d1a95e3d116e54c3651638b1c4132ddea2c98e745505053a2e58bf9"
        source = qualified_source(value["source_image"])
        value.update(source_revision=source["revision"], source_hashes=source["hashes"])
    if fault == "inherited-uid":
        next(iter(identity["inherited_components"].values()))["identity"]["uid"] = "foreign"
    if fault:
        with pytest.raises(ValueError):
            validate_reader(value)
    else:
        assert validate_reader(value) == identity
        assert len(identity["inherited_components"]) == 5 and len(identity["retained_progress"]["components"]) == 2
        assert set(progress) - {g["key"] for g in identity["retained_plan"]["grants"]} == {
            "phase",
            "complete",
            "components",
            "prerequisite_inventory",
        }


@pytest.mark.parametrize("settled_bootstrap", ["components-same-cap", "acquisition"], indirect=True)
async def test_three_generation_native_snapshot_uses_oldest_complete_anchor(successor):
    from datetime import UTC, datetime, timedelta

    from harness_jobs.provider_retry import recover_uncredentialed
    from harness_jobs.settled_bootstrap_repeat import component_anchor

    paid, binding, operation, call, original, previous_row, evidence = successor
    deadline = datetime.now(UTC) + timedelta(hours=3)
    async with paid.connect() as connection:
        first = dict(await connection.fetchrow("SELECT * FROM harness_provider_retries"))
    proof = json.loads(first["proof"])
    proof.update(
        evidence_kind=KIND,
        owner_evidence=evidence,
        owner_evidence_id=evidence["record_id"],
        revoked_bootstrap=evidence["revoked_bootstrap"],
        settled_bootstrap=evidence["settled_bootstrap"],
        runtime_authority_expires_at=deadline.isoformat(),
        bootstrap_components_started=True,
        bootstrap_components_retained=True,
        bootstrap_admission_started=False,
    )

    async def authorize(*_):
        return deadline

    async def prove(*_):
        return proof

    async with paid.connect() as connection:
        receipt = await recover_uncredentialed(
            connection,
            principal=ResolvedPrincipal(operation["org_id"], operation["workspace_id"], operation["requester"], frozenset({"workspace:provision"})),
            operation_id=operation["operation_id"],
            expected_version=operation["version"],
            reauthorization_id="second-native-test-decision",
            recovery_scope="unstarted-bootstrap",
            settled_bootstrap=True,
            authorize=authorize,
            prove_not_started=prove,
        )
        row = successor_row(previous_row, claim="9" * 64)
        progress = json.loads(row["progress_json"])
        progress["components"] = dict(list(progress["components"].items())[:2])
        for key in ("component_inventory_complete", "component_inventory_mode", "management_observation", "system_workload_baseline"):
            progress.pop(key)
        row["progress_json"] = json.dumps(progress)
        await connection.execute(
            "INSERT INTO workspace_bootstrap_authority VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            *[
                row[k]
                for k in ("workspace_id", "operation_id", "org_id", "cluster_arn", "generation", "claim", "revoked", "plan_json", "progress_json")
            ],
        )
        granted = await acquire(connection, operation_id=operation["operation_id"], holder="third-worker", attempt_id="third-worker")
        record = _record(await connection.fetchrow("SELECT * FROM harness_operations"))
    await OperationExecutor(granted, connect=paid.connect).record_intent(
        idempotency_key=receipt["replacement_key"], provider=call["provider"], operation_kind=call["operation_kind"], target=call["target"]
    )

    async def retained(connection, claim, result):
        accounting = {
            "action": "unknown",
            "budget": "retain",
            "release_permitted": False,
            "partial_lifecycle": {
                "phase": "bootstrap-workspace",
                "workflow_complete": False,
                "source_artifact_id": call["target"],
                "authority_generations": [
                    {"generation": j["generation"], "claim": j["claim"], "plan_sha256": digest(j["plan_json"])} for j in (original, previous_row, row)
                ],
            },
        }
        await connection.execute(
            "INSERT INTO harness_recovery_settlements(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
            "claim_holder,claim_attempt_id,claim_fence_token,payload_digest,accounting) "
            "VALUES('third-close',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)",
            record.operation_id,
            record.org_id,
            record.workspace_id,
            record.job_id,
            record.attempt_id,
            claim.holder,
            claim.attempt_id,
            claim.fence_token,
            digest(accounting),
            json.dumps(accounting),
        )

    async with paid.connect() as connection:
        await connection.execute("UPDATE harness_operation_leases SET expires_at=now()-interval '1 hour',runtime_deadline=now()-interval '1 hour'")
        result = await sweep_scoped_expired_leases(
            connection,
            principal=ResolvedPrincipal(record.org_id, record.workspace_id, "third-observer", frozenset({"workspace:recover"})),
            max_reconcile_attempts=1,
            on_settled=retained,
        )
        assert result.results[0].action == "unknown"
        await connection.execute("UPDATE harness_recovery_settlements SET delivered_at=clock_timestamp() WHERE receipt_id='third-close'")
        op = dict(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
        calls = await active_call_rows(connection, op["operation_id"], await connection.fetch("SELECT * FROM harness_provider_call_intent"))
        closure = await read(connection, op, lease, calls[0])
    op = await paid_operation(binding, op["operation_id"])
    observed = await bootstrap.registrar_snapshot(binding, op, calls[0]["idempotency_key"], calls[0]["fence_token"], reader_components=True)
    assert len(observed["journals"]) == 3 and journals_bound(closure, observed["journals"]) == row
    current = next(j for j in observed["revoked_bootstrap"]["journals"] if j["generation"] == row["generation"])
    assert current["inherited_components"] == component_anchor(closure)["retained_progress"]["components"]
    assert len(current["retained_progress"]["components"]) == 2
    async with paid.connect() as connection:
        await connection.execute("DELETE FROM workspace_bootstrap_authority WHERE generation=$1", previous_row["generation"])
    with pytest.raises(HTTPException, match="409"):
        await bootstrap.registrar_snapshot(binding, op, calls[0]["idempotency_key"], calls[0]["fence_token"], reader_components=True)
