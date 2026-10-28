# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Real shared operation and domain journals gate an original bootstrap retry."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from src.internal import domain_provider_recovery as owner
from src.shared.models.audit import AuditLog
from tests.internal.test_domain_dispatch_reauthorization import recovery as recovery
from tests.internal.test_paid_domain_operation_postgres import (
    ORG,
    lifecycle_session_window,
    start,
)
from tests.internal.test_paid_domain_operation_postgres import (
    kubernetes as kubernetes,
)
from tests.internal.test_paid_domain_operation_postgres import (
    paid as paid,
)
from tests.internal.test_paid_domain_operation_postgres import (
    pg_server as pg_server,
)
from tests.internal.test_paid_domain_operation_postgres import (
    pg_url as pg_url,
)
from tests.internal.test_paid_domain_operation_postgres import (
    store as store,
)


@pytest.fixture
async def bootstrap_interrupted(recovery, db_session, monkeypatch):
    from harness_jobs.execution import OperationExecutor
    from harness_jobs.execution_plan import admitted_steps, step_key
    from harness_jobs.identity import OperationRequest, encode_payload, payload_digest
    from harness_jobs.leases import _lease
    from harness_jobs.store import _record

    paid, body, cognito = recovery
    monkeypatch.setattr(owner, "domain_connect", paid.connect)
    monkeypatch.setattr(owner, "operation_connect", paid.connect)
    await lifecycle_session_window(paid)
    request = OperationRequest(
        action="provision",
        idempotency_key="approved-key",
        parameters={
            "runtime_config_sha256": "a" * 64,
            "lifecycle_artifact_id": "f" * 64,
            "lifecycle_policy_sha256": "e" * 64,
            "lifecycle_phase": "bootstrap-workspace",
            "credential_id": "spda1:10000000-0000-0000-0000-000000000001",
            "credential_service": "aws",
            "credential_label": "provider",
            "provider": "aws",
            "provider_account_id": "123456789012",
            "lifecycle_request": json.dumps({"mode": "existing-account-managed", "target_account_id": "123456789012", "region": "us-east-1"}),
            "execution_steps": json.dumps(
                [
                    {
                        "step_id": "bootstrap-workspace",
                        "provider": "superplane-lifecycle",
                        "operation_kind": "bootstrap-workspace",
                        "target": "f" * 64,
                    }
                ]
            ),
        },
    )
    async with paid.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET state='pending',request_payload=$1,plan_digest=$2", encode_payload(request), payload_digest(request)
        )
        await connection.execute("UPDATE harness_approval_consumption SET plan_digest=$1", payload_digest(request))
        await connection.execute("UPDATE operation_approvals SET request_payload=$1,plan_digest=$2", encode_payload(request), payload_digest(request))
        await connection.execute(
            "ALTER TABLE workspaces ADD COLUMN org_id uuid, ADD COLUMN provisioning_operation_id text,"
            "ADD COLUMN status text, ADD COLUMN cluster_id uuid"
        )
        await connection.execute(
            "UPDATE workspaces SET org_id=$1::text::uuid,provisioning_operation_id='original-operation',status='Provisioning'", ORG
        )
        await connection.execute(
            "CREATE TABLE workspace_lifecycle_artifacts(artifact_id text,org_id text,workspace_id text,"
            "source_operation_id text,source_payload_digest text,artifact_metadata_json text)"
        )
        await connection.execute(
            "INSERT INTO workspace_lifecycle_artifacts VALUES($1,$2,$3,'original-apply',$4,$5)",
            "f" * 64,
            ORG,
            body["workspace_id"],
            "d" * 64,
            json.dumps(
                {
                    "next_phase": "bootstrap-workspace",
                    "outputs": {"account_id": {"value": "123456789012"}, "cluster_endpoint_public_access": {"value": True}},
                }
            ),
        )
        for table in ("workspace_bootstrap_authority", "workspace_bootstrap_reservations", "workspace_lifecycle_effects", "cluster_memberships"):
            await connection.execute("CREATE TABLE " + table + "(workspace_id text)")
        await connection.execute("ALTER TABLE operation_reauthorizations ADD COLUMN scope text NOT NULL DEFAULT 'undispatched'")
    dispatched, credential = await start(paid)
    assert (await paid.post("/lease", {"operation_id": "original-operation"}, credential=credential)).status_code == 200
    async with paid.connect() as connection:
        record = _record(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = _lease(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    step = admitted_steps(record)[0]
    await OperationExecutor(lease, connect=paid.connect).record_intent(
        idempotency_key=step_key(record, step), provider=step.provider, operation_kind=step.operation_kind, target=step.target
    )
    expired = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Simulate passage of the original grant's lifetime in isolated Moto/SQL.
    items = paid.store.client.scan(TableName=paid.store.table)["Items"]
    for item in items:
        if item["sk"]["S"].startswith("DOMAIN_OPERATION#"):
            value = json.loads(item["mapping"]["S"])
            value["not_after"] = expired
            item["mapping"]["S"] = json.dumps(value)
            paid.store.client.put_item(TableName=paid.store.table, Item=item)
        elif item["sk"]["S"].startswith(("GRANT#", "AUTHORITY#")):
            item["expires_at"] = {"S": expired}
            paid.store.client.put_item(TableName=paid.store.table, Item=item)
    async with paid.connect() as connection:
        await connection.execute("UPDATE harness_operations SET state='running'")
        await connection.execute("UPDATE operation_approvals SET expires_at=clock_timestamp()-interval '1 hour'")
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 hour',runtime_deadline=clock_timestamp()-interval '1 hour'"
        )
        await connection.execute(
            "UPDATE operation_reauthorizations SET reauthorization_id='credential-renewal',scope='uncredentialed-planning',plan_digest=$1",
            record.plan_digest,
        )
    body.update(reauthorization_id="credential-renewal", expected_version=record.version)

    async def audit_session():
        yield db_session

    # get_db is the audit owner, independent of the real operation PostgreSQL pool.
    from src.shared.database import get_db as dependency

    paid.client._transport.app.dependency_overrides[dependency] = audit_session
    return paid, body, credential, lease, db_session


@pytest.fixture(params=[0, 1])
async def unstarted_bootstrap(bootstrap_interrupted, monkeypatch, request):
    from src.internal import domain_bootstrap_recovery as planning
    from src.internal.domain_operation_dispatch import paid_operation
    from src.internal.domain_operation_store import binding_for
    from src.shared.domain_bootstrap_boundary import QUALIFIED_SOURCES
    from src.shared.domain_bootstrap_recovery import record_id, validate

    image, source = list(QUALIFIED_SOURCES.items())[request.param]
    paid, body, _, lease, db = bootstrap_interrupted
    async with paid.connect() as connection:
        await connection.execute("UPDATE operation_reauthorizations SET scope='unstarted-bootstrap'")
        current_lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    operation = await paid_operation(binding_for("superplane", ORG), body["operation_id"])
    raw = paid.store._read("TENANT#tenant", "EXEC#" + lease.holder.rsplit("#", 1)[0])
    record = paid.store.authority.load_execution(invocation_id=lease.holder.rsplit("#", 1)[0], tenant_id="tenant")
    async with paid.connect() as connection:
        key = await connection.fetchval("SELECT idempotency_key FROM harness_provider_call_intent")
    now = datetime.now(UTC)
    evidence = {k: operation[k] for k in ("org_id", "workspace_id", "operation_id", "plan_digest")}
    evidence.update(
        version=1,
        evidence_kind="bootstrap-journal-barrier-v1",
        source_revision=source["revision"],
        source_hashes=dict(source["hashes"]),
        source_pod_uid=record.workload_binding,
        source_audit={"creation_event_id": "create", "terminal_event_ids": ["done"]},
        policy_sha256="e" * 64,
        source_key=key,
        source_fence=lease.fence_token,
        source_principal=lease.holder,
        workload_binding=record.workload_binding,
        source_pod_name=raw["pod_name"]["S"],
        source_acquired_at=current_lease["acquired_at"].isoformat(),
        storage_uid="original-claim",
        volume_uid="original-volume",
        inspection_sha256="a" * 64,
        source_image="qualified@" + image,
        checked_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=30)).isoformat(),
        credential_id="spda1:10000000-0000-0000-0000-000000000001",
        installation_id="installation",
        adp_org_id="tenant",
        account_id="123456789012",
        region="us-east-1",
    )
    evidence["record_id"] = record_id(evidence)
    authority = {k: evidence[k] for k in ("installation_id", "account_id", "region", "org_id", "workspace_id")}
    authority["subject"] = operation["requester"]
    monkeypatch.setattr(planning, "domain_connect", paid.connect)
    monkeypatch.setattr(planning, "read_evidence", lambda _, **options: validate(evidence, **options))
    monkeypatch.setattr(planning, "read_authority", lambda _: authority)
    audit = AuditLog(
        org_id="tenant",
        event_type="paid_domain_provider_session_issued",
        actor_id=lease.holder,
        details={
            "operation_id": body["operation_id"],
            "credential_id": evidence["credential_id"],
            "expires_at": (now - timedelta(minutes=30)).isoformat(),
        },
    )
    db.add(audit)
    await db.commit()
    return paid, body, evidence, audit, db


