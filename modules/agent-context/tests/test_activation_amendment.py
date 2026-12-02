"""Owner-approved extensions preserve history and remain scoped and bounded."""

import hashlib
import importlib.util
import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/product-context-release.py"
spec = importlib.util.spec_from_file_location("activation_release", SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
LEDGER = "s3://private-fixture.invalid/context/activations.json"
APPROVAL = "s3://private-fixture.invalid/context/approval.json"
RECEIPT = "s3://private-fixture.invalid/context/release.json"


@pytest.fixture
def store(monkeypatch):
    original = {
        "schema_version": 1,
        "baseline_revision": "a" * 40,
        "namespace": "agent-context",
        "activations": [
            {"run_id": f"{run}/1", "source_revision": "b" * 40, "receipt_sha256": "c" * 64}
            for run in (100, 101)
        ],
    }
    approval = {
        "schema_version": "product-context-activation-amendment/v1",
        "amendment_id": "owner-recovery-001",
        "ledger_uri": LEDGER,
        "baseline_revision": "a" * 40,
        "namespace": "agent-context",
        "original_ledger_sha256": release.document_digest(original),
        "activations_used": 2,
        "prior_limit": 2,
        "additional_attempts": 3,
        "owner_approval": {
            "actor": "fixture-owner",
            "reference": "private-owner-decision-001",
            "approved_at": "2026-01-01T00:00:00+00:00",
        },
    }
    state = {
        "ledger": deepcopy(original),
        "original": original,
        "approval": approval,
        "version": 1,
        "writes": [],
        "extra_approvals": {},
    }

    def read(bucket, key):
        assert bucket == "private-fixture.invalid"
        assert key in {"context/approval.json", "context/activations.json"} | set(state["extra_approvals"])
        if key in state["extra_approvals"]:
            return deepcopy(state["extra_approvals"][key]), etag()
        return deepcopy(state["approval" if key.endswith("approval.json") else "ledger"]), etag()

    def etag():
        return f'"{state["version"]:032x}"'

    def write(bucket, key, proposed, expected):
        assert (bucket, key) == ("private-fixture.invalid", "context/activations.json")
        assert expected == etag()
        state["writes"].append(deepcopy(proposed))
        state["ledger"] = deepcopy(proposed)
        state["version"] += 1

    monkeypatch.setattr(release, "read_ledger", read)
    monkeypatch.setattr(release, "write_ledger", write)
    return state


def amend(store, digest=None):
    return release.amend_activation_limit(
        LEDGER, APPROVAL, release.document_digest(store["approval"]), digest
    )


def reserve(run):
    raw = json.dumps({"baseline_revision": "a" * 40, "build_revision": "d" * 40}).encode()
    return release.reserve_activation(
        raw, hashlib.sha256(raw).hexdigest(), LEDGER, RECEIPT, "agent-context", f"{run}/1"
    )


def test_preview_accept_three_attempts_and_reject_sixth(store):
    with pytest.raises(ValueError, match="budget exhausted"):
        reserve(102)
    preview = amend(store)
    assert preview["preview"]["new_limit"] == 5
    assert store["writes"] == []
    receipt = amend(store, preview["preview_sha256"])
    assert receipt["status"] == "accepted"
    assert store["ledger"]["activations"] == store["original"]["activations"]
    for run, count in ((102, 3), (103, 4), (104, 5)):
        assert reserve(run) == count
    with pytest.raises(ValueError, match="budget exhausted"):
        reserve(105)
    assert len(store["writes"]) == 4  # One amendment, exactly three reservations.
    assert store["ledger"]["activations"][:2] == store["original"]["activations"]
    assert amend(store, preview["preview_sha256"])["status"] == "already_accepted"
    assert len(store["writes"]) == 4


@pytest.mark.parametrize(
    "field,value",
    [
        ("ledger_uri", "s3://private-fixture.invalid/other/activations.json"),
        ("baseline_revision", "f" * 40),
        ("namespace", "foreign-context"),
        ("original_ledger_sha256", "0" * 64),
        ("activations_used", 1),
        ("activations_used", True),
        ("prior_limit", 3),
        ("additional_attempts", 0),
        ("additional_attempts", -1),
        ("additional_attempts", True),
        ("owner_approval", {}),
        (
            "owner_approval",
            {"actor": "owner", "reference": "decision", "approved_at": "2026-01-01"},
        ),
    ],
)
def test_bad_or_foreign_approval_cannot_amend(store, field, value):
    store["approval"][field] = value
    with pytest.raises(ValueError):
        amend(store)
    assert store["writes"] == []


def test_stale_preview_cannot_write_and_native_conflict_is_not_retried(store, monkeypatch):
    preview = amend(store)
    store["version"] += 1
    with pytest.raises(ValueError, match="stale"):
        amend(store, preview["preview_sha256"])
    assert not store["writes"]
    preview = amend(store)
    calls = []

    def conflict(*args):
        calls.append(args)
        raise subprocess.CalledProcessError(1, "conditional-put")

    monkeypatch.setattr(release, "write_ledger", conflict)
    with pytest.raises(subprocess.CalledProcessError):
        amend(store, preview["preview_sha256"])
    assert len(calls) == 1
    assert store["ledger"] == store["original"]


@pytest.mark.parametrize(
    "fault",
    [
        "approval_changed",
        "approval_missing",
        "history_changed",
        "approval_scope",
        "duplicate_run",
        "arbitrary_limit",
    ],
)
def test_amended_reservation_fails_closed(store, monkeypatch, fault):
    preview = amend(store)
    amend(store, preview["preview_sha256"])
    if fault == "approval_changed":
        store["approval"]["additional_attempts"] = 4
    elif fault == "approval_missing":
        original_read = release.read_ledger

        def missing(bucket, key):
            if key.endswith("approval.json"):
                raise FileNotFoundError("approval unavailable")
            return original_read(bucket, key)

        monkeypatch.setattr(release, "read_ledger", missing)
    elif fault == "history_changed":
        store["ledger"]["activations"][0]["run_id"] = "999/1"
    elif fault == "approval_scope":
        store["ledger"]["amendment"]["approval_uri"] = "s3://other.invalid/approval.json"
    elif fault == "duplicate_run":
        store["ledger"]["activations"].append(deepcopy(store["ledger"]["activations"][0]))
    else:
        store["ledger"]["limit"] = 99
    with pytest.raises((ValueError, FileNotFoundError)):
        reserve(102)
    assert len(store["writes"]) == 1


def test_cannot_apply_a_second_or_conflicting_amendment(store):
    preview = amend(store)
    amend(store, preview["preview_sha256"])
    with pytest.raises(ValueError, match="already amended"):
        amend(store, "0" * 64)
    assert len(store["writes"]) == 1


def test_lost_readback_is_held_without_repeating_write(store, monkeypatch):
    preview = amend(store)
    writes = []
    monkeypatch.setattr(release, "write_ledger", lambda *args: writes.append(args))
    with pytest.raises(ValueError, match="not verified"):
        amend(store, preview["preview_sha256"])
    assert len(writes) == 1


def test_duplicate_reserved_run_never_consumes_another_attempt(store):
    preview = amend(store)
    amend(store, preview["preview_sha256"])
    assert reserve(102) == 3
    with pytest.raises(ValueError, match="run already reserved"):
        reserve(102)
    assert len(store["writes"]) == 2


def test_cli_preview_and_exact_acceptance(store, monkeypatch, capsys):
    args = [
        str(SCRIPT),
        "--amend-ledger-uri",
        LEDGER,
        "--approval-uri",
        APPROVAL,
        "--approval-sha256",
        release.document_digest(store["approval"]),
    ]
    monkeypatch.setattr(sys, "argv", args)
    release.main()
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "preview" and not store["writes"]
    monkeypatch.setattr(sys, "argv", args + ["--accept-preview-sha256", preview["preview_sha256"]])
    release.main()
    assert json.loads(capsys.readouterr().out)["status"] == "accepted"
    assert len(store["writes"]) == 1


def test_cli_rejects_mixed_release_and_approval_modes(store, monkeypatch):
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--amend-ledger-uri", LEDGER, "--receipt", "unread-receipt.json"]
    )
    with pytest.raises(SystemExit) as error:
        release.main()
    assert error.value.code == 2
    assert not store["writes"]


