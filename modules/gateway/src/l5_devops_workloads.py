"""Product-owner workload selection using the configured AWS connection."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from l5_services.devops.resource_scope import ResourceSelection, managed_role_spec
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.auth.l5_devops_resource_scope import current_resource_environment, previous_resource_association, resource_selection_valid
from src.internal.l5_devops_policy import space_arn
from src.l5_backend_devops import DevopsService
from src.shared.models.vault import UserCredential


async def profile_targets(backend, profile, options):
    """Project existing, authorized Product environment evidence into setup choices."""
    from src.products.models import ProductSourceBinding
    from src.products.source_routes import allowed_source_ref, binding_view

    scope = SimpleNamespace(tenant_id=profile["tenant_id"], project_id=profile["project_id"], sources=options["sources"], execution_scope=None)
    bindings = await backend.db.scalars(
        select(ProductSourceBinding).where(
            ProductSourceBinding.tenant_id == scope.tenant_id,
            ProductSourceBinding.project_id == scope.project_id,
            ProductSourceBinding.provider == "aws",
            ProductSourceBinding.kind == "environment",
            ProductSourceBinding.status == "healthy",
            ProductSourceBinding.unlinked_at.is_(None),
        )
    )
    targets = []
    for binding in bindings:
        environment = allowed_source_ref(scope, binding)
        connection = next(
            (
                ref
                for ref in options["connections"]
                if ref["record_id"] == binding.credential_id and ref["record_revision"] == (environment or {}).get("record_revision")
            ),
            None,
        )
        observed = binding_view(binding, True)
        verified = observed.get("verified_environment") or {}
        if (
            not environment
            or not connection
            or observed["status"] != "healthy"
            or verified.get("account_id") != binding.namespace
            or binding.native_id not in verified.get("regions", [])
            or verified.get("source_revision") != environment["record_revision"]
        ):
            continue
        target = {
            "account_id": binding.namespace,
            "region": binding.native_id,
            "label": (binding.desired.get("environment") or {}).get("name") or binding.native_id,
            "connection_ref": connection,
            "environment_ref": environment,
        }
        if target not in targets:
            targets.append(target)
    return sorted(targets, key=lambda item: (item["account_id"], item["region"], item["connection_ref"]["record_id"]))


def suggested_workload(items):
    """Suggest only an unambiguous Product workload with explicitly matching tags."""
    workloads = [item for item in items if item["kind"] in {"ecs", "lambda"}]
    if len(workloads) != 1 or not workloads[0].get("workload"):
        return None
    workload = workloads[0]
    logs = [item for item in items if item["kind"] == "logs" and item.get("workload") == workload["workload"]]
    if len(logs) != 1:
        return None
    arn = logs[0]["arn"]
    return {
        "workload_kind": workload["kind"],
        "resource_arn": workload["arn"],
        "telemetry_arn": arn if arn.endswith(":*") else f"{arn}:*",
        "manage_role": True,
    }


async def target(backend, product_id, project_id, binding_id, *, require_disabled=True):
    service = DevopsService(backend)
    configuration, version = await service.current(product_id, project_id)
    if (
        (require_disabled and version.settings.get("enabled"))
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
            diagnostic_access=body.get("diagnostic_access", False),
        )
        selection = replace(selection, role_arn=body.get("role_arn") or f"arn:aws:iam::{identity['account_id']}:role/placeholder-reader")
        selection.fingerprint()
        spec = managed_role_spec(selection, space_arn(binding)) if selection.manage_role else None
        if spec:
            if body.get("role_arn"):
                raise ValueError("managed role name is derived from the selection")
            selection = replace(selection, role_arn=spec["role_arn"])
            prior = previous_resource_association(binding)
            if prior and prior["role_arn"] != selection.role_arn:
                selection = replace(selection, replace_association=prior)
                selection.fingerprint()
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
                "workload": {
                    "kind": selection.workload_kind,
                    "resource_arn": selection.resource_arn,
                    "telemetry_arn": selection.telemetry_arn,
                    "native_space_id": binding.native_resource_ref["record_id"],
                    "diagnostic_access": selection.diagnostic_access,
                    "replace_association": selection.replace_association is not None,
                    "replacement_association_id": (selection.replace_association or {}).get("association_id"),
                },
            }
            if spec
            else None
        ),
    }


async def discover(backend, product_id, project_id, binding_id):
    # Discovery is read-only and also supports preparing changes to active setup.
    # prepare() still requires a disabled configuration before changing selection.
    service, configuration, version, binding = await target(backend, product_id, project_id, binding_id, require_disabled=False)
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
                    entry = {"arn": arn, "kind": parts[2], "label": tags.get("Workload") or arn}
                    if tags.get("Workload"):
                        entry["workload"] = tags["Workload"]
                    if entry not in items:
                        items.append(entry)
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
    return {"binding_id": binding_id, "configuration_hash": version.hash, "items": items, "suggested_selection": suggested_workload(items)}