async def test_original_bootstrap_can_resume_only_after_independent_journal_barrier(unstarted_bootstrap):
    paid, body, evidence, audit, db = unstarted_bootstrap
    async with paid.connect() as connection:
        original = dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption"))
    response = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert response.status_code == 200, response.text
    async with paid.connect() as connection:
        row = await connection.fetchrow("SELECT * FROM harness_provider_retries")
        proof = json.loads(row["proof"])
        assert row["recovery_scope"] == "unstarted-bootstrap"
        assert proof["issuance_audit_ids"] == [str(audit.id)]
        assert proof["owner_evidence_id"] == evidence["record_id"]
        assert proof["bootstrap_mutations_started"] is False
        assert dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption")) == original
        assert await connection.fetchval("SELECT attempts FROM harness_operation_leases") == 1
    assert await db.get(AuditLog, audit.id) is not None


@pytest.mark.parametrize(
    "change",
    [
        "authority",
        "reservation",
        "network-intent",
        "membership",
        "artifact",
        "source-image",
        "source-code",
        "source-policy",
        "expired-evidence",
        "wrong-pod",
        "session-live",
        "expiry-missing",
        "wrong-credential",
        "fresh-grant",
    ],
)
async def test_bootstrap_retry_refuses_any_mutation_or_unproven_source(unstarted_bootstrap, change):
    paid, body, evidence, audit, db = unstarted_bootstrap
    tables = {
        "authority": "workspace_bootstrap_authority",
        "reservation": "workspace_bootstrap_reservations",
        "network-intent": "workspace_lifecycle_effects",
        "membership": "cluster_memberships",
    }
    if change in tables:
        async with paid.connect() as connection:
            await connection.execute("INSERT INTO " + tables[change] + " VALUES($1)", body["workspace_id"])
    elif change == "artifact":
        async with paid.connect() as connection:
            await connection.execute("INSERT INTO workspace_lifecycle_artifacts(source_operation_id) VALUES($1)", body["operation_id"])
    elif change == "source-image":
        evidence["source_image"] = "different@sha256:" + "0" * 64
    elif change == "source-code":
        evidence["source_hashes"]["workspace_provisioning/runtime.py"] = "0" * 64
    elif change == "source-policy":
        evidence["policy_sha256"] = "0" * 64
    elif change == "expired-evidence":
        evidence["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif change == "wrong-pod":
        evidence["workload_binding"] = "another-pod"
    elif change == "fresh-grant":
        async with paid.connect() as connection:
            await connection.execute("UPDATE harness_operation_leases SET runtime_deadline=clock_timestamp()+interval '1 minute'")
    else:
        details = dict(audit.details)
        if change == "session-live":
            details["expires_at"] = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        elif change == "expiry-missing":
            del details["expires_at"]
        else:
            details["credential_id"] = "another-provider"
        audit.details = details
        await db.commit()
    response = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert response.status_code == 409, response.text
    async with paid.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == 0
        assert await connection.fetchval("SELECT stage FROM harness_provider_call_intent") == "intended"


@pytest.fixture
async def denied_bootstrap(unstarted_bootstrap):
    import hashlib

    from src.shared.domain_bootstrap_boundary import QUALIFIED_SOURCES
    from src.shared.domain_bootstrap_denial import KIND, SOURCE_HASHES, SOURCE_IMAGE, journal_identity

    paid, body, evidence, audit, db = unstarted_bootstrap
    source = QUALIFIED_SOURCES[SOURCE_IMAGE]
    evidence.update(
        source_image="qualified@" + SOURCE_IMAGE,
        source_revision=source["revision"],
        source_hashes=dict(source["hashes"]),
        evidence_kind=KIND,
        denial_source_hashes=SOURCE_HASHES,
    )
    claim = "c" * 64
    generation = hashlib.sha256((body["operation_id"] + ":" + claim).encode()).hexdigest()
    cluster = "arn:aws:eks:us-east-1:123456789012:cluster/fixture"
    stem = "sp-bootstrap-" + generation[:24]
    first = {
        "key": "registrar-entry",
        "kind": "eks-entry",
        "actor": "registrar",
        "cluster_arn": cluster,
        "generation": generation,
        "principal_arn": "arn:aws:iam::123456789012:role/registrar",
        "groups": [stem + ":registrar"],
        "username": stem + ":registrar:{{SessionName}}",
        "client_token": hashlib.sha256((generation + ":registrar").encode()).hexdigest(),
        "lifetime": "temporary",
    }
    row = {
        **{k: body[k] for k in ("operation_id", "org_id", "workspace_id")},
        "cluster_arn": cluster,
        "generation": generation,
        "claim": claim,
        "revoked": True,
        "plan_json": json.dumps({"version": 1, "grants": [first, {**first, "key": "registrar-policy", "kind": "eks-policy"}]}),
        "progress_json": json.dumps({"phase": "revoked", "complete": True, "registrar-entry": {"phase": "revoked", "identity": None}}),
    }
    evidence["denied_grant"] = {
        **journal_identity(row, complete=True),
        "denied_request_verified": True,
        "absence_verified": True,
        "event_ids": ["aws-denial"],
        "cloudtrail_sha256": "a" * 64,
        "inventory_sha256": "b" * 64,
    }
    async with paid.connect() as c:
        await c.execute("DROP TABLE workspace_bootstrap_authority")
        await c.execute(
            "CREATE TABLE workspace_bootstrap_authority (workspace_id text, operation_id text, org_id text, cluster_arn text, "
            "generation text, claim text, revoked boolean, plan_json text, progress_json text)"
        )
        await c.execute(
            "INSERT INTO workspace_bootstrap_authority VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            *[
                row[k]
                for k in ("workspace_id", "operation_id", "org_id", "cluster_arn", "generation", "claim", "revoked", "plan_json", "progress_json")
            ],
        )
        metadata = json.loads(await c.fetchval("SELECT artifact_metadata_json FROM workspace_lifecycle_artifacts"))
        metadata["outputs"]["cluster_arn"] = {"value": cluster}
        await c.execute("UPDATE workspace_lifecycle_artifacts SET artifact_metadata_json=$1", json.dumps(metadata))
    return paid, body, evidence, row


