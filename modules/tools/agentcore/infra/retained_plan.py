"""Reject partial or creative retention of the historical shared-state addresses."""

import json
import sys
from pathlib import Path


COUNTED = {
    "aws_api_gateway_resource.browser", "aws_api_gateway_method.browser",
    "aws_api_gateway_integration.browser", "aws_lambda_permission.browser",
    "aws_cloudwatch_log_group.browser", "aws_iam_role.browser_gateway",
    "aws_iam_role_policy.browser_gateway", "aws_lambda_function.browser",
    "aws_api_gateway_resource.code_interpreter", "aws_api_gateway_method.code_interpreter",
    "aws_api_gateway_integration.code_interpreter", "aws_lambda_permission.code_interpreter",
    "aws_api_gateway_resource.websearch", "aws_api_gateway_method.websearch",
    "aws_api_gateway_integration.websearch", "aws_lambda_permission.websearch",
}
POLICIES = {"browser_worker", "code_interpreter_worker", "websearch_worker"}


def verify(plan):
    enabled = plan.get("variables", {}).get("retain_legacy_routes", {}).get("value") is True
    roles = plan.get("variables", {}).get("worker_role_arns", {}).get("value", [])
    if not isinstance(roles, list) or not all(isinstance(role, str) and role.startswith("arn:aws:iam::")
                                                for role in roles):
        raise ValueError("Coordinator: bind the exact historical worker-policy keys")
    expected = {f"{name}[0]" for name in COUNTED}
    expected.update(f'aws_iam_role_policy.{policy}[{json.dumps(role)}]'
                    for policy in POLICIES for role in roles)
    resources = plan.get("prior_state", {}).get("values", {}).get("root_module", {}).get("resources", [])
    existing = {entry.get("address") for entry in resources if isinstance(entry, dict)}
    historical = {address for address in existing if isinstance(address, str)
                  and (address.split("[", 1)[0] in COUNTED
                       or address.split("[", 1)[0] in {f"aws_iam_role_policy.{policy}" for policy in POLICIES})}
    if enabled:
        if not roles or historical != expected:
            raise ValueError("Coordinator: retained routes require all existing historical state addresses and exact worker keys")
        if any(not isinstance(entry.get("values"), dict) or not entry["values"].get("id")
               for entry in resources if entry.get("address") in expected):
            raise ValueError("Coordinator: retained state identity has no independently known resource ID")
        bindings = plan["variables"]
        api_id = bindings.get("rest_api_id", {}).get("value")
        parent_id = bindings.get("tools_parent_resource_id", {}).get("value")
        source = bindings.get("api_execution_arn", {}).get("value")
        stage = bindings.get("stage_name", {}).get("value")
        if not all(isinstance(value, str) and value for value in (api_id, parent_id, source, stage)):
            raise ValueError("Coordinator: bind the exact existing REST API, parent, execution ARN and stage")
        for entry in resources:
            address = entry.get("address", "")
            values = entry.get("values", {})
            if address.startswith("aws_api_gateway_resource.") and address in expected:
                if values.get("rest_api_id") != api_id or values.get("parent_id") != parent_id:
                    raise ValueError("Coordinator: retained route identities differ from private state")
            if address.startswith("aws_lambda_permission.") and address in expected:
                route = address.split(".", 1)[1].split("[", 1)[0].replace("_", "-")
                if values.get("source_arn") != f"{source}/{stage}/POST/tools/{route}":
                    raise ValueError("Coordinator: retained route invocation scope differs from private state")
    elif historical:
        raise ValueError("Coordinator: bind and review the existing shared-state retention inputs before release")
    drift = plan.get("resource_drift", [])
    if not isinstance(drift, list):
        raise ValueError("Coordinator: retained resource drift must be independently reconciled")
    for entry in drift:
        if not isinstance(entry, dict):
            raise ValueError("Coordinator: retained resource drift must be independently reconciled")
        if entry.get("address") in expected:
            raise ValueError("Coordinator: retained resource drift, including routing, authorization or trust, requires independent reconciliation")
    for change in plan.get("resource_changes", []):
        if not isinstance(change, dict) or change.get("address") not in expected:
            continue
        actions = change.get("change", {}).get("actions", [])
        if "delete" in actions or "create" in actions:
            raise ValueError("Coordinator: retained resource would be created, replaced or removed")
        if actions not in (["no-op"], ["update"]):
            raise ValueError("Coordinator: unexpected retained-resource operation")
        if actions == ["update"] and change["address"] != "aws_lambda_function.browser[0]":
            raise ValueError("Coordinator: complete the scoped worker and legacy-role policy migration before shared apply")


if __name__ == "__main__":
    try:
        verify(json.loads(Path(sys.argv[1]).read_text()))
    except (IndexError, OSError, ValueError, TypeError) as exc:
        raise SystemExit(str(exc)) from None
