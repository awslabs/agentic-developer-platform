"""One bounded inference against the admitted model and original serving workload."""

import base64
import hashlib
import json

from harness_jobs.identity import OperationRefused
from harness_jobs.leases import lock_lease

from .deployment_plan import document_digest
from .results import result_text


async def admitted_model(provider, operation, authorize):
    lease = operation.grant.lease
    parameters = operation.request.parameters
    await authorize()
    async with provider.domain_pool.acquire() as connection:
        raw = await connection.fetchval(
            "SELECT operation_request_json FROM deployments "
            "WHERE id::text=$1 AND org_id::text=$2 AND workspace_id::text=$3 "
            "AND operation_id::text=$4 AND workload_kind='serving'",
            parameters["controller_deployment_id"],
            lease.org_id,
            lease.workspace_id,
            operation.request.idempotency_key,
        )
    try:
        document = json.loads(raw)
        if document_digest(document) != parameters["controller_request_sha256"]:
            raise ValueError("reviewed request changed")
        model = document["model_name"]
        if not isinstance(model, str) or not 1 <= len(model) <= 500:
            raise ValueError("model unavailable")
    except (TypeError, KeyError, ValueError):
        raise OperationRefused("admitted serving model unavailable") from None
    await authorize()
    return model


async def probe(provider, operation, target, plan, known_references, authorize):
    model = await admitted_model(provider, operation, authorize)
    workspace = provider.workspace
    await authorize()
    secret = await workspace.request(
        operation,
        target,
        "GET",
        workspace.path(target, "Secret", plan.data["workload"]["auth_secret"]),
    )
    try:
        if secret.status_code != 200:
            raise ValueError("secret unavailable")
        token = (
            base64.b64decode(secret.json()["data"]["token"], validate=True)
            .decode()
            .strip()
        )
        if len(token) < 32:
            raise ValueError("secret invalid")
    except (KeyError, TypeError, ValueError, UnicodeDecodeError):
        raise OperationRefused("serving authentication unavailable") from None
    path = (
        workspace.path(
            target, "Service", "http:" + plan.data["workload"]["name"] + ":http"
        )
        + "/proxy/v1/chat/completions"
    )
    await authorize()
    response = await workspace.request(
        operation,
        target,
        "POST",
        path,
        body={
            "model": model,
            "messages": [{"role": "user", "content": "Reply with one short sentence."}],
            "max_tokens": 32,
            "temperature": 0,
        },
        headers={"X-Superplane-Token": token},
    )
    if response.status_code != 200:
        raise OperationRefused("approved serving inference unavailable")
    try:
        output = response.json()
        if output["model"] != model or len(output["choices"]) != 1:
            raise ValueError("inference model changed")
        answer = output["choices"][0]["message"]["content"]
        if (
            not isinstance(answer, str)
            or not answer.strip()
            or len(answer.encode()) > 2048
        ):
            raise ValueError("empty or oversized answer")
        content = result_text(
            json.dumps({"superplane_result_version": 1, "text": answer})
        )
        if content is None:
            raise ValueError("answer missing")
    except (KeyError, TypeError, ValueError, IndexError):
        raise OperationRefused("approved serving inference result invalid") from None
    await authorize()

    placements = []

    async def verify_placement(pod):
        placement = await provider.verify_pod_allocation(
            operation, target, plan, pod, authorize
        )
        placements.append(placement)
        return placement

    if not await workspace.workload_ready(
        operation,
        target,
        plan,
        known_references=known_references,
        authorize=authorize,
        verify_placement=verify_placement,
    ):
        raise OperationRefused("serving placement changed during inference")
    if (
        len(placements) != 2 * plan.data.get("serving_replicas", 1)
        or placements[::2] != placements[1::2]
    ):
        raise OperationRefused("serving allocation changed during inference")
    await authorize()
    prefix = (
        f"kubernetes:Deployment:{target['namespace']}:{plan.data['workload']['name']}:"
    )
    originals = {
        reference.removeprefix(prefix)
        for reference in known_references
        if reference.startswith(prefix)
    }
    if len(originals) != 1 or not next(iter(originals)):
        raise OperationRefused("original serving Deployment identity unavailable")
    return await capture(
        provider, operation, plan, model, content, placements[0], next(iter(originals))
    )


async def capture(provider, operation, plan, model, content, placement, deployment_uid):
    lease = operation.grant.lease
    spec = plan.data["workload"]
    pod_uid = placement[1]
    placement_json = placement_document(placement)
    sizing_json = json.dumps(
        {
            "requested_gpu_count": spec["gpu_count"],
            "approved_node_count": plan.data["node_count"],
            "approved_instance_type": plan.data.get("instance_type"),
            "approved_accelerator_choices": plan.data.get("accelerators", []),
            "max_cost_micros": operation.max_cost_micros,
            "max_runtime_seconds": operation.max_runtime_seconds,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    text, redacted = content
    if (
        len(placement_json.encode()) > 2048
        or len(sizing_json.encode()) > 2048
        or not text
        or len(text.encode()) > 4096
    ):
        raise OperationRefused("serving result exceeds retained evidence bounds")
    digest = hashlib.sha256(text.encode()).hexdigest()
    values = (
        lease.operation_id,
        lease.org_id,
        lease.workspace_id,
        operation.request.parameters["controller_deployment_id"],
        operation.request.parameters["allocation_id"],
        operation.plan_digest,
        deployment_uid,
        pod_uid,
        model,
        placement_json,
        sizing_json,
        text,
        digest,
        redacted,
        operation.request.parameters.get("product_run_id"),
    )
    async with provider.execution_pool.acquire() as execution, execution.transaction():
        if not await lock_lease(execution, lease):
            raise OperationRefused("serving result publication authority expired")
        async with (
            provider.domain_pool.acquire() as connection,
            connection.transaction(),
        ):
            await connection.execute(
                "INSERT INTO controller_serving_results "
                "(operation_id,org_id,workspace_id,deployment_id,allocation_id,plan_digest,"
                "deployment_uid,pod_uid,model_name,placement_json,sizing_json,content,sha256,redacted,product_run_id) "
                "VALUES ($1,$2::text::uuid,$3::text::uuid,$4::text::uuid,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) "
                "ON CONFLICT(operation_id) DO NOTHING",
                *values,
            )
            row = await connection.fetchrow(
                "SELECT operation_id,org_id::text,workspace_id::text,deployment_id::text,"
                "allocation_id,plan_digest,deployment_uid,pod_uid,model_name,"
                "placement_json,sizing_json,content,sha256,redacted,product_run_id "
                "FROM controller_serving_results WHERE operation_id=$1",
                lease.operation_id,
            )
            if row is None or tuple(row.values()) != values:
                raise OperationRefused("retained serving result identity changed")
    return digest


def placement_document(placement):
    return json.dumps(
        dict(
            zip(
                (
                    "cluster_arn",
                    "pod_uid",
                    "node_name",
                    "node_uid",
                    "provider_id",
                    "account_id",
                    "region",
                    "zone",
                    "instance_id",
                ),
                placement,
                strict=True,
            )
        ),
        sort_keys=True,
        separators=(",", ":"),
    )