def test_recovery_rehearsal_requires_the_amended_ledger_and_preserved_state(store):
    preview = amend(store)
    amend(store, preview["preview_sha256"])
    active = {
        "baseline_revision": "a" * 40,
        "build_revision": "b" * 40,
        "schema_heads": {"context": "context_head", "gateway": "gateway_head"},
        "components": {
            name: {"image": "registry.example.invalid/image@sha256:" + "e" * 64}
            for name in release.COMPONENTS
        },
    }
    recovery = deepcopy(active)
    recovery["build_revision"] = "d" * 40
    retained = {key: "sha256:" + "f" * 64 for key in release.RETAINED_STATE}
    with pytest.raises(ValueError, match="second and final"):
        release.rehearse_recovery(active, recovery, retained, retained, 2)
    result = release.rehearse_recovery(
        active, recovery, retained, retained, 2, ledger=store["ledger"], ledger_uri=LEDGER
    )
    assert result["activation"] == 3 and result["retained_state"] == retained
    with pytest.raises(ValueError, match="count differs"):
        release.rehearse_recovery(
            active, recovery, retained, retained, 1, ledger=store["ledger"], ledger_uri=LEDGER
        )
    changed = {**retained, "prior_evidence": "sha256:" + "0" * 64}
    with pytest.raises(ValueError, match="retained state"):
        release.rehearse_recovery(
            active, recovery, retained, changed, 2, ledger=store["ledger"], ledger_uri=LEDGER
        )
    assert len(store["writes"]) == 1  # Rehearsal never reserves or writes.


