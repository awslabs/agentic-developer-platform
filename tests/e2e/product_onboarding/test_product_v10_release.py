"""Offline lifecycle checks; real API regression contracts run in gateway tests."""

import hashlib
import json
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding import (
    product_v10_live,
    product_v10_peer,
    product_v10_release as live,
)
from tests.e2e.product_onboarding.product_v10_attempts import RELEASE_SELECTOR, suite_id


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "pass-1"
    directory = (
        root
        / "issue-8267-ac-03"
        / ("selected-" + hashlib.sha256(RELEASE_SELECTOR.encode()).hexdigest()[:8])
        / "test-results/screenshots"
    )
    directory.mkdir(parents=True, mode=0o700)
    env = {
        "E2E_SCREENSHOT_DIR": str(directory),
        "PRODUCT_V10_PRIOR_ATTEMPTS": str(root / "v10-prior-attempts.json"),
        "PRODUCT_SUITE_ID": suite_id(root.name, "AC-03", RELEASE_SELECTOR),
    }
    fixture = {
        "run_id": "product-42-1",
        "source_revision": "a" * 40,
        "tenant_id": "tenant",
        "product_id": "owned-product",
        "project_id": "owned-project",
        "owner": {"access_token": "private-offline-owner"},
        "nonmember": {"access_token": "private-offline-nonmember"},
        "evidence_context": {"identities": {"cli_checksum": "c" * 64}},
        "frontend_release": {"digest": "d" * 64},
        "intent_key": "original-create-key",
    }
    manifest = {
        key: fixture[key]
        for key in (
            "run_id",
            "source_revision",
            "tenant_id",
            "product_id",
            "project_id",
        )
    }
    fixture["state_store"] = SimpleNamespace(load=lambda _: ({}, deepcopy(manifest)))
    saved = {
        "profile": {"revision": 1},
        "session": {"id": "stored-session"},
        "history": [1],
        "operations": [{"receipt": "stored"}],
    }
    candidate = {
        "workflow_revision": "e" * 40,
        "migration_head": "actual-head",
        "image_digest": "sha256:" + "f" * 64,
        "cli_manifest_sha256": "c" * 64,
    }
    calls, faults = [], {}

    class Rollback:
        def __init__(self, provider, environment, directory, *, read_saved):
            self.read_saved, self.record, self.session = read_saved, None, object()

        def prepare(self, fixture):
            calls.append("qualify")
            assert fixture["session_id"] == "stored-session"
            if faults.get("prepare"):
                raise RuntimeError("qualification failed")
            self.record = {
                "candidate": deepcopy(candidate),
                "baseline": deepcopy(candidate),
                "candidate_ref": "private-candidate",
                "baseline_ref": "private-baseline",
                "restore_required": False,
                "saved_before": self.read_saved(),
                "observations": [],
            }
            return deepcopy(self.record)

        def restore(self):
            calls.append("restore")
            if faults.get("restore"):
                raise RuntimeError("restoration failed")

        def rollback(self, disabled):
            assert disabled["status"] == "disabled"
            calls.append("rollback")
            self.record["observations"] = [
                {"phase": phase, "saved": deepcopy(saved)}
                for phase in ("quiesced", "baseline", "restored")
            ]
            if faults.get("history"):
                self.record["observations"][1]["saved"]["history"] = []
            return deepcopy(self.record)

        def observe(self, *_args):
            return {
                key: candidate[key]
                for key in ("workflow_revision", "migration_head", "image_digest")
            }

    def cleanup():
        calls.append("cleanup")
        if faults.get("cleanup"):
            raise RuntimeError("cleanup failed")
        return {
            **manifest,
            "status": "verified",
            "fixture_removed": True,
            "owned_absent": True,
            "shared_unchanged": True,
            "receipt_ref": str(directory / "original-cleanup.json"),
        }

    def create_session():
        calls.append("ui_session")
        return {"id": "stored-session"}, "Observed guidance"

    provider = SimpleNamespace(
        base_url="https://example.test",
        request=object(),
        binding={"internal_invoke_url": "https://example.test/proof"},
    )
    run = {
        "fixture": fixture,
        "provider": provider,
        "record": SimpleNamespace(cli_events=[]),
        "requirements_revision": "b" * 40,
        "checksums": {
            name: "a" * 64 for name in (*live.CLI_FILES, "another-helper.py")
        },
        "create_ui_session": create_session,
        "cleanup": cleanup,
        "page": SimpleNamespace(
            screenshot=lambda *, path: Path(path).write_bytes(
                b"offline screenshot stand-in"
            )
        ),
    }
    monkeypatch.setattr(live, "ReleaseRollback", Rollback)
    monkeypatch.setattr(live, "saved_product", lambda *_: deepcopy(saved))
    monkeypatch.setattr(
        live,
        "check_served_assets",
        lambda *_: calls.append("served_assets") or {"status": "matched"},
    )
    monkeypatch.setattr(
        live, "assert_deferred_profile", lambda *_: calls.append("peer_states")
    )
    monkeypatch.setattr(
        product_v10_peer,
        "resume_peer_session",
        lambda *_: calls.append("ui_resume") or deepcopy(saved["session"]),
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return SimpleNamespace(
        run=run,
        env=env,
        calls=calls,
        faults=faults,
        directory=directory,
        root=root,
        saved=saved,
        candidate=candidate,
    )


def test_prepare_uses_ui_session_and_qualified_artifact_workflow_with_required_cli_files(
    setup,
):
    case = live.ReleaseCase(setup.run, setup.env)
    case.prepare()
    assert setup.calls == ["ui_session", "qualify"]
    assert setup.run["fixture"]["session_id"] == "stored-session"
    assert case.artifacts["workflow_revision"] == setup.candidate["workflow_revision"]
    assert set(case.artifacts["cli_hashes"]) == set(live.CLI_FILES)
    assert case.selector()["expected_cli_hashes"] == case.artifacts["cli_hashes"]
    artifact = next(setup.directory.glob("v10-artifacts-*.json"))
    document = json.loads(artifact.read_text())
    assert (
        document["source_revision"] == "a" * 40
        and document["requirements_revision"] == "b" * 40
    )
    assert "private-offline-owner" not in artifact.read_text()
    assert artifact.stat().st_mode & 0o777 == 0o600


def test_cli_manifest_mismatch_cannot_finish_preparation(setup):
    case = live.ReleaseCase(setup.run, setup.env)
    setup.run["fixture"]["evidence_context"]["identities"]["cli_checksum"] = "9" * 64
    with pytest.raises(AssertionError):
        case.prepare()


@pytest.mark.parametrize("failed", [False, True])
def test_revocation_restores_original_membership_even_when_denial_request_fails(
    setup, failed
):
    case = live.ReleaseCase(setup.run, setup.env)
    membership = {
        "resource": {
            "membership_status": "active",
            "role": "member",
            "team": "owned-team",
        }
    }
    provider = setup.run["provider"]
    provider.state = object()
    provider.membership = SimpleNamespace(
        baseline=lambda: deepcopy(membership),
        read=lambda: deepcopy(membership),
        revoke=lambda _: membership["resource"].update(membership_status="revoked"),
        restore=lambda _: membership["resource"].update(membership_status="active"),
        shape=lambda value: {
            key: item
            for key, item in value["resource"].items()
            if key != "membership_status"
        },
    )
    if failed:
        with pytest.raises(RuntimeError, match="request failed"), case.revoke():
            assert membership["resource"]["membership_status"] == "revoked"
            raise RuntimeError("request failed")
    else:
        with case.revoke():
            assert membership["resource"]["membership_status"] == "revoked"
    assert membership["resource"]["membership_status"] == "active"
    assert [entry["phase"] for entry in case.membership] == [
        "before",
        "revoked",
        "restored",
    ]


def test_release_observation_retains_runtime_and_client_evidence(setup, monkeypatch):
    case = live.ReleaseCase(setup.run, setup.env)
    case.prepare()
    monkeypatch.setattr(
        case,
        "cli_show",
        lambda: setup.calls.append("cli_show") or {"observed": "profile"},
    )
    observed = case.observe_release()
    assert observed["api_image_digest"] == setup.candidate["image_digest"]
    assert observed["schema_head"] == setup.candidate["migration_head"]
    assert observed["artifact_ref"] != observed["readback_ref"]
    assert setup.calls[-3:] == ["served_assets", "cli_show", "peer_states"]


@pytest.mark.parametrize("fault", [None, "restore", "cleanup"])
def test_cleanup_restores_candidate_before_retirement_and_never_reports_failed_cleanup(
    setup, fault
):
    case = live.ReleaseCase(setup.run, setup.env)
    case.prepare()
    if fault:
        setup.faults[fault] = True
        with pytest.raises(RuntimeError):
            case.cleanup()
        assert case.cleanup_result is None
        assert setup.calls[-1] == fault
    else:
        result = case.cleanup()
        assert result["result"] == "pass" and result["owned_absent"] is True
        assert result["artifact_ref"] != result["readback_ref"] == result["receipt_ref"]
        assert case.cleanup() == result
        assert (
            setup.calls[-2:] == ["restore", "cleanup"]
            and setup.calls.count("cleanup") == 1
        )


@pytest.mark.parametrize("fault", [None, "history", "ui_session"])
def test_rollback_requires_retained_history_cli_and_actual_saved_ui_session(
    setup, monkeypatch, fault
):
    case = live.ReleaseCase(setup.run, setup.env)
    case.prepare()
    monkeypatch.setattr(case, "cli_show", lambda: setup.calls.append("cli_show"))
    if fault == "ui_session":
        monkeypatch.setattr(
            product_v10_peer,
            "resume_peer_session",
            lambda *_: {"id": "another-session"},
        )
    elif fault:
        setup.faults[fault] = True
    if fault:
        with pytest.raises(AssertionError):
            case.rollback_smoke({"status": "disabled"})
        assert not list(setup.directory.glob("v10-rollback-*.json"))
    else:
        result = case.rollback_smoke({"status": "disabled"})
        assert result["result"] == "pass" and result["receipts_retained"] is True
        assert setup.calls[-4:] == [
            "rollback",
            "cli_show",
            "ui_resume",
            "served_assets",
        ]
        assert len(list(setup.directory.glob("v10-restored-*.png"))) == 1


def test_snapshots_are_retained_once_and_indexes_do_not_duplicate_full_history(setup):
    case = live.ReleaseCase(setup.run, setup.env)
    for _ in range(3):
        assert case.saved() == setup.saved
    assert len(case.snapshots) == 3 and all(
        set(item) == {"reference", "revision"} for item in case.snapshots
    )
    assert len(list(setup.directory.glob("v10-saved-*.json"))) == 3


def test_generated_release_attempt_links_are_accepted_by_existing_evidence_contract(
    setup, monkeypatch
):
    from tests.e2e.cli_uplift.product_onboarding_full import verify_release_evidence
    from tests.e2e.cli_uplift.test_product_onboarding_full import release_record

    case = live.ReleaseCase(setup.run, setup.env)
    case.prepare()
    monkeypatch.setattr(case, "cli_show", lambda: {"observed": "profile"})
    observed = case.observe_release()
    synthetic = release_record()
    priors = {key: synthetic["attempts"][key] for key in ("AC-01", "AC-02")}
    for entry in priors.values():
        entry["run_id"] = case.identity["run_id"]
        entry["attempt_history"][0]["run_id"] = case.identity["run_id"]
    regressions = synthetic["regressions"]
    for entry in regressions.values():
        entry["run_id"] = case.identity["run_id"]
    case.results = deepcopy(regressions)
    rollback = case.rollback_smoke({"status": "disabled"})
    cleanup = case.cleanup()
    attempt = case.capture_ac03_attempt(regressions, rollback, cleanup)
    result = verify_release_evidence(
        {
            **case.identity,
            "artifacts": case.artifacts,
            "observed_release": observed,
            "attempts": {**priors, "AC-03": attempt},
            "regressions": regressions,
            "rollback": rollback,
            "cleanup": cleanup,
        }
    )
    assert result["status"] == "passed" and result["run_id"] == case.identity["run_id"]
    assert "pass-1-v10-ac-03" in result["attempt_ids"]


def test_missing_prior_attempts_prevents_any_fixture_creation(monkeypatch):
    monkeypatch.setenv("PRODUCT_V10_PRIOR_ATTEMPTS", "/missing/v10-prior-attempts.json")
    monkeypatch.setattr(
        product_v10_live,
        "journeys_fixture",
        lambda *_args, **_kwargs: pytest.fail("must not allocate a Product"),
    )
    owner = live.release_fixture(object())
    with pytest.raises(ValueError):
        next(owner)


@pytest.mark.parametrize("failed", [False, True])
def test_release_fixture_reuses_owned_release_lifecycle_and_always_recovers(
    setup, monkeypatch, failed
):
    monkeypatch.setattr(
        live,
        "load_prior_attempts",
        lambda *_: setup.calls.append("prior_attempts") or {},
    )

    @contextmanager
    def owned():
        setup.calls.append("owned_product")
        yield setup.run
        setup.calls.append("owned_context_closed")

    def factories(_request, *, release):
        assert release is True
        return {"journeys": {"idea": owned}}

    monkeypatch.setattr(product_v10_live, "journeys_fixture", factories)
    owner = live.release_fixture(object())
    selected = next(owner)
    assert setup.calls[:4] == [
        "prior_attempts",
        "owned_product",
        "ui_session",
        "qualify",
    ]
    assert selected["fixture"]["revoked"] is selected["fixture"]["owner"]
    if failed:
        with pytest.raises(RuntimeError, match="selected test failed"):
            owner.throw(RuntimeError("selected test failed"))
        assert len(list(setup.directory.glob("v10-failure-*.json"))) == 1
    else:
        owner.close()
    assert setup.calls.count("restore") == setup.calls.count("cleanup") == 1
