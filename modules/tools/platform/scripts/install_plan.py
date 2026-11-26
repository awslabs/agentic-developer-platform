"""Bounded owner first-install plans; the protected release validator is separate.

Only the installer generates the variables/bindings passed here. Gateway IDs come
from the original state and AWS readback, never from customer configuration.
"""

from __future__ import annotations

import json
import re

from release_plan import Refused, compact, require, unknown

GATEWAY = "aws_bedrockagentcore_gateway.tools"
POLICY = "aws_bedrockagentcore_resource_policy.gateway"
TARGETS = {f'aws_bedrockagentcore_gateway_target.tools["{name}"]': name
           for name in ("websearch", "browser", "code-interpreter")}
BOOTSTRAP = {
    "aws_ecr_repository.facade", "aws_dynamodb_table.executions", "aws_kms_key.gateway",
    "aws_kms_key.assertion[0]", "aws_kms_key.reconciler[0]", "aws_kms_alias.gateway",
    "aws_ssm_parameter.reconciler_signing_key[0]", "aws_iam_role.gateway",
    "aws_iam_role_policy.gateway_kms", "aws_iam_role_policy.gateway_targets[0]",
    "aws_iam_role_policy.gateway_interceptor[0]", "aws_iam_role_policy.reconciler_provider[0]",
    "aws_iam_role_policy.facade[0]", "aws_iam_role.facade_build[0]",
    "aws_iam_role_policy.facade_build[0]", "aws_codebuild_project.facade_build[0]",
    "aws_cloudwatch_log_group.facade_build[0]", "aws_iam_role.interceptor[0]",
    "aws_iam_role_policy.interceptor[0]", "aws_cloudwatch_log_group.interceptor[0]",
    "aws_lambda_function.interceptor[0]", "aws_iam_role.shared_build[0]",
    "aws_iam_role_policy.shared_build[0]", "aws_codebuild_project.shared_build[0]",
    "aws_cloudwatch_log_group.shared_build[0]",
}
SHARED = {
    f"{kind}.{name}[0]" for kind, names in {
        "aws_dynamodb_table": ("operations", "browser"),
        "aws_cloudwatch_log_group": ("service",),
        "aws_iam_role": ("service", "browser_service", "websearch_gateway"),
        "aws_iam_role_policy": ("service", "browser_service", "websearch_gateway", "websearch_connector"),
        "aws_lambda_function": ("service",),
        "aws_cloudwatch_event_rule": ("interpreter_cleanup",),
        "aws_cloudwatch_event_target": ("interpreter_cleanup",),
        "aws_lambda_permission": ("interpreter_cleanup",),
        "aws_sqs_queue": ("browser", "browser_dlq"),
        "kubernetes_service_account": ("browser",),
        "kubernetes_deployment": ("browser",),
        "kubernetes_network_policy": ("browser",),
        "aws_bedrockagentcore_gateway": ("websearch",),
        "aws_bedrockagentcore_gateway_target": ("websearch", "webanswer"),
    }.items() for name in names
}
GATEWAY_COMPUTED = {
    "id", "gateway_id", "gateway_arn", "gateway_url", "status", "status_reasons",
    "created_at", "updated_at", "workload_identity_details",
}
TARGET_COMPUTED = {"id", "target_id", "status", "status_reasons", "created_at", "updated_at"}


def known_except(change, allowed):
    require(not any(unknown(value) for name, value in change.get("after_unknown", {}).items()
                    if name not in allowed), "unexpected unknown first-install authority")


def invocation_policy(variables, gateway_arn):
    account, env = variables["aws_account_id"], variables["environment"]
    facade = variables["tools_facade_role_arn"]
    verifier = [variables.get("gateway_primary_verifier_role_arn") or f"arn:aws:iam::{account}:role/ADP-Agent-{env}-platform"]
    require(re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]{{1,512}}", verifier[0]),
            "primary verifier must be an exact same-account role")
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "AllowToolsFacade", "Effect": "Allow", "Principal": {"AWS": facade},
         "Action": "bedrock-agentcore:InvokeGateway", "Resource": gateway_arn},
        {"Sid": "AllowRuntimeVerifiers", "Effect": "Allow", "Principal": {"AWS": verifier},
         "Action": "bedrock-agentcore:InvokeGateway", "Resource": gateway_arn},
        {"Sid": "DenyOtherCallers", "Effect": "Deny", "Principal": "*",
         "Action": "bedrock-agentcore:InvokeGateway", "Resource": gateway_arn,
         "Condition": {"ArnNotEquals": {"aws:PrincipalArn": [facade, *verifier]}}},
    ]}


