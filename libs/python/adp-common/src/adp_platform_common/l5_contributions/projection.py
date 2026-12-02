"""Map an admitted L5 envelope to a qualified, non-authoritative summary record."""

from copy import deepcopy

from adp_platform_common.understanding import L5UnderstandingRecord

from .contract import KINDS, canonical, kind_of


CAPABILITIES = {
    "security_result": {"summary": "admitted", "detail": "owning_service_result",
                        "export": "owning_service_artifact"},
    "devops_result": {"summary": "admitted", "detail": "owning_service_result",
                      "export": "unavailable"},
    "finops_cost_result": {"summary": "admitted", "detail": "owning_service_result",
                           "export": "owning_service_native_answer"},
    "transform_result": {"summary": "admitted", "detail": "owning_service_result",
                         "export": "owning_service_artifact"},
    "well_architected_result": {"summary": "admitted", "detail": "owning_service_result",
                                "export": "unavailable"},
}


def devops_topology(value, scope):
    if (isinstance(value, dict) and value.get("status") == "available"
            and isinstance(value.get("source_ref"), dict)
            and value["source_ref"].get("tenant_id") == scope["tenant_id"]
            and value["source_ref"].get("project_id") == scope["project_id"]
            and isinstance(value.get("content_ref"), dict) and value["content_ref"]
            and value.get("version")):
        return deepcopy(value)
    return {"status": "unavailable", "reason": "native_export_unqualified"}


def devops_assets(values, scope):
    if not isinstance(values, list):
        return []
    assets = []
    for value in values:
        if not isinstance(value, dict):
            continue
        if (value.get("status") == "available" and isinstance(value.get("source_ref"), dict)
                and value["source_ref"].get("tenant_id") == scope["tenant_id"]
                and value["source_ref"].get("project_id") == scope["project_id"]
                and isinstance(value.get("content_ref"), dict) and value["content_ref"]
                and value.get("version")):
            assets.append(deepcopy(value))
        else:
            assets.append({"asset_id": value.get("asset_id"), "version": value.get("version"),
                           "kind": value.get("kind"), "status": "unavailable",
                           "reason": "native_export_unqualified"})
    return assets


def summary_record(payload, receipt, record_key):
    kind = kind_of(payload)
    if kind not in KINDS:
        raise ValueError("Unsupported L5 result kind")
    scope, reference = payload["scope"], payload["result_ref"]
    result = payload.get("result") or {}
    if kind == "security_result":
        summary = {"findings": payload.get("claims", []), "validation": payload.get("validation")}
        native_evidence = payload.get("evidence", [])
    elif kind == "devops_result":
        summary = {"findings": result.get("findings", []), "topology": devops_topology(result.get("topology"), scope),
                   "native_assets": devops_assets(result.get("native_assets", []), scope)}
        native_evidence = payload.get("evidence_refs", [])
    elif kind == "finops_cost_result":
        summary = {"cost": payload.get("cost")}
        native_evidence = payload.get("evidence_refs", [])
    elif kind == "transform_result":
        summary = {"goal": payload.get("goal"), "result": result}
        native_evidence = payload.get("evidence_refs", [])
    else:
        summary = {"recommendations": result.get("recommendations", []),
                   "limitations": result.get("limitations", []), "review_mode": result.get("review_mode")}
        native_evidence = payload.get("evidence_refs", [])
    observed_at = payload.get("observed_at") or result.get("observed_at")
    return L5UnderstandingRecord.model_validate({
        "record_id": "l5:" + record_key,
        "kind": "item",
        "record_revision": 1,
        "native_ref": {"tenant_id": scope["tenant_id"], "product_id": scope["product_id"],
                       "source_id": record_key, "native_id": reference["record_id"],
                       "native_revision": reference["record_revision"]},
        "payload": {"service_kind": kind, "summary": deepcopy(summary),
                    "source_refs": deepcopy(payload.get("source_refs", [])),
                    "native_evidence": deepcopy(native_evidence), "observed_at": observed_at,
                    "capabilities": deepcopy(CAPABILITIES[kind])},
        "evidence_refs": [{"record_key": record_key, "record_revision": reference["record_revision"],
                           "receipt_id": receipt["receipt_id"], "contribution_hash": receipt["contribution_hash"],
                           "start": 0, "end": len(canonical(payload))}],
        "origin": "documented", "coverage": {"native": deepcopy(result["coverage"])} if "coverage" in result else {},
    })