def test_digest_contract_is_independent_of_pretty_printing():
    assert (
        release.document_digest({"z": 2, "a": "\u00e9"})
        == hashlib.sha256(b'{"a":"\\u00e9","z":2}').hexdigest()
    )


FOLLOWUP = "s3://private-fixture.invalid/context/approval-002.json"


def prepare_followup(store):
    preview = amend(store)
    amend(store, preview["preview_sha256"])
    for run in (102, 103, 104):
        reserve(run)
    previous = deepcopy(store["ledger"])
    approval = {
        **deepcopy(store["approval"]),
        "schema_version": "product-context-activation-amendment/v2",
        "amendment_id": "owner-recovery-002",
        "prior_limit": 5,
        "activations_used": 5,
        "additional_attempts": 1,
        "previous_ledger": previous,
        "original_ledger_sha256": release.document_digest(previous),
        "owner_approval": {"actor": "fixture-owner", "reference": "private-owner-decision-002",
                           "approved_at": "2026-01-02T00:00:00+00:00"},
    }
    store["extra_approvals"]["context/approval-002.json"] = approval
    return approval


def followup(store, preview=None):
    approval = store["extra_approvals"]["context/approval-002.json"]
    return release.amend_activation_limit(LEDGER, FOLLOWUP, release.document_digest(approval), preview)


def test_later_approval_preserves_all_five_attempts_and_authorizes_only_one_more(store):
    approval = prepare_followup(store)
    previous = deepcopy(store["ledger"])
    with pytest.raises(ValueError, match="budget exhausted"):
        reserve(105)
    preview = followup(store)
    assert preview["preview"]["prior_limit"] == 5
    assert preview["preview"]["new_limit"] == 6
    assert len(store["writes"]) == 4
    accepted = followup(store, preview["preview_sha256"])
    assert accepted["limit"] == 6
    assert store["ledger"]["schema_version"] == 3
    assert store["ledger"]["activations"] == previous["activations"]
    assert approval["previous_ledger"] == previous
    assert reserve(105) == 6
    with pytest.raises(ValueError, match="budget exhausted"):
        reserve(106)
    assert followup(store, preview["preview_sha256"])["status"] == "already_accepted"
    assert len(store["writes"]) == 6


