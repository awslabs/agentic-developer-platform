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

    def boundary_policy():
        # This policy is installed by the infrastructure owner, never the Task.
        metadata = iam.get_policy(PolicyArn=spec["policy_arn"])["Policy"]
        if metadata.get("Arn") != spec["policy_arn"]:
            raise AccessDenied("managed_resource_boundary_conflict")
        version = metadata["DefaultVersionId"]
        document = iam.get_policy_version(PolicyArn=spec["policy_arn"], VersionId=version)["PolicyVersion"]["Document"]
        if document != spec["policy"]:
            raise AccessDenied("managed_resource_boundary_conflict")
        return version

    def check_role(role):
        if (not role or role.get("Arn") != spec["role_arn"]
                or role.get("AssumeRolePolicyDocument") != spec["trust"]
                or role.get("PermissionsBoundary") != {
                    "PermissionsBoundaryType": "Policy", "PermissionsBoundaryArn": spec["permissions_boundary_arn"]}
                or sorted(role.get("Tags", []), key=lambda tag: tag["Key"]) != spec["tags"]):
            raise AccessDenied("managed_resource_role_conflict")

    expected_attachment = [{"PolicyName": spec["policy_name"], "PolicyArn": spec["policy_arn"]}]

    def attachments():
        attached = iam.list_attached_role_policies(RoleName=spec["role_name"])
        inline = iam.list_role_policies(RoleName=spec["role_name"])
        if (attached.get("IsTruncated") or inline.get("IsTruncated") or inline.get("PolicyNames")
                or attached.get("AttachedPolicies") not in ([], expected_attachment)):
            raise AccessDenied("managed_resource_role_conflict")
        return attached["AttachedPolicies"]

    try:
        version = boundary_policy()
        role = read()
        if role is None:
            # A deterministic name prevents replacement roles on a lost response.
            # Never repeat a write within this invocation; read its exact result.
            try:
                iam.create_role(RoleName=spec["role_name"],
                                AssumeRolePolicyDocument=json.dumps(spec["trust"]), Tags=spec["tags"],
                                PermissionsBoundary=spec["permissions_boundary_arn"])
            except (ClientError, BotoCoreError):
                role = read()
                if role is None:
                    raise
            role = read()
        check_role(role)
        write_error = None
        if not attachments():
            try:
                iam.attach_role_policy(RoleName=spec["role_name"], PolicyArn=spec["policy_arn"])
            except (ClientError, BotoCoreError) as error:
                # Read-only reconciliation below; do not overwrite or repair drift.
                write_error = error
        try:
            observed = attachments()
        except (ClientError, BotoCoreError):
            if write_error is not None:
                raise write_error
            raise
        if observed != expected_attachment:
            if write_error is not None:
                raise write_error
            raise AccessDenied("managed_resource_role_conflict")
        check_role(read())
        if boundary_policy() != version:
            raise AccessDenied("managed_resource_boundary_conflict")
    except (ClientError, BotoCoreError) as error:
        # Preserve the API code for actionable prerequisite/reconciliation work.
        code = error.response.get("Error", {}).get("Code", "unavailable") if isinstance(error, ClientError) else "unavailable"
        raise AccessDenied("managed_resource_role_" + code) from error
    return {"role_arn": spec["role_arn"], "policy_arn": spec["policy_arn"],
            "permissions_boundary_arn": spec["permissions_boundary_arn"], "policy_version": version,
            "scope": spec["tags"][0]["Value"]}
