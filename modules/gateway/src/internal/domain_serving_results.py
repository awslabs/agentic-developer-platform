"""Publish operation progress and retained inference to its protected issue."""

import hashlib
import json
import re

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.internal.domain_current_identity import current_human_identity
from src.internal.domain_operation_dispatch import paid_operation
from src.internal.domain_operation_store import domain_connect, harness
from src.internal.domain_registered_target import registered_aws_request


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def source_target(execution, grant, *, tenant, run_id, owner_ids):
    try:
        target = {
            "run_id": run_id,
            "repo": execution["repo"]["S"],
            "issue": int(execution["issue_number"]["N"]),
            "installation_id": int(execution["installation_id"]["N"]),
            "repository_id": int(execution["provider_repository_id"]["N"]),
        }
        if (
            execution["invocation_id"]["S"] != run_id
            or execution["tenant_id"]["S"] != tenant
            or execution["status"]["S"] not in {"active", "completed"}
            or execution.get("provider", {"S": "github"}) != {"S": "github"}
            or execution.get("provider_instance", {"S": "https://github.com"}) != {"S": "https://github.com"}
            or grant["tenant_id"]["S"] != tenant
            or grant["authority_org_id"]["S"] != tenant
            or grant["authority_human_id"]["S"] not in owner_ids
            or grant["principal"]["S"] != run_id + "#" + execution["current_attempt"]["N"]
            or grant.get("revoked") != {"BOOL": False}
            or target["repo"] not in grant["repo_scope"]["SS"]
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", target["repo"])
            or any(part in {".", ".."} for part in target["repo"].split("/"))
            or any(target[key] < 1 for key in ("issue", "installation_id", "repository_id"))
        ):
            raise ValueError("original issue assignment differs")
        return target
    except (KeyError, TypeError, ValueError):
        raise HTTPException(403, "original serving report destination unavailable") from None


