"""Provision only the exact owner-reviewed reader through a guarded ADP session."""

import json

from botocore.exceptions import BotoCoreError, ClientError

from l5_services.adapters.devops.aws_access import AccessDenied
from l5_services.devops.resource_scope import managed_role_spec


def ensure_resource_role(iam, selection, space_arn):
    spec = managed_role_spec(selection, space_arn)
    if not selection.manage_role or selection.role_arn != spec["role_arn"]:
        raise AccessDenied("managed_resource_role_outside_binding")

    def read():
        try:
            return iam.get_role(RoleName=spec["role_name"])["Role"]
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "NoSuchEntity":
                return None
            raise

    try:
        role = read()
        if role is None:
            # A deterministic name prevents replacement roles on a lost response.
            # Never repeat a write within this invocation; read its exact result.
            try:
                iam.create_role(RoleName=spec["role_name"],
                                AssumeRolePolicyDocument=json.dumps(spec["trust"]), Tags=spec["tags"])
            except (ClientError, BotoCoreError):
                role = read()
                if role is None:
                    raise
            role = read()
        if (not role or role.get("Arn") != spec["role_arn"]
                or role.get("AssumeRolePolicyDocument") != spec["trust"]
                or role.get("PermissionsBoundary")
                or sorted(role.get("Tags", []), key=lambda tag: tag["Key"]) != spec["tags"]):
            raise AccessDenied("managed_resource_role_conflict")
        attached = iam.list_attached_role_policies(RoleName=spec["role_name"])
        policies = iam.list_role_policies(RoleName=spec["role_name"])
        if (attached.get("IsTruncated") or attached.get("AttachedPolicies")
                or policies.get("IsTruncated")
                or any(name != spec["policy_name"] for name in policies.get("PolicyNames", []))):
            raise AccessDenied("managed_resource_role_conflict")
        write_error = None
        if spec["policy_name"] not in policies.get("PolicyNames", []):
            try:
                iam.put_role_policy(RoleName=spec["role_name"], PolicyName=spec["policy_name"],
                                    PolicyDocument=json.dumps(spec["policy"]))
            except (ClientError, BotoCoreError) as error:
                # Read-only reconciliation below; do not overwrite or repair drift.
                write_error = error
        try:
            observed = iam.get_role_policy(RoleName=spec["role_name"], PolicyName=spec["policy_name"])
        except (ClientError, BotoCoreError):
            if write_error is not None:
                raise write_error
            raise
        if observed.get("PolicyDocument") != spec["policy"]:
            raise AccessDenied("managed_resource_role_conflict")
    except (ClientError, BotoCoreError) as error:
        # Preserve the API code for actionable prerequisite/reconciliation work.
        code = error.response.get("Error", {}).get("Code", "unavailable") if isinstance(error, ClientError) else "unavailable"
        raise AccessDenied("managed_resource_role_" + code) from error
    return {"role_arn": spec["role_arn"], "policy_name": spec["policy_name"], "scope": spec["tags"][0]["Value"]}