async def test_denied_first_grant_retry_retains_positive_revocation_and_attempts(denied_bootstrap):
    paid, body, evidence, journal = denied_bootstrap
    async with paid.connect() as c:
        before = dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
    result = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert result.status_code == 200, result.text
    async with paid.connect() as c:
        proof = json.loads(await c.fetchval("SELECT proof FROM harness_provider_retries"))
        assert proof["bootstrap_mutations_started"] is True
        assert proof["bootstrap_grants_created"] is False
        assert proof["bootstrap_journal_revoked"] is True
        assert proof["denied_grant"] == evidence["denied_grant"]
        assert dict(await c.fetchrow("SELECT * FROM workspace_bootstrap_authority")) == journal
        assert dict(await c.fetchrow("SELECT * FROM harness_approval_consumption")) == before
        assert await c.fetchval("SELECT attempts FROM harness_operation_leases") == 1


@pytest.mark.parametrize(
    "fault",
    [
        "not-revoked",
        "not-complete",
        "identity",
        "second-grant",
        "extra-journal",
        "claim",
        "plan",
        "cluster",
        "reservation",
        "network",
        "membership",
        "artifact",
        "absent-label",
        "wrong-image",
        "denial-hash",
        "event",
        "absence",
    ],
)
async def test_denied_retry_refuses_ambiguous_journals_and_absence_claims(denied_bootstrap, fault):
    paid, body, evidence, journal = denied_bootstrap
    async with paid.connect() as c:
        if fault in {"not-revoked", "not-complete", "identity", "second-grant"}:
            progress = json.loads(journal["progress_json"])
            if fault == "not-revoked":
                await c.execute("UPDATE workspace_bootstrap_authority SET revoked=false")
            elif fault == "not-complete":
                del progress["complete"]
            elif fault == "identity":
                progress["registrar-entry"]["identity"] = {"arn": "observed"}
            else:
                progress["registrar-policy"] = {"phase": "revoked", "identity": None}
            await c.execute("UPDATE workspace_bootstrap_authority SET progress_json=$1", json.dumps(progress))
        elif fault == "extra-journal":
            await c.execute("INSERT INTO workspace_bootstrap_authority SELECT * FROM workspace_bootstrap_authority")
        elif fault == "claim":
            await c.execute("UPDATE workspace_bootstrap_authority SET claim=$1", "d" * 64)
        elif fault == "plan":
            plan = json.loads(journal["plan_json"])
            plan["grants"][1]["lifetime"] = "workspace"
            await c.execute("UPDATE workspace_bootstrap_authority SET plan_json=$1", json.dumps(plan))
        elif fault == "cluster":
            metadata = json.loads(await c.fetchval("SELECT artifact_metadata_json FROM workspace_lifecycle_artifacts"))
            metadata["outputs"]["cluster_arn"]["value"] += "-other"
            await c.execute("UPDATE workspace_lifecycle_artifacts SET artifact_metadata_json=$1", json.dumps(metadata))
        elif fault in {"reservation", "network", "membership"}:
            table = {
                "reservation": "workspace_bootstrap_reservations",
                "network": "workspace_lifecycle_effects",
                "membership": "cluster_memberships",
            }[fault]
            await c.execute("INSERT INTO " + table + " VALUES($1)", body["workspace_id"])
        elif fault == "artifact":
            await c.execute("INSERT INTO workspace_lifecycle_artifacts(source_operation_id) VALUES($1)", body["operation_id"])
        elif fault == "absent-label":
            evidence["evidence_kind"] = "bootstrap-journal-barrier-v1"
        elif fault == "wrong-image":
            from src.shared.domain_bootstrap_boundary import SOURCE_HASHES, SOURCE_IMAGE_DIGEST, SOURCE_REVISION

            evidence.update(source_image="qualified@" + SOURCE_IMAGE_DIGEST, source_revision=SOURCE_REVISION, source_hashes=SOURCE_HASHES)
        elif fault == "denial-hash":
            evidence["denial_source_hashes"] = {}
        elif fault == "event":
            evidence["denied_grant"]["event_ids"] = []
        else:
            evidence["denied_grant"]["absence_verified"] = False
    result = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert result.status_code == 409, result.text
    async with paid.connect() as c:
        assert await c.fetchval("SELECT count(*) FROM harness_provider_retries") == 0
        assert await c.fetchval("SELECT stage FROM harness_provider_call_intent") == "intended"


