"""Explicit resource scope for a single DevOps binding verification."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass


class ScopeError(ValueError):
    """The effective role scope cannot be proved against this selection."""


def evaluate_role_scope(iam, role_arn: str, space_arn: str, host_account: str,
                        allowed_actions: dict[str, set[str]], *, inline_only=False, conditions=None,
                        managed_spec=None) -> dict:
    """Inspect every identity grant; an additional allow cannot hide behind a scoped grant."""
    role_name = role_arn.rsplit("/", 1)[-1]
    role = iam.get_role(RoleName=role_name).get("Role") or {}
    if role.get("Arn") != role_arn:
        raise ScopeError("resource_role_mismatch")
    trust = role.get("AssumeRolePolicyDocument") or {}
    statements = trust.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    expected_condition = {"StringEquals": {"aws:SourceAccount": host_account},
                          "ArnEquals": {"aws:SourceArn": space_arn}}
    if not statements or any(
        not isinstance(statement, dict) or statement.get("Effect") != "Allow"
        or statement.get("Action") not in ("sts:AssumeRole", ["sts:AssumeRole"])
        or statement.get("Principal") != {"Service": "aidevops.amazonaws.com"}
        or statement.get("Condition") != expected_condition
        for statement in statements
    ):
        raise ScopeError("resource_role_trust_outside_selected_space")

    def pages(method, field):
        marker = None
        visited = set()
        while True:
            response = method(RoleName=role_name, **({"Marker": marker} if marker else {}))
            yield from response.get(field) or []
            if not response.get("IsTruncated"):
                return
            marker = response.get("Marker")
            if not marker or marker in visited or len(visited) >= 20:
                raise ScopeError("role_policy_discovery_incomplete")
            visited.add(marker)

    documents = {}

    def policy_document(policy_arn):
        if policy_arn in documents:
            return documents[policy_arn]
        version = iam.get_policy(PolicyArn=policy_arn)["Policy"]["DefaultVersionId"]
        document = iam.get_policy_version(PolicyArn=policy_arn, VersionId=version)["PolicyVersion"]["Document"]
        documents[policy_arn] = {"arn": policy_arn, "version_id": version, "document": document}
        return documents[policy_arn]

    attached = list(pages(iam.list_attached_role_policies, "AttachedPolicies"))
    if managed_spec and (
        role_arn != managed_spec["role_arn"]
        or sorted(role.get("Tags", []), key=lambda tag: tag["Key"]) != managed_spec["tags"]
        or role.get("PermissionsBoundary") != {
            "PermissionsBoundaryType": "Policy", "PermissionsBoundaryArn": managed_spec["policy_arn"]}
        or attached != [{"PolicyName": managed_spec["policy_name"], "PolicyArn": managed_spec["policy_arn"]}]
    ):
        raise ScopeError("managed_resource_boundary_mismatch")
    if inline_only and not managed_spec and (attached or role.get("PermissionsBoundary")):
        raise ScopeError("resource_role_requires_inline_policy")
    managed = sorted((policy_document(policy["PolicyArn"])
                      for policy in attached),
                     key=lambda item: item["arn"])
    inline = [{"name": name, "document": iam.get_role_policy(
        RoleName=role_name, PolicyName=name)["PolicyDocument"]}
        for name in sorted(pages(iam.list_role_policies, "PolicyNames"))]
    if managed_spec and (inline or managed[0]["document"] != managed_spec["policy"]):
        raise ScopeError("managed_resource_policy_mismatch")
    policies = [item["document"] for item in [*managed, *inline]]
    if not policies:
        raise ScopeError("role_permissions_unknown")
    boundary = role.get("PermissionsBoundary")
    boundary_snapshot = policy_document(boundary["PermissionsBoundaryArn"]) if boundary else None
    boundary_policy = boundary_snapshot["document"] if boundary_snapshot else None
    granted = set()
    boundary_granted = set()
    for policy, is_boundary in [*((item, False) for item in policies),
                                *([(boundary_policy, True)] if boundary_policy else [])]:
        if not isinstance(policy, dict) or "Statement" not in policy:
            raise ScopeError("role_permissions_unknown")
        statements = policy["Statement"]
        if isinstance(statements, dict):
            statements = [statements]
        if not isinstance(statements, list) or not statements:
            raise ScopeError("role_permissions_unknown")
        for statement in statements:
            if statement.get("Effect") == "Deny":
                raise ScopeError("role_permission_deny_requires_review")
            if statement.get("Effect") != "Allow" or "NotAction" in statement or "NotResource" in statement:
                raise ScopeError("role_permissions_unknown")
            actions = statement.get("Action")
            resources = statement.get("Resource")
            actions = [actions] if isinstance(actions, str) else actions
            resources = [resources] if isinstance(resources, str) else resources
            if not isinstance(actions, list) or not actions:
                raise ScopeError("role_permissions_unknown")
            for action in actions:
                if action not in allowed_actions:
                    raise ScopeError("unselected_policy_action")
                if statement.get("Condition", {}) != (conditions or {}).get(action, {}):
                    raise ScopeError("role_permission_condition_requires_review")
                if not isinstance(resources, list) or not resources or any(
                    resource not in allowed_actions[action] for resource in resources
                ):
                    raise ScopeError("unselected_policy_resource")
                if is_boundary:
                    boundary_granted.add(action)
                else:
                    granted.add(action)
    if not granted.issuperset(allowed_actions):
        raise ScopeError("missing_selected_permission")
    if boundary_policy and not boundary_granted.issuperset(allowed_actions):
        raise ScopeError("permission_boundary_excludes_selection")
    for action, resources in allowed_actions.items():
        for resource in resources:
            result = iam.simulate_principal_policy(PolicySourceArn=role_arn, ActionNames=[action],
                                                   ResourceArns=[resource], **({"ContextEntries": [{
                                                       "ContextKeyName": "aws:RequestedRegion", "ContextKeyType": "string",
                                                       "ContextKeyValues": [conditions[action]["StringEquals"]["aws:RequestedRegion"]],
                                                   }]} if (conditions or {}).get(action) else {}))
            evaluations = result.get("EvaluationResults") or []
            if len(evaluations) != 1 or evaluations[0].get("EvalDecision") != "allowed":
                raise ScopeError("effective_permission_not_allowed")
    snapshot = {"version": 1, "role_arn": role_arn, "trust_document": trust,
                "managed_policies": managed, "inline_policies": inline,
                "permissions_boundary": boundary_snapshot,
                "selected_resources": {action: sorted(resources)
                                       for action, resources in sorted(allowed_actions.items())}}
    if conditions:
        snapshot["selected_conditions"] = conditions
    return {"trust": "selected_space", "policy_documents": len(policies) + bool(boundary_policy),
            "selected_actions": sorted(granted), "policy_snapshot": snapshot,
            "policy_sha256": policy_digest(snapshot)}


def policy_digest(document: dict) -> str:
    """Content address an exact provider policy observation, without aliases."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class ResourceSelection:
    account_id: str
    region: str
    role_arn: str
    setup_role_arn: str
    connection_ref: dict
    workload_kind: str
    cluster_name: str | None = None
    namespace: str | None = None
    resource_arn: str | None = None
    telemetry_arn: str | None = None
    manage_role: bool = False
    diagnostic_access: bool = False
    replace_association: dict | None = None

    def document(self):
        """Keep historical selections byte-compatible when provisioning is absent."""
        result = asdict(self)
        if not self.manage_role:
            result.pop("manage_role")
        if not self.diagnostic_access:
            result.pop("diagnostic_access")
        if self.replace_association is None:
            result.pop("replace_association")
        return result

    def allowed_actions(self):
        additional = {"cloudtrail:LookupEvents": {"*"}} if self.diagnostic_access else {}
        if self.workload_kind == "ecs":
            return {**additional, "ecs:DescribeServices": {self.resource_arn},
                    "ecs:DescribeClusters": {self.cluster_arn},
                    "logs:FilterLogEvents": {self.telemetry_arn}}
        if self.workload_kind == "lambda":
            return {**additional,
                    **({"lambda:GetFunctionEventInvokeConfig": {self.resource_arn}} if self.diagnostic_access else {}),
                    "lambda:GetFunction": {self.resource_arn},
                    "logs:FilterLogEvents": {self.telemetry_arn}}
        return {"eks:DescribeCluster": {
            f"arn:aws:eks:{self.region}:{self.account_id}:cluster/{self.cluster_name}"}}

    def conditions(self):
        return {"cloudtrail:LookupEvents": {"StringEquals": {"aws:RequestedRegion": self.region}}} if self.diagnostic_access else {}

    def policy_statements(self):
        return [{"Effect": "Allow", "Action": action, "Resource": sorted(resources),
                 **({"Condition": self.conditions()[action]} if action in self.conditions() else {})}
                for action, resources in sorted(self.allowed_actions().items())]

    @property
    def cluster_arn(self):
        return f"arn:aws:ecs:{self.region}:{self.account_id}:cluster/{self.cluster_name}"

    def fingerprint(self) -> str:
        if type(self.diagnostic_access) is not bool or (self.diagnostic_access and self.workload_kind not in {"ecs", "lambda"}):
            raise ValueError("unsupported diagnostic access selection")
        if type(self.manage_role) is not bool or (self.manage_role and self.workload_kind not in {"ecs", "lambda"}):
            raise ValueError("unsupported managed resource role selection")
        if not (isinstance(self.account_id, str) and self.account_id.isascii()
                and self.account_id.isdigit() and len(self.account_id) == 12):
            raise ValueError("selected resource account is invalid")
        if not isinstance(self.region, str) or not self.region:
            raise ValueError("selected resource Region is required")
        if not isinstance(self.role_arn, str) or not re.fullmatch(
            rf"arn:aws:iam::{self.account_id}:role/[A-Za-z0-9+=,.@_/-]+", self.role_arn
        ):
            raise ValueError("selected resource role belongs to another account")
        if (not isinstance(self.setup_role_arn, str)
                or not re.fullmatch(rf"arn:aws:iam::{self.account_id}:role/[A-Za-z0-9+=,.@_/-]+", self.setup_role_arn)
                or self.setup_role_arn == self.role_arn):
            raise ValueError("setup and resource roles must be distinct in the selected account")
        if not isinstance(self.connection_ref, dict) or set(self.connection_ref) != {
            "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"
        } or any(not isinstance(value, str) or not value for value in self.connection_ref.values()):
            raise ValueError("selected connection must be a pinned broker reference")
        if self.workload_kind == "eks":
            if (not isinstance(self.cluster_name, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", self.cluster_name)
                    or not isinstance(self.namespace, str) or len(self.namespace) > 63
                    or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", self.namespace)
                    or self.resource_arn or self.telemetry_arn):
                raise ValueError("EKS verification requires a selected cluster and namespace")
        elif self.workload_kind == "ecs":
            if (not isinstance(self.cluster_name, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", self.cluster_name)
                    or self.namespace is not None
                    or not isinstance(self.resource_arn, str)
                    or not re.fullmatch(rf"arn:aws:ecs:{re.escape(self.region)}:{self.account_id}:service/{re.escape(self.cluster_name)}/[A-Za-z0-9_-]{{1,255}}", self.resource_arn)
                    or not isinstance(self.telemetry_arn, str)
                    or not re.fullmatch(rf"arn:aws:logs:{re.escape(self.region)}:{self.account_id}:log-group:[.\-_/#A-Za-z0-9]+:\*", self.telemetry_arn)):
                raise ValueError("ECS requires one selected service, cluster and log group")
        elif self.workload_kind == "lambda":
            function_prefix = f"arn:aws:lambda:{self.region}:{self.account_id}:function:"
            log_prefix = f"arn:aws:logs:{self.region}:{self.account_id}:log-group:"
            if (self.cluster_name is not None or self.namespace is not None
                    or not isinstance(self.resource_arn, str) or not self.resource_arn.startswith(function_prefix)
                    or not self.resource_arn[len(function_prefix):].isascii()
                    or not self.resource_arn[len(function_prefix):].replace("-", "").replace("_", "").isalnum()
                    or not isinstance(self.telemetry_arn, str) or not self.telemetry_arn.startswith(log_prefix)
                    or not self.telemetry_arn.endswith(":*") or "*" in self.telemetry_arn[:-2]
                    or not self.telemetry_arn[len(log_prefix):-2]):
                raise ValueError("Lambda requires a selected function and log group without Kubernetes fields")
        else:
            raise ValueError("unsupported DevOps workload kind")
        if self.replace_association is not None:
            prior = self.replace_association
            if (not self.manage_role or not isinstance(prior, dict) or set(prior) != {"association_id", "role_arn"}
                    or not isinstance(prior["association_id"], str) or not re.fullmatch(r"[A-Za-z0-9-]{1,255}", prior["association_id"])
                    or not isinstance(prior["role_arn"], str)
                    or not re.fullmatch(rf"arn:aws:iam::{self.account_id}:role/[A-Za-z0-9+=,.@_/-]+", prior["role_arn"])
                    or prior["role_arn"] in {self.role_arn, self.setup_role_arn}):
                raise ValueError("invalid previous resource association")
        return hashlib.sha256(json.dumps(self.document(), sort_keys=True).encode()).hexdigest()


def managed_role_spec(selection, space_arn):
    """Deterministic, workload-specific IAM intent bound to the native space."""
    selected = selection.document()
    selected.pop("role_arn")
    selected.pop("manage_role", None)
    selected.pop("replace_association", None)
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": "sts:AssumeRole",
        "Principal": {"Service": "aidevops.amazonaws.com"},
        "Condition": {"StringEquals": {"aws:SourceAccount": selection.account_id},
                      "ArnEquals": {"aws:SourceArn": space_arn}}}]}
    policy = {"Version": "2012-10-17", "Statement": selection.policy_statements()}
    # A permissions change invalidates the old role selection and its consent.
    digest = policy_digest({"space_arn": space_arn, "selection": selected, "trust": trust, "policy": policy,
                            "provisioning": "immutable-boundary-v1"})
    role_name = f"adp-devops-reader-{digest[:32]}"
    policy_name = f"{role_name}-reads"
    policy_arn = f"arn:aws:iam::{selection.account_id}:policy/adp/l5/{policy_name}"
    return {"role_name": role_name,
            "role_arn": f"arn:aws:iam::{selection.account_id}:role/{role_name}",
            "tags": [{"Key": "adp:scope", "Value": digest}],
            "trust": trust,
            "policy_name": policy_name,
            "policy_arn": policy_arn,
            "permissions_boundary_arn": policy_arn,
            "policy": policy}