def gateway_change(resource, variables, identity):
    change, account, region = resource["change"], variables["aws_account_id"], variables["aws_region"]
    environment = variables["environment"]
    require(variables["gateway_role_arn"] == f"arn:aws:iam::{account}:role/adp-tools-{environment}-gateway"
            and variables["tools_facade_role_arn"] == f"arn:aws:iam::{account}:role/adp-{environment}-role-tools-facade"
            and variables["interceptor_lambda_arn"] == f"arn:aws:lambda:{region}:{account}:function:adp-tools-{environment}-interceptor:live",
            "canonical same-account gateway, facade and interceptor required")
    after = change.get("after") or {}
    creating = change["actions"] == ["create"]
    require(creating == (identity is None), "gateway creation must match original state ownership")
    require(creating or change["actions"] == ["no-op"], "first install cannot modify an existing gateway")
    known_except(change, GATEWAY_COMPUTED if creating else set())
    for name, expected in {
        "name": "adp-tools", "role_arn": variables["gateway_role_arn"],
        "authorizer_type": "AWS_IAM", "protocol_type": "MCP",
        "kms_key_arn": variables["gateway_kms_key_arn"],
    }.items():
        require(after.get(name) == expected, "gateway authority differs from verified foundation")
    require(re.fullmatch(rf"arn:aws:kms:{region}:{account}:key/[a-f0-9-]+", after["kms_key_arn"]),
            "real same-account gateway key required")
    require(compact(after.get("interceptor_configuration")) == [{
        "interception_points": ["REQUEST", "RESPONSE"],
        "interceptor": [{"lambda": [{"arn": variables["interceptor_lambda_arn"]}]}],
        "input_configuration": [{"pass_request_headers": True}],
    }], "gateway requires the verified request/response interceptor")
    require(compact(after.get("protocol_configuration")) == [{"mcp": [{
        "search_type": "SEMANTIC", "streaming_configuration": [{"enable_response_streaming": True}],
    }]}], "unexpected first-install MCP configuration")
    require(not compact(after.get("authorizer_configuration")) and not compact(after.get("policy_engine_configuration")),
            "custom gateway authorizers or policy engines are forbidden")
    if creating:
        require(change.get("before") is None, "gateway create contains prior ownership")
        require(all(after.get(name) is None for name in ("gateway_id", "gateway_arn", "gateway_url")),
                "caller-supplied gateway identity forbidden")
    else:
        for field in ("gateway_id", "gateway_arn", "gateway_url"):
            require(after.get(field) == identity[field] and change["before"].get(field) == identity[field],
                    "gateway identity differs from original state and readback")


def target_change(resource, variables, identity):
    require(identity is not None, "target creation requires real gateway readback")
    change, name = resource["change"], TARGETS[resource["address"]]
    known_except(change, TARGET_COMPUTED)
    after = change.get("after") or {}
    require(after.get("name") == name and after.get("gateway_identifier") == identity["gateway_id"],
            "target identity differs from selected gateway")
    require(compact(after.get("credential_provider_configuration")) == [{"gateway_iam_role": [{}]}],
            "shared target requires gateway IAM credentials only")
    configuration = compact(after.get("target_configuration"))
    require(isinstance(configuration, list) and len(configuration) == 1 and set(configuration[0]) == {"mcp"},
            "unexpected shared target transport")
    mcp = configuration[0]["mcp"]
    require(len(mcp) == 1 and set(mcp[0]) == {"lambda"}, "shared target must use Lambda")
    lambdas = mcp[0]["lambda"]
    expected = (f"arn:aws:lambda:{variables['aws_region']}:{variables['aws_account_id']}:"
                f"function:{variables['shared_tools_function_name']}")
    require(len(lambdas) == 1 and set(lambdas[0]) == {"lambda_arn", "tool_schema"}
            and lambdas[0]["lambda_arn"] == expected and lambdas[0]["tool_schema"],
            "shared target must bind the verified shared Lambda and schema")
    require(all(not compact(after.get(name)) for name in ("private_endpoint", "metadata_configuration",
                                                        "certificate_configuration")),
            "unexpected shared target authority")
    if change["actions"] != ["create"]:
        before = change.get("before") or {}
        require(before.get("gateway_identifier") == identity["gateway_id"]
                and before.get("name") == name and before.get("target_id") == after.get("target_id")
                and bool(before.get("target_id")), "existing target ownership changed")