async def original_source(db, store, binding, operation, run_id):
    from src.admin.installations.resolver import OwnerState, resolve_installation_owner
    from src.auth.product_aws_authority import connection_for_product, current_project
    from src.products.models import ProjectRun
    from src.products.work_scope import resolve_project
    from src.shared.models.onboarding import TenantMembership
    from src.shared.models.organization import User

    async with domain_connect(binding) as connection:
        grants = await connection.fetch(
            "SELECT permissions,revoked_at FROM workspace_grants WHERE workspace_id::text=$1 "
            "AND org_id::text=$2 AND principal=$3 AND principal_type='human'",
            operation["workspace_id"],
            binding.org_id,
            operation["requester"],
        )
    read_grants = {"workspace:read", "workspace:spend", "workspace:provision", "workspace:renew_credential", "workspace:administer"}
    permissions = set(grants[0]["permissions"].split()) if len(grants) == 1 else set()
    explicit_workspace_access = bool(permissions) and permissions <= read_grants and grants[0]["revoked_at"] is None

    run = await db.get(ProjectRun, (binding.adp_org_id, run_id), populate_existing=True)
    identity = await current_human_identity(db, subject=operation["requester"], adp_org_id=binding.adp_org_id)
    if (
        run is None
        or identity.get("subject") != operation["requester"]
        or identity.get("adp_org_id") != binding.adp_org_id
        or identity.get("principal_type") != "human"
        or identity.get("active") is not True
        or identity.get("enabled") is not True
        or not identity.get("membership_id")
    ):
        raise HTTPException(403, "serving report owner unavailable")
    user = await db.scalar(
        select(User)
        .join(TenantMembership, TenantMembership.user_id == User.id)
        .where(
            TenantMembership.id == identity["membership_id"],
            TenantMembership.tenant_id == binding.adp_org_id,
            TenantMembership.revoked_at.is_(None),
            User.id == run.owner_user_id,
            User.org_id == binding.adp_org_id,
        )
        .execution_options(populate_existing=True)
    )
    if user is None or user.user_kind != "human" or user.is_shadow:
        raise HTTPException(403, "serving report owner unavailable")
    project = await resolve_project(db, tenant_id=binding.adp_org_id, product_id=run.product_id, project_id=run.project_id)
    if project.relationship_revision != run.relationship_revision:
        raise HTTPException(403, "serving report project changed")
    await current_project(db, org_id=binding.adp_org_id, product_id=run.product_id, project_id=run.project_id)
    partition = "TENANT#" + binding.adp_org_id
    execution = await run_in_threadpool(store._read, partition, "EXEC#" + run_id)
    attempt = (execution or {}).get("current_attempt", {}).get("N", "")
    grant = await run_in_threadpool(store._read, partition, "GRANT#" + run_id + "#" + attempt)
    target = source_target(execution, grant, tenant=binding.adp_org_id, run_id=run_id, owner_ids={operation["requester"], user.id})
    authority = await run_in_threadpool(store._read, partition, "AUTHORITY#" + grant["authority_reference_id"]["S"])
    if not authority or authority.get("status") != {"S": "active"} or authority.get("human_id") != grant["authority_human_id"]:
        raise HTTPException(403, "serving report authority revoked")
    owner, state = await resolve_installation_owner(target["installation_id"], db=db)
    if state is not OwnerState.RESOLVED or owner is None or owner.tenant_id != binding.adp_org_id:
        raise HTTPException(403, "serving report installation unavailable")
    parameters = harness("identity").decode_payload(operation["request_payload"]).parameters
    from src.internal.domain_registered_target import FIELDS, registered_target

    receipt = await registered_target(
        binding,
        operation,
        account=parameters["provider_account_id"],
        credential_id=parameters["credential_id"],
        region=None,
        require_management=not explicit_workspace_access,
    )
    if (
        receipt["product_id"] != run.product_id
        or receipt["project_id"] != run.project_id
        or hashlib.sha256(canonical({field: receipt[field] for field in FIELDS}).encode()).hexdigest() != parameters.get("registered_binding_sha256")
    ):
        raise HTTPException(403, "serving report Product binding differs")
    credential = await connection_for_product(
        db,
        credential_id=receipt["credential_reference_id"],
        product_id=run.product_id,
        org_id=binding.adp_org_id,
        user_id=user.id,
    )
    if credential.agent_consent is not True or credential.product_id != run.product_id or credential.user_id is not None:
        raise HTTPException(403, "serving report consent revoked")
    return target


def report_body(result, operation):
    marker = hashlib.sha256((operation["operation_id"] + ":" + operation["plan_digest"]).encode()).hexdigest()
    parameters = harness("identity").decode_payload(operation["request_payload"]).parameters
    retention = parameters.get("registered_retention", "unknown")
    if operation["cleanup_required"]:
        cleanup = "Required; owned-resource removal is not yet verified."
    elif operation["state"] == "succeeded" and retention == "retain":
        cleanup = "Serving resources retained under the approved retention policy."
    elif operation["state"] == "succeeded" and retention == "cleanup":
        cleanup = "The operation journal records completed owned-resource cleanup."
    else:
        cleanup = "Not confirmed complete by the operation journal."
    if result is None:
        return (
            f"<!-- adp-superplane-inference:v1:{marker} -->\n"
            "## Superplane operation result\n\n"
            f"Operation: `{operation['operation_id']}`; state: `{operation['state']}`.\n\n"
            "No verified inference result has been captured. Pod health alone is not inference success.\n\n"
            f"Cleanup: {cleanup}\n\n"
            "Inspect this operation's authorized progress for the failing step before retrying; "
            "resume the original operation rather than requesting duplicate capacity."
        )
    placement = json.loads(result["placement_json"])
    sizing = json.loads(result["sizing_json"])
    return (
        f"<!-- adp-superplane-inference:v1:{marker} -->\n"
        "## Superplane inference result\n\n"
        f"Model: `{result['model_name']}`\n\n"
        f"Observed placement: {placement['region']} / {placement['zone']}; "
        f"requested GPUs: {sizing['requested_gpu_count']}.\n\n"
        f"Approved sizing: {sizing.get('approved_node_count', 'unavailable')} node(s); "
        f"instance type: {sizing.get('approved_instance_type') or 'provider-selected'}; "
        f"accelerator choices: {canonical(sizing.get('approved_accelerator_choices', []))}.\n\n"
        f"Approved limits: {sizing.get('max_cost_micros', 'unavailable')} cost micro-units; "
        f"{sizing.get('max_runtime_seconds', 'unavailable')} seconds.\n\n"
        f"Progress: inference observed; operation `{operation['state']}`.\n\n"
        f"Cleanup: {cleanup}\n\n"
        f"{result['content']}\n\n"
        f"Result SHA-256: `{result['sha256']}`.\n\n"
        "This records the observed inference and journal state, not continued availability."
    )


