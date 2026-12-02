"""Health-only defaults and explicit trusted-API execution credential projection."""

import copy
import json
from types import SimpleNamespace

import pytest
from installation.config import LABEL, Refusal, identity, validate
from installation.database_preparation import observation_secret_value
from installation.manifests import project_direct_execution, render

from .test_dedicated_readers import configured


def test_direct_api_reuses_existing_service_credential_and_scoped_network(
    environment, release
):
    environment.pop("execution")
    environment["secrets"].pop("workspace_access")
    original = render(environment, release, control_plane_only=True)
    environment["direct_execution"] = True
    validate(environment, release, control_plane_only=True)
    # target() supplies this discovered endpoint; it is not user configuration.
    environment["management_api_server"] = "https://management.example.test"
    docs = render(environment, release, control_plane_only=True)
    pods = {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in docs
        if d["kind"] == "Deployment"
    }
    api = pods["superplane-api"]
    primary = api["containers"][0]
    settings = {v["name"]: v.get("value") for v in primary["env"]}
    assert settings["SUPERPLANE_DIRECT_EXECUTION_ENABLED"] == "true"
    assert (
        settings["SUPERPLANE_DIRECT_SKYPILOT_URL"]
        == "http://skypilot-api.skypilot.svc.cluster.local:46580"
    )
    assert settings["SUPERPLANE_DIRECT_SKYPILOT_TOKEN_FILE"] == "/direct-skypilot/token"
    assert (
        settings["SUPERPLANE_MANAGEMENT_API_SERVER"]
        == "https://management.example.test"
    )
    assert next(v for v in api["volumes"] if v["name"] == "direct-skypilot")[
        "secret"
    ] == {
        "secretName": "superplane-skypilot-auth",
        "defaultMode": 288,
        "optional": False,
        "items": [{"key": "token", "path": "token"}],
    }
    assert {
        "name": "direct-skypilot",
        "mountPath": "/direct-skypilot",
        "readOnly": True,
    } in primary["volumeMounts"]
    assert all(
        "direct-skypilot" not in json.dumps(p)
        for n, p in pods.items()
        if n != "superplane-api"
    )
    prior = copy.deepcopy(api)
    project_direct_execution(environment, api)
    assert api == prior  # A repeat retains the exact token projection.
    policies = [d for d in docs if d["kind"] == "NetworkPolicy"]
    assert policies == [d for d in original if d["kind"] == "NetworkPolicy"]
    policy = next(d for d in policies if d["metadata"]["name"] == "superplane-api")
    sky_peer = {
        "namespaceSelector": {
            "matchLabels": {
                "kubernetes.io/metadata.name": environment["skypilot_namespace"]
            }
        },
        "podSelector": {"matchLabels": {LABEL: identity(environment)}},
    }
    assert any(
        sky_peer in rule.get("to", [])
        and {"port": 46581, "protocol": "TCP"} in rule.get("ports", [])
        for rule in policy["spec"]["egress"]
    )
    assert "adp-agents" not in json.dumps(policies)


@pytest.mark.parametrize("selected", ["true", 1, None, {}])
def test_direct_execution_requires_explicit_boolean(environment, release, selected):
    environment["direct_execution"] = selected
    with pytest.raises(Refusal, match="direct_execution must be a boolean"):
        validate(environment, release)


def test_health_projection_has_no_provider_credential_on_api_or_manager(
    environment, release
):
    environment.pop("execution")
    configured(environment)
    docs = render(environment, release, control_plane_only=True)
    pods = {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in docs
        if d["kind"] == "Deployment"
    }
    api = {v["name"]: v for v in pods["superplane-api"]["containers"][0]["env"]}
    assert api["SUPERPLANE_PROVIDER_HEALTH_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": "superplane-skypilot-auth",
        "key": "health-token",
        "optional": False,
    }
    assert (
        api["SUPERPLANE_PROVIDER_HEALTH_URL"]["value"]
        == "http://skypilot-api.skypilot.svc.cluster.local:46580"
    )
    assert json.loads(api["SUPERPLANE_PROVIDER_HEALTH_WORKSPACE_IDS"]["value"]) == [
        environment["workspace_id"]
    ]
    assert "SKYPILOT_SERVICE_TOKEN" not in api
    assert "superplane-skypilot-auth" not in json.dumps(pods["superplane-controller"])
    proxy = next(
        c
        for c in pods["skypilot-api"]["containers"]
        if c["name"] == "authenticated-transport"
    )
    proxy_env = {v["name"]: v for v in proxy["env"]}
    assert (
        proxy_env["SKYPILOT_HEALTH_TOKEN"]["valueFrom"]["secretKeyRef"]["key"]
        == "health-token"
    )
    assert (
        proxy_env["SKYPILOT_SERVICE_TOKEN"]["valueFrom"]["secretKeyRef"]["key"]
        == "token"
    )


def test_new_source_generates_distinct_health_key_and_keeps_workspace_grants(
    environment,
):
    configured(environment)
    result = observation_secret_value(
        SimpleNamespace(env=environment, owner="test", control_plane_only=True)
    )
    assert len(result["skypilot-health-token"]) >= 48
    assert result["skypilot-health-token"] != result["skypilot-token"]
    assert all(
        g["workspaces"] == [environment["workspace_id"]]
        for g in json.loads(result["submitters"])
    )
