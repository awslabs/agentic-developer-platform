"""Freeze scoped result lineage before attempting Context delivery."""

import json
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from l5_services.models.publication import Publication


def create_publication(run, result, detail, findings, *, now):
    if (run.tenant_id != result.tenant_id or run.run_id != result.run_id
            or detail.tenant_id != result.tenant_id or detail.result_id != result.result_id
            or any(finding.tenant_id != result.tenant_id or finding.result_id != result.result_id
                   for finding in findings)):
        raise ValueError("result lineage does not match its run")
    scope = detail.payload["scope"]
    scope_valid = all(scope.get(field) for field in (
        "tenant_id", "product_id", "project_id", "relationship_revision", "owner_id", "visibility"))
    visibility = scope.get("visibility", "only_me")
    if (scope["tenant_id"], scope["product_id"], scope["project_id"]) != (
            run.tenant_id, run.product_id, run.project_id):
        raise ValueError("result scope does not match its run")
    source_refs = run.input.get("sources") or []
    if any(source not in source_refs for finding in findings for source in finding.payload["source_refs"]):
        raise ValueError("finding cites an unpinned source")
    manifest_ref = detail.payload.get("manifest_ref") or (run.manifest or {}).get("archive")
    identity = f"{run.tenant_id}/{result.result_id}/{result.version}/product-context/1.0"
    publication_id = str(uuid5(NAMESPACE_URL, identity))
    claims = [{"finding_id": finding.finding_id, "native_id": finding.native_id,
               "kind": finding.kind, "claim": finding.payload["claim"],
               "provider_severity": finding.payload["provider_severity"],
               "validation": finding.payload["validation"], "source_refs": finding.payload["source_refs"],
               "evidence": finding.payload["evidence"], "visibility": visibility,
               "locations": finding.payload["locations"], "assumptions": finding.payload["assumptions"],
               "mitigations": finding.payload["mitigations"]}
              for finding in sorted(findings, key=lambda row: row.finding_id)]
    payload = {
        "schema_version": "1.0", "contribution_id": publication_id, "scope": scope,
        "result_ref": {"tenant_id": run.tenant_id, "project_id": run.project_id,
                       "source_connection_id": "l5-security", "record_type": "security_result",
                       "record_id": result.result_id, "record_revision": str(result.version)},
        "run_id": run.run_id, "native_job_ref": detail.payload["native_job_ref"],
        "manifest_ref": manifest_ref, "source_refs": source_refs,
        "classification": "confidential" if visibility == "only_me" else "internal",
        "validation": claims[0]["validation"] if claims and len({item["validation"] for item in claims}) == 1
        else "unverified",
        "observed_at": detail.payload["observed_at"], "causal_origin": run.run_id,
        "evidence": [reference for claim in claims for reference in claim["evidence"]],
        "invalidation_watermark": 0, "claims": claims,
    }
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return Publication(tenant_id=run.tenant_id, publication_id=publication_id,
                       result_id=result.result_id, result_version=result.version,
                       destination="product-context", schema_version="1.0", contribution_hash=digest,
                       payload=payload, state="pending" if manifest_ref is not None and scope_valid
                       else "unavailable",
                       next_due_at=now,
                       attempts=0, revision=1, invalidation_watermark=0, applied_watermark=0)


def contribution_pages(publication):
    groups = [[]]
    evidence_count = 0
    for claim in publication.payload["claims"]:
        if len(groups[-1]) == 100 or evidence_count + len(claim["evidence"]) > 100:
            groups.append([])
            evidence_count = 0
        groups[-1].append(claim)
        evidence_count += len(claim["evidence"])
    if len(groups) == 1:
        return [publication.payload]
    return [{**publication.payload, "claims": claims,
             "evidence": [reference for claim in claims for reference in claim["evidence"]],
             "claim_page": {"index": index, "count": len(groups),
                            "total_claims": len(publication.payload["claims"]),
                            "contribution_hash": publication.contribution_hash}}
            for index, claims in enumerate(groups)]


def validate_receipt(publication, receipt):
    if not isinstance(receipt, dict) or any(
            not isinstance(receipt.get(field), str) or not receipt[field]
            for field in ("receipt_id", "contribution_id", "admitted_schema", "consumer_revision")):
        raise ValueError("Context did not return a durable receipt")
    if (receipt["contribution_id"] != publication.publication_id
            or receipt["admitted_schema"] != publication.schema_version
            or not isinstance(receipt.get("record_refs"), list) or len(receipt["record_refs"]) > 100
            or (publication.payload["claims"] and not receipt["record_refs"])):
        raise ValueError("Context receipt does not cover this contribution")
    scope = publication.payload["scope"]
    if any(not isinstance(reference, dict) or reference.get("tenant_id") != scope["tenant_id"]
           or reference.get("project_id") != scope["project_id"]
           or any(not isinstance(reference.get(field), str) or not reference[field] for field in (
               "source_connection_id", "record_type", "record_id", "record_revision"))
           for reference in receipt["record_refs"]):
        raise ValueError("Context receipt contains foreign records")
    if (len(publication.payload["claims"]) > 100 or len(publication.payload["evidence"]) > 100) and (
            receipt.get("contribution_hash") != publication.contribution_hash
            or type(receipt.get("claim_count")) is not int
            or receipt["claim_count"] != len(publication.payload["claims"])):
        raise ValueError("Context receipt does not cover every claim page")
    return receipt


def acknowledge(publication, receipt):
    validate_receipt(publication, receipt)
    if publication.state not in {"pending", "publishing", "retry_wait"}:
        raise ValueError("publication cannot be acknowledged in this state")
    publication.receipt = receipt
    publication.state = "published"
    publication.revision += 1