@pytest.mark.parametrize("fault", [None, "live-session", "changed-fence", "changed-holder", "completed-call", "cleanup-not-complete"])
async def test_owner_cleanup_requires_expired_current_call_and_protected_snapshot(denied_bootstrap, fault, monkeypatch):
    from src.internal import domain_bootstrap_recovery as bootstrap
    from src.internal.domain_operation_dispatch import paid_operation
    from src.internal.domain_operation_runtime import bootstrap_store
    from src.internal.domain_operation_store import binding_for

    paid, body, evidence, journal = denied_bootstrap
    binding = binding_for("superplane", ORG)
    operation = await paid_operation(binding, body["operation_id"])
    async with paid.connect() as c:
        lease = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
        call = dict(await c.fetchrow("SELECT * FROM harness_provider_call_intent"))
    # The fixture's SQLAlchemy audit session is available from the overridden
    # dependency, independent of the real shared/domain PostgreSQL store.
    from src.shared.database import get_db

    async for db in paid.client._transport.app.dependency_overrides[get_db]():
        if fault == "live-session":
            from sqlalchemy import select

            audit = (await db.execute(select(AuditLog))).scalars().one()
            audit.details = {**audit.details, "expires_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat()}
            await db.commit()
        elif fault == "changed-fence":
            call["fence_token"] += 1
        elif fault == "changed-holder":
            lease["holder"] = "another#1"
        elif fault == "completed-call":
            call["stage"] = "reconciled"
        if fault and fault != "cleanup-not-complete":
            with pytest.raises(Exception):
                await bootstrap.cleanup_authority(db, bootstrap_store(), binding, operation, lease, call)
        else:
            result = await bootstrap.cleanup_authority(db, bootstrap_store(), binding, operation, lease, call)
            assert result["original_authority_expired"] and result["issued_sessions_expired"]
            assert result["source_fence"] == call["fence_token"]
            if fault == "cleanup-not-complete":
                with pytest.raises(Exception):
                    await bootstrap.cleanup_snapshot(binding, operation, complete=False)
            else:
                assert await bootstrap.cleanup_snapshot(binding, operation, complete=True) == journal


@pytest.mark.parametrize("fault", [None, "live-observer", "unbound", "wrong-source", "live-grant", "not-revoked"])
async def test_denied_retry_after_observer_keeps_original_execution_proof(denied_bootstrap, fault):
    from harness_jobs.identity import ResolvedPrincipal
    from harness_jobs.leases import fence_expired_lease

    paid, body, evidence, journal = denied_bootstrap
    async with paid.connect() as c:
        original = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
        observer = ResolvedPrincipal(body["org_id"], body["workspace_id"], "observer", frozenset({"workspace:recover"}))
        claim = await fence_expired_lease(c, operation_id=body["operation_id"], recovery_principal=None if fault == "unbound" else observer)
        assert claim is not None
        if fault != "live-observer":
            await c.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',"
                "runtime_deadline=clock_timestamp()-interval '1 second'"
            )
        if fault == "not-revoked":
            await c.execute("UPDATE workspace_bootstrap_authority SET revoked=false")
        before = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
    if fault == "wrong-source":
        evidence["source_principal"] = "different#1"
    elif fault == "live-grant":
        # An observer claim is not proof that every original execution grant expired.
        for item in paid.store.client.scan(TableName=paid.store.table)["Items"]:
            if item["sk"]["S"].startswith("GRANT#"):
                item["expires_at"] = {"S": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()}
                paid.store.client.put_item(TableName=paid.store.table, Item=item)
    response = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert response.status_code == (409 if fault else 200), response.text
    async with paid.connect() as c:
        current = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
        if fault:
            assert current == before
            assert await c.fetchval("SELECT count(*) FROM harness_provider_retries") == 0
        else:
            receipt = await c.fetchrow("SELECT * FROM harness_provider_retries")
            assert receipt["source_fence"] == original["fence_token"]
            assert receipt["source_attempt_id"] == original["attempt_id"]
            assert current["fence_token"] == claim.lease.fence_token + 1
            assert current["attempts"] == original["attempts"]
            assert current["max_attempts"] == original["max_attempts"]
            assert dict(await c.fetchrow("SELECT * FROM workspace_bootstrap_authority")) == journal
            assert json.loads(receipt["proof"])["owner_evidence"]["source_principal"] == original["holder"]


