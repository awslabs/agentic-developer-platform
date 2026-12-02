# ruff: noqa: F811 -- Imported PostgreSQL fixtures are injected by pytest.
"""Initial acquisition commits through native cleanup, with no component fiction."""

import copy
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from harness_jobs import settled_bootstrap
from superplane_bootstrap.closed_cleanup_acquisition import validate_qualification
from superplane_bootstrap.closed_cleanup_boundary import cleanup_revalidator
from superplane_bootstrap.closed_cleanup_permit import digest, object_scope
from superplane_bootstrap.closed_cleanup_run import run_closed_cleanup
from superplane_bootstrap.errors import BootstrapRefused
from superplane_bootstrap.registry import SqlRegistrationStore

from .test_acquisition_recovery_postgres import acquisition  # noqa: F401
from .test_authority_journal_postgres import authority  # noqa: F401
from .test_closed_cleanup_access import Journal
from .test_closed_cleanup_postgres import native_store
from .test_registry_postgres import database, loop, schema_ddl, server  # noqa: F401


def closure_for(journal, row):
    """Valid retained native closure fixture; production validation is not mocked."""
    now = datetime.now(UTC).isoformat()
    scope = {k: row[k] for k in ("operation_id", "org_id", "workspace_id")}
    operation = {
        **scope,
        "job_id": "job",
        "attempt_id": "admission",
        "state": "unknown",
        "action": "provision",
        "cancel_requested_at": None,
        "cleanup_required": False,
        "updated_at": now,
    }
    lease = {
        **scope,
        **{
            k: None
            for k in (
                "holder",
                "attempt_id",
                "acquired_at",
                "expires_at",
                "runtime_deadline",
            )
        },
        "fence_token": 2,
        "closed_holder": "observer#1",
        "closed_attempt_id": "claim",
        "closed_at": now,
        "closed_reason": "recovery: unknown",
    }
    call = {
        **scope,
        "job_id": "job",
        "attempt_id": "source#1",
        "fence_token": 1,
        "target": "bootstrap-artifact",
        "stage": "unresolved",
        "outcome": "unknown",
        "provider_ref": None,
        "provider": "superplane-lifecycle",
        "operation_kind": "bootstrap-workspace",
    }
    accounting = {
        "action": "unknown",
        "budget": "retain",
        "release_permitted": False,
        "partial_lifecycle": {
            "phase": "bootstrap-workspace",
            "workflow_complete": False,
            "source_artifact_id": call["target"],
            "authority_generations": [
                {
                    "generation": journal.generation,
                    "claim": journal.claim,
                    "plan_sha256": settled_bootstrap.digest(row["plan_json"]),
                }
            ],
        },
    }
    value = {
        "kind": settled_bootstrap.KIND,
        "operation": operation,
        "lease": lease,
        "call": call,
        "settlement_audit": {
            **scope,
            "event": "recovery.settled",
            "allowed": True,
            "detail": "unknown",
            "actor": "observer#1",
            "attempt_id": "claim",
            "fence_token": 2,
            "recorded_at": now,
        },
        "source_audit": {
            **scope,
            "event": "lease.acquire",
            "allowed": True,
            "attempt_id": "source#1",
            "fence_token": 1,
        },
        "claims": [
            {**scope, "fence_token": 2, "holder": "observer#1", "attempt_id": "claim"}
        ],
        "settlement": {
            **{k: operation[k] for k in (*scope, "job_id", "attempt_id")},
            "claim_holder": "observer#1",
            "claim_attempt_id": "claim",
            "claim_fence_token": 2,
            "delivered_at": now,
            "accounting": accounting,
        },
    }
    settled_bootstrap.validate(value)
    settled_bootstrap.journal_bound(value, row)
    return value


