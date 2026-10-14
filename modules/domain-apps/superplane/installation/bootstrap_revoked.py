"""Owner evidence after native revocation of a pre-namespace registrar prefix."""

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path

from .bootstrap_denial import verify_absence
from .bootstrap_recovery import collect, source_contract
from .provider_authority import require


def revoked_contract():
    path = (
        Path(__file__).resolve().parents[4]
        / "modules/gateway/src/shared/domain_bootstrap_revoked.py"
    )
    spec = importlib.util.spec_from_file_location("bootstrap_revoked_contract", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def expired(descriptor, value):
    require(
        value.get("original_authority_expired") is True
        and value.get("issued_sessions_expired") is True
        and datetime.now(timezone.utc)
        >= datetime.fromisoformat(value["earliest_owner_evidence_at"])
        and all(
            value[k] == descriptor[k]
            for k in ("operation_id", "source_principal", "source_key", "source_fence")
        )
    )


def collect_revoked(
    enrollment,
    original,
    descriptor,
    session,
    *,
    read_snapshot,
    read_expiry,
    retained_namespace=False,
    **source_options,
):
    before, expiry = read_snapshot(), read_expiry()
    expired(descriptor, expiry)
    evidence = collect(enrollment, original, descriptor, session, **source_options)
    require(
        source_contract()
        .qualified_source(evidence["source_image"])
        .get("registrar_prefix")
        is True
    )
    schema = revoked_contract()
    evidence.update(
        evidence_kind=schema.NAMESPACE_KIND if retained_namespace else schema.KIND,
        revoked_bootstrap=before["revoked_bootstrap"],
    )
    schema.validate_revoked(evidence)
    rows = before["journals"]
    require(
        {r["generation"] for r in rows}
        == {j["generation"] for j in evidence["revoked_bootstrap"]["journals"]}
    )
    eks = session.client("eks", region_name=enrollment["authority"]["region"])
    for row in rows:
        require(row["revoked"] is True)
        verify_absence(
            eks,
            json.loads(row["plan_json"]),
            cluster_name=row["cluster_arn"].split("/")[-1],
        )
    require(before == read_snapshot() and expiry == read_expiry())
    return evidence


def qualify_cleanup(
    enrollment,
    original,
    descriptor,
    session,
    *,
    read_snapshot,
    read_expiry,
    **source_options,
):
    """Read-only source qualification before a native cleanup composition starts.

    No recovery evidence is published here. The caller must re-read the expired
    execution and snapshot on every cleanup boundary while holding its native lock.
    """
    before, expiry = read_snapshot(), read_expiry()
    expired(descriptor, expiry)
    evidence = collect(enrollment, original, descriptor, session, **source_options)
    require(
        source_contract()
        .qualified_source(evidence["source_image"])
        .get("registrar_prefix")
        is True
    )
    row = before["journal"]
    identity = revoked_contract().journal_identity(row, complete=False)
    require(
        all(
            identity[k] == descriptor[k]
            for k in ("operation_id", "org_id", "workspace_id")
        )
    )
    require(before == read_snapshot() and expiry == read_expiry())
    return {
        **identity,
        "evidence_kind": revoked_contract().KIND,
        "original_authority_expired": True,
        "issued_sessions_expired": True,
    }
