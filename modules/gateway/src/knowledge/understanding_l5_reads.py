"""Bounded, revision-aware L5 comparison through the owning result reader."""

import re

from adp_platform_common.l5_contributions.contract import canonical, kind_of, storage_key
from adp_platform_common.l5_contributions.projection import summary_record
from fastapi import HTTPException

from src.l5_consumer_authority import current, denied, snapshot
from src.l5_integration import GatewayConfigurationBackend

SERVICE_FIELDS = {
    "security_result": ("coverage", "coverage_mode", "finding_count", "observed_at"),
    "devops_result": ("coverage", "coverage_mode", "finding_count", "observed_at"),
    "finops_cost_result": ("attribution", "comparison", "native", "observed_at"),
    "transform_result": ("verification_status", "dependency_comparison", "scope_status", "limitations", "observed_at"),
    "well_architected_result": ("review_mode", "recommendations", "limitations", "coverage", "observed_at"),
}
NATIVE_KINDS = {
    "devops_result": "devops_investigation",
    "finops_cost_result": "finops_cost_inquiry",
    "well_architected_result": "well_architected_result",
}


def service_summary(kind, detail):
    fields = {key: detail[key] for key in SERVICE_FIELDS[kind] if key in detail}
    if kind == "finops_cost_result" and "native" in fields:
        if not isinstance(fields["native"], dict):
            return None
        fields["native"] = {"status": fields["native"].get("status")}
    if len(canonical(fields)) > 65536:
        return None
    return fields


async def read_comparison(db, actor, product_id, contribution_id, *, publication_reader):
    if actor.account_type != "human":
        raise denied()
    run, publication = await current(db, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="read")
    if run.product_id != product_id or run.tenant_id != actor.org_id:
        raise denied()
    before = snapshot(run, publication)
    payload = publication.payload
    key = storage_key(payload["scope"], payload["result_ref"], publication.destination, publication.schema_version)
    admitted = await publication_reader(actor, publication)
    if (
        not isinstance(admitted, dict)
        or admitted != {**payload, "contribution_hash": publication.contribution_hash}
        or not isinstance(publication.receipt, dict)
    ):
        raise denied()
    record = summary_record(payload, publication.receipt, key)
    reference = payload["result_ref"]
    entry = {
        "native_revision": reference["record_revision"],
        "publication": {
            "record_id": record.record_id,
            "native_citation": f"{kind_of(payload)}:{reference['record_id']}@{reference['record_revision']}",
            "summary": record.payload["summary"],
            "evidence_refs": [item.model_dump() for item in record.evidence_refs],
            "source_refs": record.payload["source_refs"],
            "coverage": record.coverage,
            "observed_at": record.payload["observed_at"],
        },
    }
    entries = [entry]
    service_status = "unavailable"
    try:
        store = await GatewayConfigurationBackend(db, actor).result_store(run.product_id, run.project_id, run.service_id)
        if (run.service_id == "well_architected" and not store.wa_reader_ready) or (
            run.service_id == "transform" and not store.transform_reader_ready
        ):
            raise HTTPException(404)
        detail = await store.get(publication.result_id)
    except HTTPException as error:
        if error.status_code not in {404, 503}:
            raise
    else:
        if (
            not isinstance(detail, dict)
            or detail.get("result_id") != publication.result_id
            or detail.get("run_id") != run.run_id
            or detail.get("scope") != payload["scope"]
            or detail.get("service_id", run.service_id) != run.service_id
            or detail.get("kind", NATIVE_KINDS.get(kind_of(payload))) != NATIVE_KINDS.get(kind_of(payload))
        ):
            raise denied()
        revision = detail.get("revision")
        if not isinstance(revision, str | int) or isinstance(revision, bool) or not str(revision):
            raise denied()
        selected = service_summary(kind_of(payload), detail)
        if selected is not None:
            service_status = "available"
            service = {"summary": selected, "observed_at": detail.get("observed_at"), "coverage": detail.get("coverage", {})}
            if str(revision) == reference["record_revision"]:
                entry["service"] = service
            else:
                entries.append({"native_revision": str(revision), "service": service})
    active_run, active_publication = await current(
        db,
        actor,
        tenant_id=actor.org_id,
        contribution_id=contribution_id,
        destination="product-context",
        action="read",
    )
    if active_run.product_id != product_id or snapshot(active_run, active_publication) != before:
        raise denied()
    if await publication_reader(actor, active_publication) != admitted:
        raise denied()
    return {
        "contribution_id": contribution_id,
        "service_kind": kind_of(payload),
        "detail_status": service_status,
        "entries": entries,
        "capabilities": record.payload["capabilities"],
    }


async def use_for_later_task(db, actor, product_id, contribution_id, task_id, *, publication_reader, usage_writer):
    if actor.account_type != "human" or not isinstance(task_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id) is None:
        raise denied()
    run, publication = await current(
        db, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="use", task_id=task_id
    )
    if run.product_id != product_id or run.tenant_id != actor.org_id:
        raise denied()
    before = snapshot(run, publication)
    readback = await read_comparison(db, actor, product_id, contribution_id, publication_reader=publication_reader)
    active_run, active_publication = await current(
        db, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="use", task_id=task_id
    )
    if active_run.product_id != product_id or snapshot(active_run, active_publication) != before:
        raise denied()
    receipt = await usage_writer(actor, active_publication, task_id=task_id, read_only=False)
    expected = {
        "scope": publication.payload["scope"],
        "result_ref": publication.payload["result_ref"],
        "contribution_id": contribution_id,
        "task_id": task_id,
        "actor_id": actor.user_id,
        "citation": f"{kind_of(publication.payload)}:{publication.result_id}@{publication.result_version}",
    }
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {*expected, "receipt_id"}
        or any(receipt[key] != value for key, value in expected.items())
        or not isinstance(receipt.get("receipt_id"), str)
        or not receipt["receipt_id"]
    ):
        raise denied()
    released_run, released_publication = await current(
        db, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="use", task_id=task_id
    )
    if released_run.product_id != product_id or snapshot(released_run, released_publication) != before:
        raise denied()
    if await publication_reader(actor, released_publication) != {**publication.payload, "contribution_hash": publication.contribution_hash}:
        raise denied()
    return {"readback": readback, "usage_receipt": receipt}