@pytest.fixture
def closed_acquisition(acquisition):
    journal, registry, backend, resources, evidence, row = acquisition
    # Settlement hashes the stored JSON bytes, not a reconstructed document.
    row = dict(
        journal.store.execute(
            "SELECT * FROM workspace_bootstrap_authority WHERE workspace_id=:workspace_id AND generation=:generation",
            journal.key,
        )[0]
    )
    plan, progress = journal.read()
    qualified = {
        **evidence,
        "retained_plan": plan,
        "retained_progress": progress,
        "settled_bootstrap": closure_for(journal, row),
    }
    descriptor = {
        "operation_id": journal.binding.operation_id,
        "source_key": "source",
        "source_fence": 1,
        "source_principal": "source#1",
        "settled_bootstrap": qualified["settled_bootstrap"],
    }
    expiry = {
        **descriptor,
        "original_authority_expired": True,
        "issued_sessions_expired": True,
        "earliest_owner_evidence_at": (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat(),
    }

    def snapshot():
        return {
            "journals": [
                dict(
                    journal.store.execute(
                        "SELECT * FROM workspace_bootstrap_authority WHERE workspace_id=:workspace_id AND generation=:generation",
                        journal.key,
                    )[0]
                )
            ]
        }

    return (
        journal,
        registry,
        backend,
        resources,
        qualified,
        descriptor,
        expiry,
        snapshot,
    )


@pytest.mark.parametrize(
    "acquisition", [(24, "revoke_intent"), (25, "revoke_intent")], indirect=True
)
@pytest.mark.parametrize("lost_receipt", [False, True])
@pytest.mark.parametrize("batched", [False, True])
def test_closed_initial_prefix_commits_before_receipt_and_never_repeats_deletes(
    closed_acquisition, database, loop, lost_receipt, batched
):
    original, _, backend, resources, qualified, descriptor, expiry, snapshot = (
        closed_acquisition
    )
    store = native_store(original.store._connection, loop._loop)
    journal = replace(original, store=store)
    independent = database()
    history = Journal()
    batches = []
    if batched:

        @contextmanager
        def read_batch(bodies):
            expected = [
                spec["body"]
                for spec in qualified["acquisition_prefix"]
                if spec["kind"] == "kubernetes" and spec["lifetime"] != "resource"
            ]
            assert bodies == expected
            batches.append(copy.deepcopy(bodies))
            yield

        backend.read_batch = read_batch
    revalidate = cleanup_revalidator(
        qualified,
        descriptor,
        read_snapshot=snapshot,
        read_expiry=lambda: copy.deepcopy(expiry),
    )

    class Access:
        permit = {"permit_id": "protected-acquisition"}

        def __init__(self):
            self.journal, self.lost = history, lost_receipt

        def acquire(self):
            if history.read()["phase"] == "new":
                history.append(history.read(), phase="observer-ready")

        def record_verified(self, result):
            row = independent.execute(
                "SELECT * FROM workspace_bootstrap_authority WHERE generation=:generation",
                journal.key,
            )[0]
            assert row["revoked"] and json.loads(row["progress_json"])["complete"]
            assert not independent.execute(
                "SELECT * FROM workspace_bootstrap_reservations WHERE workspace_id=:workspace_id",
                journal.key,
            )
            if self.lost:
                self.lost = False
                raise TimeoutError("Native cleanup committed; reply lost")
            history.append(
                history.read(), phase="original-cleanup-verified", result=result
            )

        def teardown(self, **kwargs):
            return history.append(history.read(), phase="complete")

    access = Access()
    namespace = copy.deepcopy(resources["workspace-namespace"])
    reads, deletes = object_scope({"qualification": qualified})
    assert (
        reads
        and deletes
        and len(deletes)
        == len(
            [
                s
                for s in qualified["acquisition_prefix"]
                if s["kind"] == "kubernetes" and s["lifetime"] != "resource"
            ]
        )
    )

    def run():
        return run_closed_cleanup(
            journal,
            SqlRegistrationStore(store),
            backend,
            backend,
            access,
            revalidate=revalidate,
            verify_absence=lambda plan: set(resources) == {"workspace-namespace"},
            read_component=lambda body: pytest.fail(
                "Initial acquisition has no components"
            ),
        )

    if lost_receipt:
        with pytest.raises(TimeoutError):
            run()
        deleted = backend.deleted[:]
        result = run()
        assert backend.deleted == deleted
    else:
        result = run()
    assert result["evidence_kind"] == "bootstrap-acquisition-revoked-v1"
    assert result["claim_released"] and result["verifier_access_removed"]
    assert "components_retained" not in result
    assert resources == {"workspace-namespace": namespace}
    progress = json.loads(snapshot()["journals"][0]["progress_json"])
    assert set(progress) == set(qualified["retained_progress"]) | {"complete"}
    assert "components" not in progress
    assert len(batches) == (2 if batched else 0)
    backend.observe = lambda spec: pytest.fail(
        "Do not recreate removed verifier access"
    )
    run()


@pytest.mark.parametrize("acquisition", [(24, "revoke_intent")], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        "component-marker",
        "unknown-identity",
        "changed-claim",
        "changed-plan",
        "live-session",
        "changed-namespace",
        "late-progress",
    ],
)
def test_acquisition_revalidator_refuses_unproven_or_changed_boundary(
    closed_acquisition, fault
):
    journal, _, _, _, qualified, descriptor, expiry, snapshot = closed_acquisition
    if fault == "component-marker":
        qualified["retained_progress"]["components"] = {}
    elif fault == "unknown-identity":
        qualified["retained_progress"][qualified["acquisition_prefix"][-1]["key"]] = {
            "phase": "grant_intent"
        }
    elif fault == "live-session":
        expiry["issued_sessions_expired"] = False
    else:
        original = snapshot()
        changed = copy.deepcopy(original)
        row = changed["journals"][0]
        if fault == "changed-claim":
            row["claim"] = "a" * 64
        elif fault == "changed-plan":
            row["plan_json"] += " "
        else:
            progress = json.loads(row["progress_json"])
            if fault == "changed-namespace":
                progress["workspace-namespace"]["identity"]["uid"] = "foreign"
            else:
                progress[qualified["retained_plan"]["grants"][-1]["key"]] = {
                    "phase": "grant_intent"
                }
            row["progress_json"] = json.dumps(progress)

        def snapshot():
            return changed

    if fault in {"component-marker", "unknown-identity"}:
        qualified["acquiring_progress_sha256"] = digest(qualified["retained_progress"])
    with pytest.raises((BootstrapRefused, ValueError, PermissionError)):
        cleanup_revalidator(
            qualified,
            descriptor,
            read_snapshot=snapshot,
            read_expiry=lambda: copy.deepcopy(expiry),
        )