@pytest.mark.parametrize(
    "fault", [None, "receipt", "key", "fence", "version", "journal", "extra-journal", "reservation", "foreign", "proof", "absent-label"]
)
async def test_later_unstarted_attempt_requires_exact_consumed_revocation(denied_bootstrap, monkeypatch, fault):
    from src.internal import domain_bootstrap_recovery as bootstrap
    from src.internal.domain_operation_dispatch import paid_operation
    from src.internal.domain_operation_store import binding_for, harness
    from src.shared.domain_bootstrap_recovery import record_id, validate
    from src.shared.domain_bootstrap_retained import KIND

    paid, body, evidence, journal = denied_bootstrap
    response = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert response.status_code == 200, response.text
    binding = binding_for("superplane", ORG)
    monkeypatch.setattr(bootstrap, "operation_connect", paid.connect)
    operation = await paid_operation(binding, body["operation_id"])
    async with paid.connect() as c:
        prior = dict(await c.fetchrow("SELECT * FROM harness_provider_retries"))
    key, fence = prior["replacement_key"], prior["source_fence"] + 2
    retained = await bootstrap.retained_revocation(binding, operation, key, fence, journal)
    current = {**evidence, "evidence_kind": KIND, "source_key": key, "source_fence": fence, "retained_revocation": retained}
    current.pop("denied_grant")
    current.pop("denial_source_hashes")
    current["record_id"] = record_id(current)
    request = harness("identity").decode_payload(operation["request_payload"])
    original_proof = prior["proof"]
    if fault == "receipt":
        retained["reauthorization_id"] = "different"
    elif fault == "key":
        current["source_key"] = "another-call"
    elif fault == "fence":
        current["source_fence"] = prior["source_fence"]
    elif fault == "version":
        operation["version"] += 1
    elif fault == "foreign":
        retained["journal"]["workspace_id"] = "other"
    elif fault == "proof":
        retained["proof_sha256"] = "0" * 64
    elif fault == "absent-label":
        current["evidence_kind"] = "bootstrap-journal-barrier-v1"
    async with paid.connect() as c:
        if fault == "journal":
            await c.execute("UPDATE workspace_bootstrap_authority SET revoked=false")
        elif fault == "extra-journal":
            await c.execute("INSERT INTO workspace_bootstrap_authority SELECT * FROM workspace_bootstrap_authority")
        elif fault == "reservation":
            await c.execute("INSERT INTO workspace_bootstrap_reservations VALUES($1)", body["workspace_id"])
    current["record_id"] = record_id(current)
    if fault:
        with pytest.raises(Exception):
            validate(current)
            await bootstrap.untouched(binding, operation, request, current)
    else:
        validate(current)
        assert await bootstrap.untouched(binding, operation, request, current)
    async with paid.connect() as c:
        assert await c.fetchval("SELECT proof FROM harness_provider_retries") == original_proof
        assert await c.fetchval("SELECT attempts FROM harness_operation_leases") == 1


