"""Durable admission for the parser owned by one native Product index attempt."""

import asyncio
import json
import os

from sqlalchemy import select, text

from src.knowledge.capability_configuration import load
from src.knowledge.structural_parser_runtime import KubernetesParser, descriptor, require, transfer
from src.products.models import ProductOperation


async def command(db, gateway_db, authority, operation, args, *, runtime_factory=KubernetesParser):
    require(authority.product_id and authority.tenant_id and authority.asset_type == "repo")
    params = {"asset": authority.asset_id, "attempt": authority.attempt_id}
    plan = await db.scalar(
        text("""SELECT metadata->'context_plan' FROM knowledge_assets
        WHERE id=CAST(:asset AS uuid) AND ingestion_attempt_id=CAST(:attempt AS uuid) FOR UPDATE"""),
        params,
    )
    require(isinstance(plan, dict) and plan.get("attempt_id") == authority.attempt_id)
    native = await gateway_db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == authority.tenant_id,
            ProductOperation.product_id == authority.product_id,
            ProductOperation.id == plan["operation_id"],
            ProductOperation.operation == "indexProductContext",
        )
    )
    require(native is not None and (operation == "cancel" or native.state in {"queued", "running"}))
    record = plan.get("parser_runtime")
    runtime = runtime_factory()
    if operation == "cancel":
        require(not args and record is not None and record.get("uid") and record["state"] in {"created", "deleting"})
        from src.knowledge.structural_parser_runtime import NAMESPACE, job_name

        code, job = await asyncio.to_thread(
            runtime.request, "GET", f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{job_name(authority)}", allowed=(200, 404)
        )
        if code == 404:
            return {"status": "deleted"}
        require(job["metadata"]["uid"] == record["uid"])
        await db.execute(
            text("""UPDATE knowledge_assets SET metadata=jsonb_set(
            metadata, '{context_plan,parser_runtime,state}', '"deleting"'::jsonb)
            WHERE id=CAST(:asset AS uuid) AND ingestion_attempt_id=CAST(:attempt AS uuid)"""),
            params,
        )
        await db.commit()
        await asyncio.to_thread(runtime.remove, authority, record["uid"])
        return {"status": "deleting"}
    revision, _ = await load(db, authority.tenant_id, authority.product_id)
    require(revision == plan["configuration_revision"], "Product configuration changed during structural indexing")
    image = os.environ.get("PRODUCT_STRUCTURE_PARSER_IMAGE", "")
    if operation == "available":
        from src.knowledge.structural_parser_runtime import IMAGE

        require(not args)
        return {"available": bool(IMAGE.fullmatch(image))}

    async def save(record):
        await db.execute(
            text("""UPDATE knowledge_assets SET metadata=jsonb_set(
            metadata, '{context_plan,parser_runtime}', CAST(:record AS jsonb))
            WHERE id=CAST(:asset AS uuid) AND ingestion_attempt_id=CAST(:attempt AS uuid)"""),
            {**params, "record": json.dumps(record)},
        )

    if operation == "start":
        selected = descriptor(authority, plan, args, image)
        fresh = record is None
        if fresh:
            record = {"descriptor": selected, "state": "creating"}
            await save(record)
            # Persist the resource reservation before any Kubernetes mutation.
            # An uncertain create can only be observed on replay, never repeated.
            await db.commit()
        require(record["descriptor"] == selected and record["state"] in {"creating", "created"})
        job = await asyncio.to_thread(runtime.job, authority, selected, create=fresh)
        require(record.get("uid", job["metadata"]["uid"]) == job["metadata"]["uid"])
        # Reacquire current attempt authority after the committed reservation.
        current = await db.scalar(
            text("""SELECT metadata->'context_plan'->'parser_runtime'
            FROM knowledge_assets WHERE id=CAST(:asset AS uuid)
            AND ingestion_attempt_id=CAST(:attempt AS uuid) AND status IN ('queued','indexing') FOR UPDATE"""),
            params,
        )
        require(current == record, "Parser admission changed during launch")
        record = {**record, "uid": job["metadata"]["uid"], "state": "created"}
        await save(record)
        return {"manifest": selected["manifest"]}
    require(record is not None and record["state"] == "created")
    require(record["descriptor"]["image"] == image, "Structural parser release changed during indexing")
    # Bind every transfer to the original resource UID; a replacement never
    # inherits the deleted Job's source, result or authority.
    result = await asyncio.to_thread(transfer, runtime, authority, record["descriptor"], operation, args, expected_uid=record["uid"])
    return result