@pytest.mark.parametrize("fault", ["prior_limit", "history", "missing_owner", "same_decision", "same_id", "snapshot", "used", "zero"])
def test_later_approval_does_not_rewrite_or_reuse_existing_authority(store, fault):
    approval = prepare_followup(store)
    if fault == "prior_limit":
        approval["prior_limit"] = 99
    elif fault == "history":
        approval["previous_ledger"]["activations"][0]["run_id"] = "999/1"
        approval["original_ledger_sha256"] = release.document_digest(approval["previous_ledger"])
    elif fault == "missing_owner":
        approval["owner_approval"] = {}
    elif fault == "same_decision":
        approval["owner_approval"] = deepcopy(store["approval"]["owner_approval"])
    elif fault == "same_id":
        approval["amendment_id"] = store["approval"]["amendment_id"]
    elif fault == "snapshot":
        approval["original_ledger_sha256"] = "0" * 64
    elif fault == "used":
        approval["activations_used"] = 4
    else:
        approval["additional_attempts"] = 0
    with pytest.raises(ValueError):
        followup(store)
    assert len(store["writes"]) == 4


def test_later_approval_stale_preview_cannot_write(store):
    prepare_followup(store)
    preview = followup(store)
    store["version"] += 1
    with pytest.raises(ValueError, match="stale"):
        followup(store, preview["preview_sha256"])
    assert len(store["writes"]) == 4


def test_later_limit_still_requires_the_original_approval(store):
    prepare_followup(store)
    preview = followup(store)
    followup(store, preview["preview_sha256"])
    store["approval"]["additional_attempts"] = 10
    with pytest.raises(ValueError, match="digest changed"):
        reserve(105)
    assert len(store["writes"]) == 5


def test_later_contract_cannot_replace_unamended_ledger(store):
    prepare_followup(store)
    store["ledger"] = deepcopy(store["original"])
    with pytest.raises(ValueError, match="Initial activation"):
        followup(store)
    assert len(store["writes"]) == 4


@pytest.mark.parametrize("fault", [None, "reused_first", "older_decision", "old_snapshot"])
def test_further_amendment_validates_the_entire_approval_chain(store, fault):
    second = prepare_followup(store)
    preview = followup(store)
    followup(store, preview["preview_sha256"])
    reserve(105)
    previous = deepcopy(store["ledger"])
    third = {**deepcopy(second), "amendment_id": "owner-recovery-003", "prior_limit": 6,
             "activations_used": 6, "previous_ledger": previous,
             "original_ledger_sha256": release.document_digest(previous),
             "owner_approval": {"actor": "fixture-owner", "reference": "private-owner-decision-003",
                                "approved_at": "2026-01-03T00:00:00+00:00"}}
    if fault == "reused_first":
        third["owner_approval"]["reference"] = store["approval"]["owner_approval"]["reference"]
    elif fault == "older_decision":
        third["owner_approval"]["approved_at"] = "2026-01-01T00:00:00+00:00"
    elif fault == "old_snapshot":
        third.update(previous_ledger=second["previous_ledger"], prior_limit=5, activations_used=5,
                     original_ledger_sha256=second["original_ledger_sha256"])
    store["extra_approvals"]["context/approval-003.json"] = third
    args = (LEDGER, "s3://private-fixture.invalid/context/approval-003.json", release.document_digest(third))
    if fault:
        with pytest.raises(ValueError):
            release.amend_activation_limit(*args)
        assert len(store["writes"]) == 6
    else:
        plan = release.amend_activation_limit(*args)
        assert plan["preview"]["new_limit"] == 7
        release.amend_activation_limit(*args, plan["preview_sha256"])
        assert reserve(106) == 7
        with pytest.raises(ValueError, match="budget exhausted"):
            reserve(107)
        assert store["ledger"]["activations"][:6] == previous["activations"]


def test_approval_chain_has_a_bounded_verification_depth(store):
    with pytest.raises(ValueError, match="verification bound"):
        release.activation_limit(store["ledger"], LEDGER, "a" * 40, "agent-context", _depth=16)
    assert not store["writes"]
