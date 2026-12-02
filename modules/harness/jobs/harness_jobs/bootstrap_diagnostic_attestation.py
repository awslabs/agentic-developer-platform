"""Owner-attested diagnostic history carried into an explicit native decision.

The hashes identify an immutable reviewed record. They do not prove stdin or
grant recovery authority. The normal owner evidence and original-human decision
must carry exactly the same metadata, including its uncertainty classification.
"""

import re

from .bootstrap_provenance_assumption import JOURNAL_FIELDS, SOURCE_FIELDS, digest

KIND = "owner-attested-bootstrap-diagnostics-v1"
CLASSIFICATION = "operator-attested-stdin-assumption"
ENVIRONMENT_KIND = "owner-attested-post-terminal-envfrom-v1"
DIGEST_FIELDS = {
    "manifest_sha256",
    "closure_sha256",
    "source_binding_sha256",
    "journal_binding_sha256",
    "closed_source_journal_sha256",
    "protected_history_sha256",
}


def require(value):
    if not value:
        raise ValueError("diagnostic attestation differs from its native review")


def validate_environment(value):
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "kind",
            "executed_payload_verified",
            "installation_id",
            "archive_sha256",
            "configmap_sha256",
            "maintenance_sha256",
        }
    )
    require(
        value["kind"] == ENVIRONMENT_KIND
        and value["executed_payload_verified"] is False
    )
    require(
        isinstance(value["installation_id"], str)
        and re.fullmatch(r"[a-f0-9]{24}", value["installation_id"])
    )
    require(
        all(
            isinstance(value[k], str) and re.fullmatch(r"[a-f0-9]{64}", value[k])
            for k in ("archive_sha256", "configmap_sha256", "maintenance_sha256")
        )
    )
    return value


def validate(value, *, closure_sha256):
    require(isinstance(value, dict))
    require(
        set(value) - {"environment_assumption"}
        == DIGEST_FIELDS
        | {
            "kind",
            "classification",
            "executed_stdin_verified",
            "local_programs_reviewed_as_read_only",
            "stdin_records",
        }
    )
    require(
        value["kind"] == KIND
        and value["classification"] == CLASSIFICATION
        and value["executed_stdin_verified"] is False
        and value["local_programs_reviewed_as_read_only"] is True
        and value["closure_sha256"] == closure_sha256
    )
    require(
        all(
            isinstance(value[k], str) and re.fullmatch(r"[a-f0-9]{64}", value[k])
            for k in DIGEST_FIELDS
        )
    )
    records = value["stdin_records"]
    require(isinstance(records, list) and 1 <= len(records) <= 32)
    for record in records:
        require(
            isinstance(record, dict) and set(record) == {"audit_id", "program_sha256"}
        )
        require(
            isinstance(record["audit_id"], str)
            and re.fullmatch(
                r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", record["audit_id"]
            )
        )
        require(
            isinstance(record["program_sha256"], str)
            and re.fullmatch(r"[a-f0-9]{64}", record["program_sha256"])
        )
    require(len({r["audit_id"] for r in records}) == len(records))
    require(records == sorted(records, key=lambda r: r["audit_id"]))
    if "environment_assumption" in value:
        validate_environment(value["environment_assumption"])
    return value


def validate_owner(value):
    """Only a settled, fully revoked reader-component source may use this path."""
    from .settled_bootstrap import validate as validate_closure

    closure = validate_closure(value.get("settled_bootstrap"))
    attestation = validate(
        value.get("provenance_assumption"), closure_sha256=digest(closure)
    )
    require(value.get("evidence_kind") == "bootstrap-reader-components-revoked-v1")
    if "environment_assumption" in attestation:
        require(
            attestation["environment_assumption"]["installation_id"]
            == value.get("installation_id")
        )
    require(
        digest({k: value.get(k) for k in SOURCE_FIELDS})
        == attestation["source_binding_sha256"]
    )
    require(value.get("source_audit", {}).get("provenance_assumption") == attestation)
    revoked = value["revoked_bootstrap"]
    rows = [
        j
        for j in revoked["journals"]
        if j["generation"] == revoked["current_generation"]
    ]
    require(len(rows) == 1)
    row = rows[0]
    require(
        digest({k: row[k] for k in JOURNAL_FIELDS})
        == attestation["journal_binding_sha256"]
    )
    require(
        row.get("revoked_progress_sha256")
        == attestation["closed_source_journal_sha256"]
    )
    return attestation