@pytest.mark.parametrize("acquisition", [(24, "grant_intent")], indirect=True)
def test_missing_original_create_identity_requires_native_reconciliation(
    closed_acquisition,
):
    with pytest.raises(BootstrapRefused):
        validate_qualification(closed_acquisition[4])


@pytest.mark.parametrize("acquisition", [(24, "revoke_intent")], indirect=True)
@pytest.mark.parametrize(
    "fault",
    [
        "unattempted-object",
        "changed-uid",
        "residual",
        "batch-authority",
        "late-namespace",
    ],
)
def test_initial_cleanup_never_releases_claim_with_unproven_objects(
    closed_acquisition, fault
):
    journal, registry, backend, resources, qualified, descriptor, expiry, snapshot = (
        closed_acquisition
    )
    if fault == "unattempted-object":
        resources[qualified["retained_plan"]["grants"][-1]["key"]] = {
            "uid": "foreign-object"
        }
    elif fault == "changed-uid":
        resources[qualified["acquisition_prefix"][-1]["key"]]["uid"] = "replacement"
    elif fault == "residual":
        backend.residual = True
    elif fault == "late-namespace":
        original_delete = backend.delete

        def delete(spec, identity):
            original_delete(spec, identity)
            resources["workspace-namespace"]["uid"] = "changed-after-cleanup-start"

        backend.delete = delete
    else:

        @contextmanager
        def read_batch(bodies):
            yield
            raise BootstrapRefused("Authority changed after verification reads")

        backend.read_batch = read_batch
    access = SimpleNamespace(
        journal=Journal(),
        acquire=lambda: None,
        record_verified=lambda result: pytest.fail("Unproven cleanup"),
        teardown=lambda **kw: pytest.fail("No completion receipt"),
    )
    revalidate = cleanup_revalidator(
        qualified,
        descriptor,
        read_snapshot=snapshot,
        read_expiry=lambda: copy.deepcopy(expiry),
    )
    with pytest.raises(BootstrapRefused):
        run_closed_cleanup(
            journal,
            registry,
            backend,
            backend,
            access,
            revalidate=revalidate,
            verify_absence=lambda plan: set(resources) == {"workspace-namespace"},
            read_component=lambda body: pytest.fail("No components"),
        )
    assert journal.store.execute(
        "SELECT * FROM workspace_bootstrap_reservations WHERE workspace_id=:workspace_id",
        journal.key,
    )
    if fault in {"unattempted-object", "changed-uid"}:
        assert not backend.deleted


@pytest.mark.parametrize("acquisition", [(24, "revoke_intent")], indirect=True)
def test_owner_prepares_initial_permit_with_native_qualification(
    closed_acquisition, monkeypatch
):
    from installation import bootstrap_revoked, closed_cleanup
    from superplane_bootstrap.closed_cleanup_permit import validate

    from .test_closed_cleanup_access import permit

    _, _, _, _, qualified, descriptor, _, snapshot = closed_acquisition
    p = permit()
    p["authority"].update({k: qualified[k] for k in ("org_id", "workspace_id")})
    p["operation"].update(
        {k: qualified[k] for k in ("operation_id", "org_id", "workspace_id")}
    )
    p["registrar"]["role_arn"] = qualified["retained_plan"]["grants"][0][
        "principal_arn"
    ]
    observed = {"journal": snapshot()["journals"][0]}

    def qualify(*args, **kwargs):
        assert kwargs["acquisition"] is True
        assert kwargs["read_snapshot"]() == observed
        return copy.deepcopy(qualified)

    monkeypatch.setattr(bootstrap_revoked, "qualify_cleanup", qualify)
    monkeypatch.setattr(closed_cleanup, "owner", lambda *args: p["authority"])
    session = SimpleNamespace(
        client=lambda service: SimpleNamespace(
            get_role=lambda **kwargs: {
                "Role": {
                    "Arn": p["registrar"]["role_arn"],
                    "RoleId": p["registrar"]["role_id"],
                }
            }
        )
    )
    result = closed_cleanup.prepare(
        {
            k.replace("owner_", "operator_"): p[k]
            for k in ("owner_role_arn", "owner_role_id")
        },
        {},
        descriptor,
        session,
        protected=p,
        expires_at=p["expires_at"],
        service_source_sha256=p["service_source_sha256"],
        read_snapshot=lambda: copy.deepcopy(observed),
        read_expiry=lambda: {},
        acquisition=True,
    )
    assert validate(result)["qualification"] == qualified
    assert result["authority"] == p["authority"]
    assert "components" not in result["qualification"]["retained_progress"]