class IssuePublisher:
    async def publish(self, tenant, target, body, *, authorize, previous_sha256=None):
        from src.knowledge.github_app_service import mint_installation_token_with_expiry, resolve_tenant_app_credentials

        await authorize()
        app_id, key = await resolve_tenant_app_credentials(tenant)
        token, _ = await mint_installation_token_with_expiry(
            app_id,
            key,
            target["installation_id"],
            repositories=[target["repo"].split("/")[1]],
            permissions={"issues": "write", "metadata": "read"},
        )
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
        async with httpx.AsyncClient(base_url="https://api.github.com", timeout=10, trust_env=False, follow_redirects=False) as client:
            return await self.send(client, target, body, headers, app_id, authorize=authorize, previous_sha256=previous_sha256)

    async def send(self, client, target, body, headers, app_id, *, authorize, previous_sha256=None):
        async def request(method, path, **kwargs):
            await authorize()
            response = await client.request(method, path, headers=headers, **kwargs)
            response.raise_for_status()
            return response

        repo_path = "/repos/" + target["repo"]
        repo = (await request("GET", repo_path)).json()
        if repo.get("id") != target["repository_id"] or repo.get("full_name") != target["repo"]:
            raise HTTPException(403, "serving report repository changed")
        issue_path = repo_path + "/issues/" + str(target["issue"])
        issue = (await request("GET", issue_path)).json()
        if issue.get("number") != target["issue"] or issue.get("pull_request"):
            raise HTTPException(403, "serving report issue changed")
        marker = body.splitlines()[0]

        def receipt(comment):
            if (
                not isinstance(comment, dict)
                or type(comment.get("id")) is not int
                or comment["id"] < 1
                or comment.get("body") != body
                or str((comment.get("performed_via_github_app") or {}).get("id")) != str(app_id)
                or (comment.get("user") or {}).get("type") != "Bot"
            ):
                raise HTTPException(409, "serving report comment identity differs")
            return {"comment_id": comment["id"], "target": target}

        for page in range(1, 11):
            response = await request("GET", issue_path + "/comments", params={"per_page": 100, "page": page})
            comments = response.json()
            if not isinstance(comments, list):
                raise ValueError("serving comment inventory unavailable")
            for comment in comments:
                if (
                    isinstance(comment, dict)
                    and isinstance(comment.get("body"), str)
                    and comment["body"].startswith(marker)
                    and str((comment.get("performed_via_github_app") or {}).get("id")) == str(app_id)
                    and (comment.get("user") or {}).get("type") == "Bot"
                ):
                    if comment["body"] != body:
                        if (
                            type(comment.get("id")) is not int
                            or comment["id"] < 1
                            or hashlib.sha256(comment["body"].encode()).hexdigest() != previous_sha256
                        ):
                            raise HTTPException(409, "serving report comment identity differs")
                        comment = (await request("PATCH", f"/repos/{target['repo']}/issues/comments/{comment['id']}", json={"body": body})).json()
                    return receipt(comment)
            if "next" not in response.links:
                return receipt((await request("POST", issue_path + "/comments", json={"body": body})).json())
        raise ValueError("serving comment inventory exceeds bound")


