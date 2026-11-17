"""Product-owner workload selection using the configured AWS connection."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from l5_services.devops.resource_scope import ResourceSelection, managed_role_spec
from starlette.concurrency import run_in_threadpool

from src.auth.l5_devops_resource_scope import current_resource_environment, resource_selection_valid
from src.internal.l5_devops_policy import space_arn
from src.l5_backend_devops import DevopsService
from src.shared.models.vault import UserCredential


async def target(backend, product_id, project_id, binding_id):
    service = DevopsService(backend)
    configuration, version = await service.current(product_id, project_id)
    if (
        version.settings.get("enabled")
        or version.settings.get("capabilities") != ["investigation"]
        or not await current_resource_environment(backend.db, tenant_id=configuration.tenant_id, project_id=project_id, settings=version.settings)
    ):
        raise HTTPException(409, detail={"code": "disabled_draft_and_current_environment_required"})
    binding = await service.binding(configuration, version, binding_id, allow_blocked=True)
    return service, configuration, version, binding


async def prepare(backend, product_id, project_id, binding_id, body, if_match):
    _, configuration, version, binding = await target(backend, product_id, project_id, binding_id)
    if if_match != f'"{version.hash}"':
        raise HTTPException(412, detail={"code": "stale_revision"})
    identity = binding.provider_identity
    try:
        if not body["manage_role"] and not body.get("role_arn"):
            raise ValueError("existing resource role is required")
        resource = body["resource_arn"]
        selection = ResourceSelection(
            **identity,
            setup_role_arn=identity["role_arn"],
            connection_ref={**binding.connection_ref, "record_type": "credential"},
            workload_kind=body["workload_kind"],
            resource_arn=resource,
            telemetry_arn=body["telemetry_arn"],
            cluster_name=resource.split("/")[1] if body["workload_kind"] == "ecs" else None,
            manage_role=body["manage_role"],
        )
        selection = replace(selection, role_arn=body.get("role_arn") or f"arn:aws:iam::{identity['account_id']}:role/placeholder-reader")
        selection.fingerprint()
        spec = managed_role_spec(selection, space_arn(binding)) if selection.manage_role else None
        if spec:
            if body.get("role_arn"):
                raise ValueError("managed role name is derived from the selection")
            selection = replace(selection, role_arn=spec["role_arn"])
        credential = await backend.db.get(UserCredential, binding.connection_ref["record_id"])
        canonical = resource_selection_valid(selection.document(), binding, configuration, version, credential, generation=binding.generation + 1)
    except (ValueError, TypeError, IndexError):
        raise HTTPException(422, detail={"code": "resource_selection_outside_binding"}) from None
    return {
        "resource_selection": canonical,
        "managed_role": spec,
        "installation_inputs": (
            {
                "aws_account_id": selection.account_id,
                "aws_region": selection.region,
                "connection_role_name": selection.setup_role_arn.rsplit("/", 1)[-1],
                "reader_scope": spec["tags"][0]["Value"],
            }
            if spec
            else None
        ),
    }


async def discover(backend, product_id, project_id, binding_id):
    service, configuration, version, binding = await target(backend, product_id, project_id, binding_id)
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    provider = await service.selected_provider(
        binding,
        session_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "tag:GetResources",
                        "Resource": "*",
                        "Condition": {
                            "DateLessThan": {"aws:CurrentTime": expiry.isoformat()},
                            "StringEquals": {"aws:RequestedRegion": binding.provider_identity["region"]},
                        },
                    }
                ],
            }
        ),
    )

    def read():
        client = provider.client("resourcegroupstaggingapi", config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 0}))
        items, token, visited = [], None, set()
        for _ in range(20):
            page = client.get_resources(
                TagFilters=[{"Key": "Product", "Values": [product_id]}],
                ResourceTypeFilters=["ecs:service", "lambda:function", "logs:log-group"],
                ResourcesPerPage=100,
                **({"PaginationToken": token} if token else {}),
            )
            for item in page.get("ResourceTagMappingList", []):
                tags = {tag["Key"]: tag["Value"] for tag in item.get("Tags", [])}
                arn = item.get("ResourceARN", "")
                parts = arn.split(":", 5)
                if (
                    tags.get("Product") == product_id
                    and len(parts) == 6
                    and parts[0:2] == ["arn", "aws"]
                    and parts[3:5] == [binding.provider_identity["region"], binding.provider_identity["account_id"]]
                ):
                    items.append({"arn": arn, "kind": parts[2], "label": tags.get("Workload") or arn})
            token = page.get("PaginationToken")
            if not token:
                return items
            if token in visited:
                break
            visited.add(token)
        raise HTTPException(409, detail={"code": "workload_discovery_incomplete"})

    try:
        items = await run_in_threadpool(read)
    except (ClientError, BotoCoreError) as error:
        code = error.response.get("Error", {}).get("Code", "unavailable") if isinstance(error, ClientError) else "unavailable"
        raise HTTPException(409, detail={"code": "workload_discovery_unavailable", "provider_code": code}) from error
    _, latest = await service.current(product_id, project_id)
    if latest.hash != version.hash:
        raise HTTPException(409, detail={"code": "stale_revision"})
    return {"binding_id": binding_id, "configuration_hash": version.hash, "items": items}
