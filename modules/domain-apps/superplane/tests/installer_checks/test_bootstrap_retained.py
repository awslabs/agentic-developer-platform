"""Retained history does not replace fresh source, expiry or live journal reads."""

import copy
from datetime import datetime, timedelta, timezone

import pytest

from installation import bootstrap_retained as owner


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "live",
        "sessions",
        "wrong-call",
        "changed",
        "foreign",
        "old-fence",
        "source",
    ],
)
def test_owner_requires_fresh_bound_source_and_stable_retained_history(
    monkeypatch, fault
):
    descriptor = dict(
        operation_id="operation",
        org_id="org",
        workspace_id="workspace",
        source_principal="run#1",
        source_key="call",
        source_fence=4,
    )
    retained = dict(
        reauthorization_id="previous",
        source_fence=1,
        proof_sha256="a" * 64,
        journal={k: descriptor[k] for k in ("operation_id", "org_id", "workspace_id")},
    )
    expiry = {
        **descriptor,
        "original_authority_expired": True,
        "issued_sessions_expired": True,
        "earliest_owner_evidence_at": (
            datetime.now(timezone.utc) - timedelta(minutes=1)
        ).isoformat(),
    }
    reads = []

    def read_retained():
        reads.append(True)
        value = copy.deepcopy(retained)
        if fault == "changed" and len(reads) > 1:
            value["proof_sha256"] = "b" * 64
        return value

    def source(*args, **kwargs):
        if fault == "source":
            raise ValueError("source not qualified")
        return {**descriptor, "record_id": "fresh-owner-record"}

    monkeypatch.setattr(owner, "collect", source)
    if fault == "live":
        expiry["earliest_owner_evidence_at"] = (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat()
    elif fault == "sessions":
        expiry["issued_sessions_expired"] = False
    elif fault == "wrong-call":
        expiry["source_key"] = "other"
    elif fault == "foreign":
        retained["journal"]["workspace_id"] = "other"
    elif fault == "old-fence":
        retained["source_fence"] = descriptor["source_fence"]

    def collect():
        return owner.collect_retained(
            {},
            {},
            descriptor,
            None,
            read_retained=read_retained,
            read_expiry=lambda: expiry,
        )

    if fault:
        with pytest.raises(ValueError):
            collect()
    else:
        result = collect()
        assert result["record_id"] == "fresh-owner-record"
        assert result["retained_revocation"] == retained
        assert result["evidence_kind"] == "bootstrap-retained-revocation-barrier-v1"
