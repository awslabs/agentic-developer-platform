"""Recheck unchanged workload access without rewriting its content-addressed proof.

The original receipt remains immutable. Only real read-only AWS verification of
that exact role, workload, logs and association can make an expired proof usable
in this database session. No association or IAM write is permitted by this session.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from l5_services.adapters.devops.aws_access import AccessDenied, AWSAccessAdapter
from l5_services.devops.access_policy import ResourceReadback
from l5_services.devops.resource_scope import ResourceSelection, policy_digest
from l5_services.models.configuration import Configuration, ConfigurationVersion

from src.l5_backend_devops import DevopsService
from src.l5_setup_task_scope import SetupReadOwner


async def revalidate(db, binding, receipt, owner_id):
    observed = receipt.resource_observation or {}
    snapshot = policy_digest(observed)
    cache = db.info.setdefault("devops_resource_revalidation", {})
    configuration = await db.get(Configuration, (binding.tenant_id, binding.configuration_id), populate_existing=True)
    if configuration is None:
        raise HTTPException(404, detail={"code": "not_found"})
    version = await db.get(ConfigurationVersion, (binding.tenant_id, binding.configuration_id, configuration.current_revision))
    if version is None or configuration.owner_id != owner_id or configuration.handoff_state != "linked":
        raise HTTPException(403, detail={"code": "resource_readback_owner_changed"})
    selected_hash = version.hash
    key = (binding.tenant_id, binding.binding_id, binding.generation, snapshot, owner_id, selected_hash)
    if key in cache and cache[key].valid_until > datetime.now(UTC):
        return cache[key]

    class ReadService(DevopsService):
        async def current(self, product_id, project_id):
            current = await db.get(Configuration, (binding.tenant_id, binding.configuration_id), populate_existing=True)
            if current is None:
                raise HTTPException(404, detail={"code": "not_found"})
            latest = await db.get(
                ConfigurationVersion, (binding.tenant_id, current.configuration_id, current.current_revision), populate_existing=True
            )
            if (
                latest is None
                or current.owner_id != owner_id
                or current.handoff_state != "linked"
                or latest.hash != selected_hash
                or (current.product_id, current.project_id) != (product_id, project_id)
            ):
                raise HTTPException(409, detail={"code": "resource_readback_configuration_changed"})
            return current, latest

    service = ReadService(SimpleNamespace(db=db, actor=SetupReadOwner(binding.tenant_id, owner_id), admission_key=None))
    resource = ResourceSelection(**observed["resource_selection"])
    space_id = binding.native_resource_ref["record_id"]
    space_arn = f"arn:aws:aidevops:{resource.region}:{binding.provider_identity['account_id']}:agentspace/{space_id}"
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    statements = [
        {"Effect": "Allow", "Action": actions, "Resource": resource_arn}
        for actions, resource_arn in [
            (
                ["iam:GetRole", "iam:ListRolePolicies", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:SimulatePrincipalPolicy"],
                resource.role_arn,
            ),
            (["aidevops:ListAssociations"], space_arn),
            (
                ["aidevops:GetAssociation"],
                [space_arn, f"{space_arn}/association/{observed['association_id']}"],
            ),
            *[(action, sorted(resources)) for action, resources in resource.allowed_actions().items()],
        ]
    ]
    for statement in statements:
        if isinstance(statement["Action"], str):
            condition = resource.conditions().get(statement["Action"], {})
            if condition:
                statement["Condition"] = condition
    policies = observed.get("effective_scope", {}).get("policy_snapshot", {})
    pinned_policies = [p["arn"] for p in policies.get("managed_policies", [])]
    if policies.get("permissions_boundary"):
        pinned_policies.append(policies["permissions_boundary"]["arn"])
    if pinned_policies:
        statements.append(
            {
                "Effect": "Allow",
                "Action": ["iam:GetPolicy", "iam:GetPolicyVersion"],
                "Resource": sorted(set(pinned_policies)),
            }
        )
    # Every allow has the same expiry. A common deny retains that strict bound
    # without repeating it alongside each read and exceeding STS's 2,048 limit.
    statements.append(
        {"Effect": "Deny", "Action": "*", "Resource": "*", "Condition": {"DateGreaterThanEquals": {"aws:CurrentTime": expiry.isoformat()}}}
    )
    provider = await service.selected_provider(
        binding, session_policy=json.dumps({"Version": "2012-10-17", "Statement": statements}, separators=(",", ":"))
    )
    try:
        fresh = await AWSAccessAdapter(None).verify_session(
            resource,
            session=provider,
            expiry=expiry,
            host_account=binding.provider_identity["account_id"],
            space_arn=space_arn,
            host_client=provider.client("devops-agent"),
            space_id=space_id,
            reconcile_only=True,
            inline_only=not pinned_policies,
        )
    except AccessDenied as error:
        raise HTTPException(409, detail={"code": "resource_revalidation_failed", "reason": str(error)}) from None
    if any(
        fresh.get(field) != observed.get(field)
        for field in (
            "effective_scope",
            "scope_fingerprint",
            "association_readback",
            "association_id",
            "association_status",
            "resource_arn",
            "telemetry_arn",
            "account_id",
            "region",
            "role_arn",
        )
    ):
        raise HTTPException(409, detail={"code": "resource_readback_changed"})
    await service.current(binding.product_id, binding.project_id)
    cache[key] = ResourceReadback(snapshot, binding.binding_id, binding.generation, datetime.now(UTC), expiry)
    return cache[key]