def validate(plan, *, stage, variables, gateway=None):
    require(stage in {"foundation", "shared", "gateway", "targets"}, "unknown first-install stage")
    require(isinstance(plan, dict) and plan.get("errored") is not True and not plan.get("deferred_changes"),
            "incomplete first-install plan")
    require(stage == "gateway" or plan.get("complete") is not False, "full plan required for this stage")
    actual = {name: value.get("value") for name, value in plan.get("variables", {}).items()}
    require(all(actual.get(name) == value for name, value in variables.items()),
            "plan inputs differ from explicit installer bindings")
    require(re.fullmatch(r"[0-9]{12}", actual.get("aws_account_id", "")) is not None,
            "confirmed account missing from plan")
    allowed = (BOOTSTRAP | {f'aws_ecr_repository.shared_tools["{variables.get(key)}"]'
                           for key in ("shared_tools_lambda_repository", "shared_tools_browser_repository")}
               if stage == "foundation" else SHARED if stage == "shared"
               else {GATEWAY} if stage == "gateway" else {GATEWAY, POLICY, *TARGETS})
    for drift in plan.get("resource_drift", []):
        require(drift.get("address") in allowed and drift.get("change", {}).get("actions") in (["update"], ["no-op"]),
                "unrelated or destructive state drift requires original-owner reconciliation")
    seen, changed = set(), []
    for resource in plan.get("resource_changes", []):
        address, change = resource.get("address"), resource.get("change", {})
        require(address not in seen, "duplicate plan resource")
        seen.add(address)
        require(not resource.get("previous_address") and not change.get("importing")
                and not change.get("generated_config") and not change.get("replace_paths"),
                "imports, moves and replacements need separate ownership review")
        if resource.get("mode") == "data":
            require(change.get("actions") in (["read"], ["no-op"]), "unexpected data operation")
            continue
        require(change.get("actions") in (["create"], ["update"], ["no-op"]),
                "deletion or replacement is forbidden in first install")
        if change["actions"] != ["no-op"]:
            require(address in allowed, "unrelated resource mutation in first-install plan")
            changed.append(address)
        if address == GATEWAY and stage in {"gateway", "targets"}:
            gateway_change(resource, variables, gateway)
        elif address in TARGETS and stage == "targets":
            target_change(resource, variables, gateway)
        elif address == POLICY and stage == "targets":
            require(gateway is not None, "resource policy requires actual gateway")
            known_except(change, {"id"})
            after = change.get("after") or {}
            require(after.get("resource_arn") == gateway["gateway_arn"], "resource policy binds another gateway")
            try:
                policy = json.loads(after.get("policy", ""))
            except (ValueError, TypeError):
                raise Refused("resource policy must be fully known") from None
            require(policy == invocation_policy(variables, gateway["gateway_arn"]),
                    "resource policy differs from exact facade and verifier scope")
    if stage in {"gateway", "targets"}:
        require(GATEWAY in seen, "gateway must be present in plan")
    if stage == "targets":
        require({POLICY, *TARGETS} <= seen, "full shared target plan required")
    require(all(item.get("status") in ("pass", "unknown") for item in plan.get("checks", [])),
            "Terraform check failed")
    return {"stage": stage, "changed_addresses": sorted(changed), "qualification_status": "not_run"}
