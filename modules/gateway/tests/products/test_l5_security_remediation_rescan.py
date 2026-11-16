"""Rescan recovery must never expand scope, overwrite edits or duplicate a scan."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.base import Base
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_remediation_rescan as flow


@pytest.fixture
def selection():
    original = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id="github-connection",
        record_type="repository_commit",
        record_id="12345",
        record_revision="a" * 40,
    )
    candidate = {**original, "record_revision": "b" * 40}
    document = {**original, "record_type": "document", "record_id": "design", "record_revision": "c" * 40}
    settings = {
        "enabled": True,
        "capabilities": ["vulnerability_remediation", "threat_model"],
        "source_refs": [original, document],
        "purpose": "Preserve this purpose",
        "classification": "confidential",
        "visibility": "product_team",
        "connection_ref": {"record_id": "selected-aws"},
        "continuum": {"integration_ref": {"record_id": "selected-native"}},
        "limits": {"max_cost": "25", "deadline_seconds": 3600},
        "exclusions": ["docs", "another-library"],
        "profile_ref": {"record_revision": "10"},
        "triggers": [
            {
                "trigger_id": "scan",
                "kind": "manual",
                "enabled": True,
                "capability": "vulnerability_remediation",
                "binding_id": "native-binding",
                "source_refs": [original],
            },
            {
                "trigger_id": "architecture",
                "kind": "manual",
                "enabled": True,
                "capability": "threat_model",
                "binding_id": "native-binding",
                "source_refs": [document],
            },
        ],
    }
    project = {
        "basic": {"repositories": [{**original, "record_type": "repository"}], "documents": [document]},
        "advanced": {"runbooks": [document]},
        "governance": {"cost_center": "Unrelated confidential configuration"},
    }
    return original, candidate, settings, project


def test_only_selected_revision_changes_in_complete_configuration(selection):
    original, candidate, settings, project = selection
    before_settings, before_project = deepcopy(settings), deepcopy(project)
    choices, changed = flow.transition(settings, project, original, candidate, "native-binding")
    assert settings == before_settings and project == before_project
    assert choices["source_refs"] == [candidate, settings["source_refs"][1]]
    assert choices["triggers"][0] == {**settings["triggers"][0], "source_refs": [candidate]}
    assert choices["triggers"][1] == settings["triggers"][1]
    assert changed["basic"]["repositories"] == [{**candidate, "record_type": "repository"}]
    assert {k: v for k, v in changed.items() if k != "basic"} == {k: v for k, v in project.items() if k != "basic"}
    for field in ("limits", "exclusions", "continuum", "connection_ref", "classification", "visibility"):
        assert choices[field] == settings[field]
    assert choices["overrides"][0]["value"] == choices["source_refs"]


def test_existing_reasoned_source_override_follows_exact_new_source(selection):
    original, candidate, settings, project = selection
    settings["overrides"] = [{"field": "source_refs", "value": deepcopy(settings["source_refs"]), "reason": "Original owner rationale"}]
    choices, _ = flow.transition(settings, project, original, candidate, "native-binding")
    assert choices["overrides"] == [{"field": "source_refs", "value": choices["source_refs"], "reason": "Original owner rationale"}]


@pytest.mark.parametrize(
    "tamper", ["unchanged", "repository", "connection", "project", "source_drift", "profile_drift", "disabled", "trigger", "duplicate"]
)
def test_changed_identity_selection_or_trigger_is_rejected(selection, tamper):
    original, candidate, settings, project = selection
    if tamper == "unchanged":
        candidate = original
    elif tamper in {"repository", "connection", "project"}:
        candidate[{"repository": "record_id", "connection": "source_connection_id", "project": "project_id"}[tamper]] = "other"
    elif tamper == "source_drift":
        settings["source_refs"] = [candidate]
    elif tamper == "profile_drift":
        project["basic"]["repositories"] = [candidate]
    elif tamper == "disabled":
        settings["enabled"] = False
    elif tamper == "trigger":
        settings["triggers"][0]["binding_id"] = "another-binding"
    else:
        settings["triggers"].append(deepcopy(settings["triggers"][0]))
    with pytest.raises(HTTPException) as failure:
        flow.transition(settings, project, original, candidate, "native-binding")
    assert failure.value.status_code == 409


@pytest.fixture
async def journal_backend():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        row = SecurityRemediation(
            tenant_id="tenant",
            result_id="result",
            artifact_id="patch",
            actor_id="owner",
            receipt={"auto_rescan": True, "task_id": "task", "fixed": False},
            updated_at=datetime.now(UTC),
        )
        db.add(row)
        await db.commit()
        yield SimpleNamespace(db=db, actor=SimpleNamespace(org_id="tenant", user_id="owner")), row
    await engine.dispose()


async def test_journal_retains_first_input_and_latest_task_receipt(journal_backend):
    backend, row = journal_backend
    journal = flow.Journal(backend, "result", "patch")
    first = {"expires_at": "original", "scope": "one"}
    await journal.once("grant_input", first)
    row.receipt = {**row.receipt, "candidate_run_id": "retained-run"}
    await backend.db.commit()
    assert await journal.once("grant_input", {"expires_at": "retry", "scope": "two"}) == first
    await journal.once("source", {"profile_revision": 11})
    assert row.receipt["candidate_run_id"] == "retained-run"
    assert row.receipt["rescan_workflow"]["grant_input"] == first
    assert row.receipt["rescan_workflow"]["source"] == {"profile_revision": 11}


async def test_journal_denies_another_owner(journal_backend):
    backend, _ = journal_backend
    backend.actor.user_id = "other"
    with pytest.raises(HTTPException) as failure:
        await flow.Journal(backend, "result", "patch").once("run", {"run_id": "forged"})
    assert failure.value.status_code == 404


@pytest.mark.parametrize("expanded", [False, True])
@pytest.mark.parametrize("changed_policy", [None, "limits", "exclusions", "continuum", "connection_ref", "classification", "deadline"])
async def test_initial_state_preserves_inheritance_and_rejects_changed_scan_policy(journal_backend, selection, monkeypatch, changed_policy, expanded):
    from src.auth import l5_owner_delegation
    from src.products import routes
    from src.products.models import ProductSourceBinding

    backend, _ = journal_backend
    original, candidate, settings, project = selection
    connection = await backend.db.connection()
    await connection.run_sync(lambda sync: ProductSourceBinding.__table__.create(sync, checkfirst=True))
    backend.db.add(
        ProductSourceBinding(
            tenant_id="tenant",
            id="source-binding",
            project_id="project",
            kind="repository",
            provider="github",
            installation_id=original["source_connection_id"],
            native_id=original["record_id"],
            namespace="123",
            status="healthy",
            desired={"source_revision": original["record_revision"]},
            observed={"source_revision": original["record_revision"]},
        )
    )
    await backend.db.commit()
    admission = {k: deepcopy(settings[k]) for k in ("limits", "exclusions", "continuum", "connection_ref", "classification", "visibility")}
    admission["scope"] = {"visibility": settings["visibility"]}
    run = SimpleNamespace(configuration_id="config", input={"sources": [original]}, admission=admission)
    if changed_policy == "deadline":
        settings["limits"]["deadline_seconds"] = admission["limits"]["deadline_seconds"] = 86400
    elif changed_policy:
        settings[changed_policy] = [] if changed_policy == "exclusions" else "changed"
    monkeypatch.setattr(
        l5_owner_delegation,
        "_owner",
        AsyncMock(
            return_value=(
                SimpleNamespace(configuration_id="config"),
                SimpleNamespace(settings=settings, hash="old", revision=7, inherited_fields=["purpose"]),
            )
        ),
    )
    monkeypatch.setattr(
        routes, "scoped_product", AsyncMock(return_value=(None, SimpleNamespace(revision=10), SimpleNamespace(configuration=project)))
    )
    plan = {"source_ref": candidate, "binding_id": "native-binding", "idempotency_key": "plan"}
    if expanded:
        plan.update(
            rescan_coverage={
                "source_ref": original,
                "original_exclusions": admission["exclusions"],
                "required_paths": ["libs/main.py", "modules/receiver.py"],
                "exclusions": ["docs"],
            },
            scope_amendment_sha256="a" * 64,
        )
    if changed_policy:
        with pytest.raises(HTTPException) as failure:
            await flow.initial_state(backend, "product", "project", run, plan)
        assert failure.value.detail["code"] == ("remediation_deadline_too_long" if changed_policy == "deadline" else "remediation_policy_changed")
        return
    saved = await flow.initial_state(backend, "product", "project", run, plan)
    if expanded:
        assert saved["choices"]["exclusions"] == ["docs"]
        assert saved["desired_settings"]["exclusions"] == ["docs"]
    assert saved["source_binding_id"] == "source-binding"
    assert saved["desired_settings"]["purpose"] == settings["purpose"]
    assert "purpose" not in saved["choices"]
    assert saved["choices"]["source_refs"][0] == candidate
    assert saved["project_configuration"]["governance"] == project["governance"]


@pytest.mark.parametrize("drift", [False, True])
async def test_refresh_recovers_lost_reply_but_never_overwrites_later_edit(journal_backend, selection, drift):
    backend, _ = journal_backend
    original, candidate, settings, project = selection
    choices, _ = flow.transition(settings, project, original, candidate, "native-binding")
    current = SimpleNamespace(revision=8 if not drift else 9, hash="current", settings={**choices, "profile_ref": {"record_revision": "12"}})
    backend.current = AsyncMock(return_value=(SimpleNamespace(handoff_state="linked"), current))
    backend.refresh = AsyncMock()
    backend.handoff = AsyncMock()
    journal = flow.Journal(backend, "result", "patch")
    initial = {"configuration_revision": 7, "configuration_hash": "old", "desired_settings": choices}
    if drift:
        with pytest.raises(HTTPException) as failure:
            await flow.refresh_configuration(backend, "product", "project", initial, {"idempotency_key": "plan"}, journal)
        assert failure.value.detail["code"] == "remediation_configuration_changed"
    else:
        assert await flow.refresh_configuration(backend, "product", "project", initial, {"idempotency_key": "plan"}, journal) == {
            "revision": 8,
            "hash": "current",
        }
    backend.refresh.assert_not_called()
    backend.handoff.assert_not_called()


@pytest.mark.parametrize("fail_after", [None, "source", "profile", "configuration", "delegation", "submit", "readiness", "handoff"])
async def test_interrupted_workflow_recovers_same_effects_and_one_scan(journal_backend, selection, monkeypatch, fail_after):
    from l5_services import security_remediation

    from src.auth import l5_owner_delegation
    from src.products import repository_pin, routes

    backend, row = journal_backend
    # Retained pre-detached workflows keep their original effect journal/mode.
    row.receipt = {**row.receipt, "rescan_workflow": {"schema_version": "1.0"}}
    await backend.db.commit()
    original, candidate, settings, project = selection
    choices, changed = flow.transition(settings, project, original, candidate, "native-binding")
    plan = {"idempotency_key": "one-paid-scan", "source_ref": candidate, "binding_id": "native-binding"}
    initial = {
        "plan_sha256": flow.digest(plan),
        "profile_revision": 10,
        "source_binding_id": "github-binding",
        "configuration_hash": "old",
        "configuration_revision": 7,
        "choices": choices,
        "desired_settings": choices,
        "project_configuration": changed,
    }
    native = SimpleNamespace(run_id="native-scan", input=None)
    original_run = SimpleNamespace(input={"sources": [original]}, configuration_id="configuration")
    current = SimpleNamespace(revision=7, hash="old", settings=settings)
    configuration = SimpleNamespace(handoff_state="linked")
    receipts, effects, keys, failures = {}, {}, {}, set()

    def effect(name, key, output):
        if name not in receipts:
            keys[name] = key
            receipts[name] = deepcopy(output)
            effects[name] = effects.get(name, 0) + 1
        assert key == keys[name]
        if name == fail_after and name not in failures:
            failures.add(name)
            raise TimeoutError("Provider committed; response was lost")
        return deepcopy(receipts[name])

    async def repin(*args, **kwargs):
        assert kwargs["source_revision"] == candidate["record_revision"] and kwargs["expected_revision"] == 10
        return effect("source", kwargs["idempotency_key"], {"binding": {"id": "github-binding"}, "profile_revision": 11, "operation_id": "pin"})

    async def update(*args, **kwargs):
        assert args[2].configuration.model_dump(exclude_unset=True) == changed
        assert kwargs["expected_revision"] == 11
        return effect("profile", kwargs["idempotency_key"], {"revision": 12})

    async def refresh(*args, **kwargs):
        assert args[5] == '"old"' and kwargs["choices"] == choices
        current.revision, current.hash, current.settings = 8, "new", {**choices, "profile_ref": {"record_revision": "12"}}
        if fail_after == "handoff":
            configuration.handoff_state = "pending"
        return effect("configuration", args[4], {"revision": 8, "hash": "new"})

    async def handoff(*args):
        assert current.revision == 8
        if "handoff" not in failures:
            failures.add("handoff")
            return {"handoff_state": "pending"}
        configuration.handoff_state = "linked"
        return {"handoff_state": "linked"}

    async def authorize(*args):
        assert args[4].binding_id == "native-binding"
        return effect("delegation", args[5], {"delegation_id": "new-consent", "expires_at": args[4].expires_at.isoformat()})

    async def retained(*args):
        if "submit" in receipts:
            assert native.input == args[4]
            return native
        return None

    async def submit(*args):
        assert args[3]["sources"] == [candidate] and args[3]["configuration_revision"] == 8
        native.input = deepcopy(args[3])
        effect("submit", args[4], {"run_id": native.run_id})
        return native

    async def inspect(*args, **kwargs):
        assert kwargs == {"candidate_run_id": native.run_id}
        return {"state": "rescan_pending", "candidate_run_id": native.run_id, "fixed": False}

    async def ready(*args):
        assert current.revision == 8 and current.hash == "new"
        if fail_after != "readiness":
            return True
        await args[4].once(
            "readiness_delegation",
            {
                "delegation_id": "check-consent",
                "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            },
        )
        if "readiness" not in failures:
            failures.add("readiness")
            return {
                "state": "rescan_preparing",
                "rescan_readiness": {
                    "operation_id": "check",
                    "state": "running",
                    "binding_id": "native-binding",
                    "binding_generation": 2,
                },
            }
        return True

    backend.result_store = AsyncMock(return_value=SimpleNamespace())
    backend.current = AsyncMock(side_effect=lambda *_: (configuration, current))
    backend.profile = AsyncMock(return_value={"revision": 12})
    backend.profile_inputs = AsyncMock(return_value=(None, {"record_revision": "12"}, None))
    backend.refresh, backend.submit, backend.handoff = refresh, submit, handoff
    monkeypatch.setattr(flow, "initial_state", AsyncMock(return_value=initial))
    monkeypatch.setattr(flow, "retire_original_consent", AsyncMock())
    monkeypatch.setattr(flow, "check_idle", AsyncMock())
    monkeypatch.setattr(flow, "retained_run", retained)
    monkeypatch.setattr(flow, "ensure_ready", ready)
    monkeypatch.setattr(repository_pin, "repin", repin)
    monkeypatch.setattr(routes, "update_project", update)
    monkeypatch.setattr(security_remediation, "rescan_plan", AsyncMock(return_value={"auto_rescan": True, "rescan_plan": plan}))
    monkeypatch.setattr(security_remediation, "selection", AsyncMock(return_value=({}, original_run, {})))
    monkeypatch.setattr(security_remediation, "inspect", inspect)
    monkeypatch.setattr(
        l5_owner_delegation, "delegation_scope", AsyncMock(return_value={"scope_digest": "d" * 64, "scope": {"configuration_hash": "new"}})
    )
    monkeypatch.setattr(l5_owner_delegation, "authorize", authorize)
    if fail_after == "readiness":
        pending = await flow.start(backend, "product", "project", "result", "patch")
        assert pending["state"] == "rescan_preparing" and pending["rescan_readiness"]["operation_id"] == "check"
        assert pending["rescan_plan"] == plan and pending["auto_rescan"] is True
        assert "candidate_run_id" not in pending
        assert "delegation" not in effects and "submit" not in effects
    elif fail_after == "handoff":
        with pytest.raises(HTTPException) as failure:
            await flow.start(backend, "product", "project", "result", "patch")
        assert failure.value.detail["code"] == "remediation_configuration_handoff_pending"
        assert "configuration" not in row.receipt["rescan_workflow"]
        assert "delegation" not in effects and "submit" not in effects
    elif fail_after is not None:
        with pytest.raises(TimeoutError):
            await flow.start(backend, "product", "project", "result", "patch")
    result = await flow.start(backend, "product", "project", "result", "patch")
    assert result == {"state": "rescan_pending", "candidate_run_id": native.run_id, "fixed": False}
    assert await flow.start(backend, "product", "project", "result", "patch") == result
    expected = {"source": 1, "profile": 1, "configuration": 1, "submit": 1}
    if fail_after == "readiness":
        assert row.receipt["rescan_workflow"]["delegation"]["delegation_id"] == "check-consent"
    else:
        expected["delegation"] = 1
    assert effects == expected
    assert keys["submit"] == plan["idempotency_key"]
    assert row.receipt["fixed"] is False


@pytest.mark.parametrize("saved_key", ["delegation", "readiness_delegation", "delegation_input"])
async def test_saved_consent_without_full_scan_window_is_not_renewed(journal_backend, monkeypatch, saved_key):
    from src.auth import l5_owner_delegation

    backend, row = journal_backend
    backend.current = AsyncMock(return_value=(None, SimpleNamespace(settings={"limits": {"deadline_seconds": 3600}})))
    journal = flow.Journal(backend, "result", "patch")
    saved = {"expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(), "delegation_id": "original"}
    await journal.once(saved_key, saved)
    authorize = AsyncMock()
    monkeypatch.setattr(l5_owner_delegation, "authorize", authorize)
    with pytest.raises(HTTPException) as failure:
        await flow.new_consent(backend, "product", "project", {"idempotency_key": "scan"}, journal)
    assert failure.value.status_code == 409
    assert failure.value.detail["code"] == "remediation_consent_expired"
    authorize.assert_not_called()
    assert row.receipt["rescan_workflow"][saved_key] == saved