async def deliver(binding, body, db, store, *, authorize, publisher=None):
    operation = await paid_operation(binding, body.operation_id)
    parameters = harness("identity").decode_payload(operation["request_payload"]).parameters
    run_id = parameters.get("product_run_id")
    if (
        operation["workspace_id"] != body.workspace_id
        or not isinstance(run_id, str)
        or not run_id
        or operation["plan_digest"] != body.sha256
        or not registered_aws_request(parameters)
    ):
        raise HTTPException(403, "serving report operation differs")

    async def current_source():
        authorize()
        return await original_source(db, store, binding, operation, run_id)

    target = await current_source()
    async with domain_connect(binding) as connection, connection.transaction():
        result = await connection.fetchrow(
            "SELECT * FROM controller_operation_reports WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3 FOR UPDATE",
            body.operation_id,
            binding.org_id,
            body.workspace_id,
        )
        if result is None or result["product_run_id"] != run_id or result["plan_digest"] != operation["plan_digest"]:
            raise HTTPException(403, "retained serving report differs")
        encoded = canonical(target)
        if result["delivery_target_json"] not in (None, encoded):
            raise HTTPException(403, "original serving destination changed")
        await connection.execute(
            "UPDATE controller_operation_reports SET delivery_target_json=$2 WHERE operation_id=$1",
            body.operation_id,
            encoded,
        )
        if result["delivery_pending_json"] is None:
            operation = await paid_operation(binding, body.operation_id)
            inference = await connection.fetchrow(
                "SELECT * FROM controller_serving_results WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3",
                body.operation_id,
                binding.org_id,
                body.workspace_id,
            )
            if inference is not None and (
                inference["product_run_id"] != run_id
                or inference["plan_digest"] != operation["plan_digest"]
                or hashlib.sha256(inference["content"].encode()).hexdigest() != inference["sha256"]
                or str(inference["deployment_id"]) != parameters.get("controller_deployment_id")
                or inference["allocation_id"] != parameters.get("allocation_id")
            ):
                raise HTTPException(403, "retained serving report differs")
            content = report_body(inference, operation)
            report_digest = hashlib.sha256(content.encode()).hexdigest()
            previous = json.loads(result["delivery_receipt_json"] or "{}")
            if previous.get("report_sha256") != report_digest:
                await connection.execute(
                    "UPDATE controller_operation_reports SET delivery_pending_json=$2 WHERE operation_id=$1",
                    body.operation_id,
                    canonical(
                        {
                            "body": content,
                            "sha256": report_digest,
                            "final": operation["state"] in {"succeeded", "failed", "cancelled"}
                            and not operation["cleanup_required"]
                            and (operation["state"] != "succeeded" or inference is not None),
                        }
                    ),
                )
    async with domain_connect(binding) as connection, connection.transaction():
        result = await connection.fetchrow("SELECT * FROM controller_operation_reports WHERE operation_id=$1 FOR UPDATE", body.operation_id)
        if result["delivery_target_json"] != encoded:
            raise HTTPException(403, "original serving destination changed")
        previous = json.loads(result["delivery_receipt_json"] or "{}")
        if result["delivery_pending_json"] is None:
            await connection.execute(
                "UPDATE controller_operation_reports SET delivery_after=now()+interval '30 seconds', delivery_error=NULL WHERE operation_id=$1",
                body.operation_id,
            )
            return previous
        pending = json.loads(result["delivery_pending_json"])

        async def reauthorize():
            if await current_source() != target:
                raise HTTPException(403, "original serving destination changed")

        receipt = await (publisher or IssuePublisher()).publish(
            binding.adp_org_id, target, pending["body"], authorize=reauthorize, previous_sha256=previous.get("report_sha256")
        )
        receipt = {
            **receipt,
            "operation_id": body.operation_id,
            "sha256": result["plan_digest"],
            "report_sha256": pending["sha256"],
            "final": pending["final"],
        }
        await connection.execute(
            "UPDATE controller_operation_reports SET delivery_receipt_json=$2, delivery_error=NULL, delivery_pending_json=NULL, "
            "delivery_after=now()+interval '30 seconds' WHERE operation_id=$1",
            body.operation_id,
            canonical(receipt),
        )
        return receipt