@pytest.mark.parametrize("fault", [None, "actor", "count", "ceiling", "cap", "missing-authorization"])
@pytest.mark.parametrize("complete_acquisition,additional_attempts", [(False, 5), (True, 1), (True, 10)])
async def test_gateway_binds_extension_to_actual_exhausted_lease(
    denied_bootstrap, monkeypatch, db_session, fault, complete_acquisition, additional_attempts
):
    from harness_jobs.execution import OperationExecutor
    from harness_jobs.leases import acquire

    from src.internal import domain_bootstrap_recovery as bootstrap
    from src.internal.domain_operation_dispatch import paid_operation
    from src.internal.domain_operation_store import binding_for
    from src.shared.domain_bootstrap_recovery import record_id
    from src.shared.domain_bootstrap_retained import KIND

    paid, body, evidence, journal = denied_bootstrap
    previous_limit = 10 if complete_acquisition else 5
    async with paid.connect() as c:
        original = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
    response = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert response.status_code == 200, response.text
    binding = binding_for("superplane", ORG)
    monkeypatch.setattr(bootstrap, "operation_connect", paid.connect)
    async with paid.connect() as c:
        prior = dict(await c.fetchrow("SELECT * FROM harness_provider_retries"))
        lease = await acquire(c, operation_id=body["operation_id"], holder=original["holder"], attempt_id=original["attempt_id"])
    await OperationExecutor(lease, connect=paid.connect).record_intent(
        idempotency_key=prior["replacement_key"], provider="superplane-lifecycle", operation_kind="bootstrap-workspace", target="f" * 64
    )
    async with paid.connect() as c:
        # Exhaustion is fixture state only. Production recovery reads these counts.
        await c.execute(
            "UPDATE harness_operation_leases SET attempts=$1,max_attempts=$1,expires_at=now()-interval '1 hour',"
            "runtime_deadline=now()-interval '1 hour'",
            previous_limit,
        )
        stopped = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
        call = dict(await c.fetchrow("SELECT * FROM harness_provider_call_intent WHERE idempotency_key=$1", prior["replacement_key"]))
    operation = await paid_operation(binding, body["operation_id"])
    retained = await bootstrap.retained_revocation(binding, operation, call["idempotency_key"], call["fence_token"], journal)
    evidence.pop("denied_grant")
    evidence.pop("denial_source_hashes")
    evidence.update(
        evidence_kind=KIND,
        source_key=call["idempotency_key"],
        source_fence=call["fence_token"],
        source_acquired_at=stopped["acquired_at"].isoformat(),
        retained_revocation=retained,
    )
    if complete_acquisition:
        from src.shared.domain_bootstrap_boundary import QUALIFIED_SOURCES
        from src.shared.domain_bootstrap_revoked import ACQUISITION_KIND

        row = registrar_row(journal)
        plan = json.loads(row["plan_json"])
        plan["grants"][2].update(actor="registrar", lifetime="resource")
        plan["grants"][2]["body"].update(apiVersion="v1", metadata={"name": "superplane-system"})
        row["plan_json"] = json.dumps(plan)
        row = acquisition_row(row, complete=True)
        async with paid.connect() as c:
            await c.execute(
                "INSERT INTO workspace_bootstrap_authority VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
                *[
                    row[k]
                    for k in ("workspace_id", "operation_id", "org_id", "cluster_arn", "generation", "claim", "revoked", "plan_json", "progress_json")
                ],
            )
        snapshot = await bootstrap.registrar_snapshot(
            binding, operation, call["idempotency_key"], call["fence_token"], retained_namespace=True, acquisition=True
        )
        source_image = "sha256:77695ebc2e5d141181908fa44020b88b0bdb6e1ff44f64cc0b23f1ee00fe6890"
        qualified = QUALIFIED_SOURCES[source_image]
        evidence.pop("retained_revocation")
        evidence.update(
            evidence_kind=ACQUISITION_KIND,
            revoked_bootstrap=snapshot["revoked_bootstrap"],
            source_image="qualified@" + source_image,
            source_revision=qualified["revision"],
            source_hashes=qualified["hashes"],
        )
    evidence["record_id"] = record_id(evidence)
    extension = dict(
        authorized_by=operation["requester"],
        authorization="Authorize up to ten additional attempts after full cleanup" if complete_acquisition else "Authorize five additional attempts",
        previous_limit=previous_limit,
        recorded_attempts=previous_limit,
        additional_attempts=additional_attempts,
    )
    evidence["attempt_extension"] = extension
    if fault == "actor":
        extension["authorized_by"] = "other"
    if fault == "count":
        stopped["attempts"] = previous_limit - 1
    if fault == "ceiling":
        stopped["max_attempts"] = previous_limit + 1
    if fault == "cap":
        extension["additional_attempts"] = 11 if complete_acquisition else 6
    if fault == "missing-authorization":
        extension.pop("authorization")
    if fault:
        with pytest.raises(ValueError):
            await bootstrap.prove(db_session, paid.store, binding, operation, stopped, call)
    else:
        proof = await bootstrap.prove(db_session, paid.store, binding, operation, stopped, call)
        assert proof["attempt_extension"] == proof["owner_evidence"]["attempt_extension"] == extension
    async with paid.connect() as c:
        assert await c.fetchval("SELECT attempts FROM harness_operation_leases") == previous_limit
        assert await c.fetchval("SELECT max_attempts FROM harness_operation_leases") == previous_limit
        assert dict(await c.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", journal["generation"])) == journal

    if not fault:
        from harness_jobs.identity import ResolvedPrincipal
        from harness_jobs.provider_retry import recover_uncredentialed

        async def authorize(*args):
            return datetime.now(UTC) + timedelta(hours=1)

        async def prove(current, lease, call):
            # The Gateway composition joins requester from the paid admission.
            return await bootstrap.prove(db_session, paid.store, binding, {**operation, **current}, lease, call)

        async with paid.connect() as c:
            second = await recover_uncredentialed(
                c,
                principal=ResolvedPrincipal(ORG, operation["workspace_id"], operation["requester"], frozenset({"workspace:provision"})),
                operation_id=operation["operation_id"],
                expected_version=operation["version"],
                reauthorization_id="second-retained-decision",
                authorize=authorize,
                prove_not_started=prove,
                recovery_scope="unstarted-bootstrap",
            )
        operation = await paid_operation(binding, body["operation_id"])
        if complete_acquisition:
            async with paid.connect() as c:
                assert await c.fetchval("SELECT attempts FROM harness_operation_leases") == 10
                assert await c.fetchval("SELECT max_attempts FROM harness_operation_leases") == 10 + additional_attempts
                assert dict(await c.fetchrow("SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", row["generation"])) == row
        else:
            next_reference = await bootstrap.retained_revocation(binding, operation, second["replacement_key"], call["fence_token"] + 2, journal)
            assert next_reference["reauthorization_id"] == second["reauthorization_id"]
            assert next_reference["journal"] == retained["journal"]


def registrar_row(previous):
    import hashlib

    claim = "d" * 64
    generation = hashlib.sha256((previous["operation_id"] + ":" + claim).encode()).hexdigest()
    entry = json.loads(previous["plan_json"])["grants"][0]
    stem = "sp-bootstrap-" + generation[:24]
    entry.update(
        generation=generation,
        groups=[stem + ":registrar"],
        username=stem + ":registrar:{{SessionName}}",
        client_token=hashlib.sha256((generation + ":registrar").encode()).hexdigest(),
    )
    policy = {
        **entry,
        "key": "registrar-policy",
        "kind": "eks-policy",
        "policy_arn": "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",
        "scope": {"type": "cluster"},
    }
    namespace = {
        "key": "workspace-namespace",
        "kind": "kubernetes",
        "generation": generation,
        "cluster_arn": entry["cluster_arn"],
        "body": {"kind": "Namespace"},
    }
    identity = {k: entry[k] for k in ("generation", "groups", "username")}
    identity["arn"] = entry["cluster_arn"].replace(":cluster/", ":access-entry/") + "/role/123456789012/registrar/immutable"
    progress = {
        "phase": "revoked",
        "complete": True,
        "registrar-entry": {"phase": "revoked", "identity": identity},
        "registrar-policy": {
            "phase": "revoked",
            "identity": {
                **identity,
                "policy_arn": policy["policy_arn"],
                "scope": {"type": "cluster", "namespaces": []},
                "associated_at": "2026-10-13T10:15:58Z",
            },
        },
    }
    return {
        **previous,
        "claim": claim,
        "generation": generation,
        "plan_json": json.dumps({"version": 1, "grants": [entry, policy, namespace]}),
        "progress_json": json.dumps(progress),
    }


def acquisition_row(row, *, complete=False):
    """Synthetic native grant prefix with a positively revoked lost acknowledgement."""
    import hashlib

    from src.shared.domain_bootstrap_acquisition import PREFIX

    plan, progress = json.loads(row["plan_json"]), json.loads(row["progress_json"])
    generation = row["generation"]
    stem = "sp-bootstrap-" + generation[:24]
    namespace = plan["grants"][2]
    namespace["body"]["metadata"]["labels"] = {"superplane.aws-e/bootstrap-owner": row["workspace_id"]}
    progress["workspace-namespace"] = {
        "phase": "adopted",
        "identity": {"uid": "retained-namespace", "generation": "a" * 64, "digest": "b" * 64, "labels": namespace["body"]["metadata"]["labels"]},
    }
    for key in PREFIX[3:]:
        actor = key.split("-")[0]
        lifetime = "workspace" if actor == "supervisor" else "temporary"
        if key.endswith("-entry"):
            spec = {
                **plan["grants"][0],
                "key": key,
                "actor": actor,
                "lifetime": lifetime,
                "principal_arn": "arn:aws:iam::123456789012:role/" + actor,
                "groups": [stem + ":" + actor],
                "username": stem + ":" + actor + ":{{SessionName}}",
                "client_token": hashlib.sha256((generation + ":" + actor).encode()).hexdigest(),
            }
            identity = {k: spec[k] for k in ("generation", "groups", "username")}
            identity["arn"] = row["cluster_arn"].replace(":cluster/", ":access-entry/") + "/role/123456789012/" + actor + "/immutable"
        else:
            spec = {
                "key": key,
                "kind": "kubernetes",
                "actor": actor,
                "lifetime": lifetime,
                "generation": generation,
                "cluster_arn": row["cluster_arn"],
                "body": {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": ("ClusterRole" if "-cluster-" in key else "Role") + ("Binding" if key.endswith("binding") else ""),
                    "metadata": {"name": stem + "-" + key},
                },
            }
            identity = {"uid": key + "-uid", "generation": generation, "digest": "e" * 64}
        plan["grants"].append(spec)
        if complete or len(plan["grants"]) <= 14:
            progress[key] = {"phase": "revoked", "identity": None if key == "installer-namespace-role" else identity}
            if complete:
                progress[key]["identity"] = identity
    if complete:
        from src.shared.domain_bootstrap_acquisition import CLEANUP_PREFIX

        for key in CLEANUP_PREFIX:
            metadata = {"name": stem + "-retirement", "annotations": {"superplane.aws-e/authority-generation": generation}}
            if key == "retirement-fence-policy":
                body = {
                    "apiVersion": "admissionregistration.k8s.io/v1",
                    "kind": "ValidatingAdmissionPolicy",
                    "metadata": metadata,
                    "spec": {"validations": [{"expression": "true", "message": "dedicated workspace retirement has closed workload admission"}]},
                }
            elif key == "retirement-fence-binding":
                body = {
                    "apiVersion": "admissionregistration.k8s.io/v1",
                    "kind": "ValidatingAdmissionPolicyBinding",
                    "metadata": metadata,
                    "spec": {"policyName": stem + "-retirement", "validationActions": ["Deny"]},
                }
            else:
                scope, kind = key.removeprefix("cleanup-").split("-")
                metadata["name"] = stem + "-cleanup-" + scope
                if scope != "cluster":
                    metadata["namespace"] = "superplane-system" if scope == "namespace" else "kube-system"
                body = {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": ("ClusterRole" if scope == "cluster" else "Role") + ("Binding" if kind == "binding" else ""),
                    "metadata": metadata,
                }
            plan["grants"].append(
                {
                    "key": key,
                    "kind": "kubernetes",
                    "actor": "registrar",
                    "lifetime": "workspace",
                    "original_allocation_id": "original-allocation",
                    "generation": generation,
                    "cluster_arn": row["cluster_arn"],
                    "body": body,
                }
            )
            progress[key] = {"phase": "revoked", "identity": {"uid": key + "-uid", "generation": generation, "digest": "e" * 64}}
    return {**row, "plan_json": json.dumps(plan), "progress_json": json.dumps(progress)}


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing-old",
        "extra",
        "namespace",
        "unrevoked",
        "reservation",
        "membership",
        "receipt",
        "source",
        "absent-label",
        "changed-old",
        "artifact",
    ],
)
@pytest.mark.parametrize(
    "source_image",
    [
        "sha256:973f97e714f49acd37a9ad00aa761845fd12a17a9d26fd01282c7a60797c0008",
        "sha256:9b77966b012974cd2610d1dc45ed1faaf2ebb33b2e68a7ba09d7c1c8883b4827",
        "sha256:042f6e3dbb6e7ac7336b0bab10e9b6992ae2e7b343add2d2984a71a1e0916adc",
        "sha256:5d2a7e122882b6590fce923bda9134ab1343271d5fe556e82e35cb56f5ad21ca",
        "sha256:dbbf2eb4b51c61e387e6e4d13a2b141625ade8fa265d1d293fa6fcf0b968f5f1",
    ],
)
async def test_registrar_retry_preserves_all_prior_journals_and_refuses_kubernetes_intent(denied_bootstrap, monkeypatch, fault, source_image):
    from src.internal import domain_bootstrap_recovery as bootstrap
    from src.internal.domain_operation_dispatch import paid_operation
    from src.internal.domain_operation_store import binding_for, harness
    from src.shared.domain_bootstrap_boundary import QUALIFIED_SOURCES
    from src.shared.domain_bootstrap_recovery import record_id, validate
    from src.shared.domain_bootstrap_revoked import ACQUISITION_KIND, KIND, NAMESPACE_KIND

    paid, body, evidence, old = denied_bootstrap
    response = await paid.post("/recover-unstarted-bootstrap", body, role="producer")
    assert response.status_code == 200, response.text
    binding = binding_for("superplane", ORG)
    monkeypatch.setattr(bootstrap, "operation_connect", paid.connect)
    operation = await paid_operation(binding, body["operation_id"])
    row = registrar_row(old)
    kind = KIND
    namespace_retained = QUALIFIED_SOURCES[source_image].get("namespace_prefix") is True
    if namespace_retained:
        plan = json.loads(row["plan_json"])
        plan["grants"][2].update(actor="registrar", lifetime="resource")
        plan["grants"][2]["body"].update(apiVersion="v1", metadata={"name": "superplane-system"})
        row["plan_json"] = json.dumps(plan)
        progress = json.loads(row["progress_json"])
        progress["workspace-namespace"] = {"phase": "grant_intent"}
        row["progress_json"] = json.dumps(progress)
        kind = NAMESPACE_KIND
    acquisition = QUALIFIED_SOURCES[source_image].get("acquisition_prefix") is True
    if acquisition:
        row = acquisition_row(row)
        kind = ACQUISITION_KIND
    async with paid.connect() as c:
        prior = dict(await c.fetchrow("SELECT * FROM harness_provider_retries"))
        await c.execute(
            "INSERT INTO workspace_bootstrap_authority VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            *[
                row[k]
                for k in ("workspace_id", "operation_id", "org_id", "cluster_arn", "generation", "claim", "revoked", "plan_json", "progress_json")
            ],
        )
    key, fence = prior["replacement_key"], prior["source_fence"] + 2
    snapshot = await bootstrap.registrar_snapshot(binding, operation, key, fence, retained_namespace=namespace_retained, acquisition=acquisition)
    assert len(snapshot["revoked_bootstrap"]["journals"]) == 2
    source = QUALIFIED_SOURCES[source_image]
    assert source["registrar_prefix"] is True
    current = {
        **evidence,
        "evidence_kind": kind,
        "source_key": key,
        "source_fence": fence,
        "source_image": "qualified@" + source_image,
        "source_revision": source["revision"],
        "source_hashes": source["hashes"],
        "revoked_bootstrap": snapshot["revoked_bootstrap"],
    }
    current.pop("denied_grant")
    current.pop("denial_source_hashes")
    current["record_id"] = record_id(current)
    request = harness("identity").decode_payload(operation["request_payload"])
    async with paid.connect() as c:
        if fault == "missing-old":
            await c.execute("DELETE FROM workspace_bootstrap_authority WHERE generation=$1", old["generation"])
        elif fault == "extra":
            await c.execute(
                "INSERT INTO workspace_bootstrap_authority SELECT * FROM workspace_bootstrap_authority WHERE generation=$1", row["generation"]
            )
        elif fault == "namespace":
            progress = json.loads(row["progress_json"])
            progress["workspace-namespace"] = {"phase": "revoked"}
            await c.execute("UPDATE workspace_bootstrap_authority SET progress_json=$1 WHERE generation=$2", json.dumps(progress), row["generation"])
        elif fault == "unrevoked":
            await c.execute("UPDATE workspace_bootstrap_authority SET revoked=false WHERE generation=$1", row["generation"])
        elif fault == "changed-old":
            await c.execute("UPDATE workspace_bootstrap_authority SET plan_json='{}' WHERE generation=$1", old["generation"])
        elif fault in {"reservation", "membership"}:
            table = "workspace_bootstrap_reservations" if fault == "reservation" else "cluster_memberships"
            await c.execute("INSERT INTO " + table + " VALUES($1)", body["workspace_id"])
        elif fault == "artifact":
            await c.execute("INSERT INTO workspace_lifecycle_artifacts(source_operation_id) VALUES($1)", body["operation_id"])
    if fault == "receipt":
        current["revoked_bootstrap"]["predecessor"]["proof_sha256"] = "0" * 64
    elif fault == "source":
        image, source = next(iter(QUALIFIED_SOURCES.items()))
        current.update(source_image="qualified@" + image, source_revision=source["revision"], source_hashes=source["hashes"])
    elif fault == "absent-label":
        current["evidence_kind"] = "bootstrap-journal-barrier-v1"
    if fault:
        with pytest.raises(Exception):
            validate(current)
            await bootstrap.untouched(binding, operation, request, current)
    else:
        validate(current)
        assert await bootstrap.untouched(binding, operation, request, current)
        proof = {
            "evidence_kind": kind,
            "owner_evidence": current,
            "revoked_bootstrap": current["revoked_bootstrap"],
            "bootstrap_mutations_started": True,
            "bootstrap_grants_created": True,
            "bootstrap_journal_revoked": True,
            "bootstrap_components_started": namespace_retained,
        }
        harness("provider_retry").bootstrap_revoked_predecessor(proof, prior)
    async with paid.connect() as c:
        assert await c.fetchval("SELECT proof FROM harness_provider_retries") == prior["proof"]
        assert await c.fetchval("SELECT attempts FROM harness_operation_leases") == 1
