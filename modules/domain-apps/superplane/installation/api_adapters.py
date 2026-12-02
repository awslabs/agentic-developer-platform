"""Explicit existing API transports. No keys, IAM, registry or binding creation."""

import re
from urllib.parse import urlsplit

from .config import require


def closed(value, keys, name):
    require(
        isinstance(value, dict) and set(value) == set(keys),
        f"{name} requires exactly its documented fields",
    )


def name(value):
    return isinstance(value, str) and re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value
    )


def validate(env):
    if "api_adapters" not in env:
        return
    adapters = env["api_adapters"]
    native = env.get("paid_worker", {}).get("mode") in {
        "native-lifecycle",
        "native-controller",
    }
    closed(adapters, {"vault", "dispatcher", "verification"}, "api_adapters")
    vault, dispatcher, control = (
        adapters[k] for k in ("vault", "dispatcher", "verification")
    )
    closed(vault, {"url", "auth", "transport"}, "api_adapters.vault")
    require(vault["auth"] == "api-producer-iam", "Evidence requires API producer IAM")
    transport = vault["transport"]
    closed(
        transport,
        {"namespace", "service", "port", "target_port", "selector", "security"},
        "vault.transport",
    )
    require(
        name(transport["namespace"]) and name(transport["service"]),
        "vault transport must name an exact Service and namespace",
    )
    for field in ("port", "target_port"):
        require(
            type(transport[field]) is int and 1 <= transport[field] <= 65535,
            "vault transport ports must be explicit TCP ports",
        )
    # This Service is a native-worker network/health dependency, not an
    # authenticated evidence endpoint. Evidence always traverses the IAM edge.
    require(
        transport["security"] == "reviewed-cluster-http",
        "Gateway Service requires explicit reviewed-cluster-http boundary",
    )
    selector = transport["selector"]
    require(
        isinstance(selector, dict) and 1 <= len(selector) <= 8,
        "vault Service selector is required",
    )
    require(
        all(
            isinstance(k, str)
            and re.fullmatch(r"(?:[a-z0-9.-]+/)?[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", k)
            and isinstance(v, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", v)
            for k, v in selector.items()
        ),
        "vault Service selector is invalid",
    )
    closed(
        dispatcher,
        {"endpoint", "region", "role_arn", "api_id", "stage"}
        | ({"operation_database_secret_ref"} if native else set()),
        "api_adapters.dispatcher",
    )
    require(
        isinstance(dispatcher["api_id"], str)
        and re.fullmatch(r"[a-z0-9]{10}", dispatcher["api_id"]),
        "dispatcher api_id is invalid",
    )
    require(
        isinstance(dispatcher["stage"], str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", dispatcher["stage"]),
        "dispatcher stage is invalid",
    )
    require(
        dispatcher["region"] == env.get("region"),
        "dispatcher signing region must match the selected region",
    )
    expected = f"https://{dispatcher['api_id']}.execute-api.{dispatcher['region']}.amazonaws.com/{dispatcher['stage']}"
    require(
        dispatcher["endpoint"] == expected,
        "dispatcher endpoint must match the exact invoke API, region and stage",
    )
    require(
        vault["url"] == expected,
        "Evidence endpoint must match the selected producer API",
    )
    if native:
        ref = dispatcher["operation_database_secret_ref"]
        closed(ref, {"name", "key"}, "dispatcher.operation_database_secret_ref")
        require(
            name(ref["name"])
            and ref["key"] == "dsn"
            and ref["name"] != env["paid_worker"]["database_secret"],
            "API requires a separate shared-store service Secret",
        )
    # No query, credentials, fragment, alternate port, suffix or normalization.
    require(urlsplit(expected).scheme == "https", "dispatcher endpoint must use TLS")
    require(
        isinstance(dispatcher["role_arn"], str)
        and re.fullmatch(
            r"arn:aws:iam::"
            + re.escape(str(env.get("account_id")))
            + r":role/[A-Za-z0-9+=,.@_/-]{1,512}",
            dispatcher["role_arn"],
        ),
        "dispatcher requires an existing role in the target account",
    )
    if control == {"mode": "organization-bootstrap"}:
        require(native, "organization bootstrap control requires a native worker mode")
        return
    closed(
        control,
        {"workspace_id", "connection_id", "credential_id", "service", "label"},
        "api_adapters.verification",
    )
    import uuid

    for field in ("workspace_id", "connection_id"):
        try:
            canonical = str(uuid.UUID(control[field]))
        except (ValueError, TypeError, AttributeError):
            canonical = None
        require(
            canonical is not None and canonical == control[field],
            "adapter verification must name existing canonical workspace and connection IDs",
        )
    for field in ("credential_id", "service", "label"):
        require(
            isinstance(control[field], str)
            and 0 < len(control[field]) <= 255
            and re.fullmatch(r"[A-Za-z0-9 _.:/@+-]+", control[field])
            and not control[field].startswith("arn:"),
            "adapter verification requires bounded existing credential metadata",
        )


def project(env, docs, *, active=False):
    """Mutate only API resources; no Secret document or other workload role."""
    if "api_adapters" not in env:
        return
    validate(env)
    adapters = env["api_adapters"]
    vault, producer = adapters["vault"], adapters["dispatcher"]
    values = {
        "ADP_GATEWAY_INTERNAL_URL": vault["url"],
        "ADP_GATEWAY_PUBLIC_URL": env["origin"].rstrip("/") + "/api",
        "ADP_GATEWAY_EVIDENCE_AUTH": vault["auth"],
        "SUPERPLANE_OPERATION_GATEWAY_URL": producer["endpoint"],
        "SUPERPLANE_OPERATION_GATEWAY_REGION": producer["region"],
        "SUPERPLANE_OPERATION_DISPATCH_ENABLED": "true" if active else "false",
        "SUPERPLANE_PAID_WORKER_MODE": env.get("paid_worker", {}).get("mode", "legacy"),
        "SUPERPLANE_MANAGEMENT_ONLY": "false" if active else "true",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_STS_REGIONAL_ENDPOINTS": "regional",
    }
    if env.get("paid_worker", {}).get("mode") in {
        "native-lifecycle",
        "native-controller",
    }:
        values["SUPERPLANE_OPERATION_DB_SCHEMA"] = env["paid_worker"][
            "operation_schema"
        ]
        values["CURRENT_IDENTITY_ENFORCED"] = "true"
    for doc in docs:
        if (
            doc["metadata"]["name"] != "superplane-api"
            or doc["metadata"].get("namespace") != env["namespace"]
        ):
            continue
        if doc["kind"] == "ServiceAccount":
            doc["metadata"].setdefault("annotations", {})[
                "eks.amazonaws.com/role-arn"
            ] = producer["role_arn"]
        if doc["kind"] == "Deployment":
            container = doc["spec"]["template"]["spec"]["containers"][0]
            container["env"] = [
                v
                for v in container["env"]
                if v["name"]
                not in {
                    *values,
                    "ADP_GATEWAY_INTERNAL_API_KEY",
                    "SUPERPLANE_OPERATION_DATABASE_URL",
                }
            ]
            container["env"].extend({"name": k, "value": v} for k, v in values.items())
            if "operation_database_secret_ref" in producer:
                container["env"].append(
                    {
                        "name": "SUPERPLANE_OPERATION_DATABASE_URL",
                        "valueFrom": {
                            "secretKeyRef": {
                                **producer["operation_database_secret_ref"],
                                "optional": False,
                            }
                        },
                    }
                )


def verify_role(env, role, documents, oidc, *, legacy_routes=False):
    """Closed dedicated API producer role; effective access still needs live proof."""
    producer = env["api_adapters"]["dispatcher"]
    require(
        role.get("Arn") == producer["role_arn"], "API producer role identity changed"
    )
    issuer = oidc.removeprefix("https://")
    statements = role.get("AssumeRolePolicyDocument", {}).get("Statement", [])
    require(
        isinstance(statements, list) and len(statements) == 1,
        "API role must have exactly one dedicated workload trust",
    )
    statement = statements[0]
    require(
        statement.get("Effect") == "Allow"
        and statement.get("Action") == "sts:AssumeRoleWithWebIdentity"
        and statement.get("Principal")
        == {"Federated": f"arn:aws:iam::{env['account_id']}:oidc-provider/{issuer}"}
        and statement.get("Condition")
        == {
            "StringEquals": {
                issuer + ":aud": "sts.amazonaws.com",
                issuer
                + ":sub": f"system:serviceaccount:{env['namespace']}:superplane-api",
            }
        },
        "API role trust must name the exact management OIDC, API ServiceAccount and audience",
    )
    prefix = f"arn:aws:execute-api:{producer['region']}:{env['account_id']}:{producer['api_id']}/{producer['stage']}/POST/internal/v1/controller-execution/"
    allowed = {
        prefix + route
        for route in (
            "producer-readiness",
            "verify-run",
            "dispatch",
            "binding-proof",
            "current-identity",
            "current-identity/readiness",
        )
    }
    original_six = set(allowed)
    allowed.add(prefix.removesuffix("controller-execution/") + "credential-evidence")
    original_three = original_six - {
        prefix + "binding-proof",
        prefix + "current-identity",
        prefix + "current-identity/readiness",
    }
    original_seven = set(allowed)
    allowed.add(prefix + "recover-undispatched")
    original_eight = set(allowed)
    allowed.add(prefix + "recover-uncredentialed")
    original_nine = set(allowed)
    allowed.add(prefix + "recover-unstarted-planning")
    original_ten = set(allowed)
    allowed.add(prefix + "complete-saved-plan")
    original_eleven = set(allowed)
    allowed.update(
        {prefix + "partial-apply-observation", prefix + "repair-partial-apply"}
    )
    original_thirteen = set(allowed)
    allowed.add(prefix + "recover-unstarted-bootstrap")
    original_fourteen = set(allowed)
    allowed.add(prefix + "recover-settled-bootstrap")
    original_fifteen = set(allowed)
    allowed.add(prefix + "recover-interrupted-planning")
    original_sixteen = set(allowed)
    allowed.update(
        {
            prefix + "issue-admission",
            prefix + "serving-result",
            prefix.removesuffix("controller-execution/") + "credential-assume-role",
        }
    )
    from .management_workspace import iam_statements

    management_statements = iam_statements(env)
    observed_management = []
    observed = set()
    for document in documents:
        statements = document.get("Statement", [])
        if isinstance(statements, dict):
            statements = [statements]
        require(isinstance(statements, list), "API role policy statement is invalid")
        for statement in statements:
            if statement.get("Effect") == "Deny":
                continue
            if statement in management_statements:
                observed_management.append(statement)
                continue
            action = statement.get("Action")
            resources = statement.get("Resource")
            if isinstance(resources, str):
                resources = [resources]
            require(
                statement.get("Effect") == "Allow"
                and action in ("execute-api:Invoke", ["execute-api:Invoke"])
                and isinstance(resources, list)
                and bool(resources)
                and all(isinstance(r, str) for r in resources)
                and set(resources) <= allowed
                and not {"NotAction", "NotResource", "Principal", "NotPrincipal"}
                & set(statement),
                "API producer role grants authority beyond the selected producer routes",
            )
            observed.update(resources)
    require(
        observed_management == management_statements
        or (legacy_routes and not observed_management),
        "API management authority differs from the exact installed actors",
    )
    require(
        observed
        in (
            allowed if management_statements else set(),
            original_three,
            original_six,
            original_seven,
            original_eight,
            original_nine,
            original_ten,
            original_eleven,
            original_thirteen,
            original_fourteen,
            original_fifteen,
            original_sixteen,
        )
        if legacy_routes
        else observed == allowed,
        "API producer role lacks required producer routes",
    )


def image_contract_valid(report):
    return (
        isinstance(report, dict)
        and report.get("image_contract_version") == 1
        and report.get("configuration_verified") is False
        and report.get("authority_verified") is False
        and report.get("production_ready") is False
        and set(report.get("required_ports", []))
        == {
            "credential_evidence",
            "provider_authority",
            "allocation_inventory",
            "operation_facade",
        }
        and "capabilities" not in report
    )
