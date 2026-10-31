"""Offline, capability-specific DevOps configuration checks."""

from l5_services.devops.prevention import PreventionPolicy
from l5_services.devops.source_readiness import qualify_source_readiness

REQUIRED_INPUTS = {
    "investigation": ("space", "account", "resources", "telemetry"),
    "release_readiness": ("space", "repository", "base_revision", "head_revision", "native_eligibility"),
    "release_verification": ("space", "source_deployment_link", "isolated_target", "credential_ref", "scenarios"),
    "prevention": ("space", "verified_schedule", "explicit_enablement"),
    "knowledge": ("entitled_sources", "publication_policy", "retrieval_evidence"),
}


def readiness_gaps(settings: dict) -> list[str]:
    """Report missing inputs without treating selected, unverified assets as ready."""
    capabilities = settings.get("capabilities")
    devops = settings.get("devops")
    if (
        not isinstance(capabilities, list) or not capabilities
        or len(capabilities) != len(set(capabilities))
        or any(capability not in REQUIRED_INPUTS for capability in capabilities)
        or settings.get("enabled") is not False
        or settings.get("triggers")
        or not isinstance(devops, dict)
    ):
        raise ValueError("DevOps requires distinct capabilities and disabled automation")

    accounts = devops.get("accounts") or []
    integrations = devops.get("integrations") or []
    if not isinstance(accounts, list) or not isinstance(integrations, list):
        raise ValueError("DevOps accounts and integrations must be lists")
    environments = [environment for account in accounts if isinstance(account, dict)
                    for environment in account.get("environments", []) if isinstance(environment, dict)]
    repositories = [reference for integration in integrations if isinstance(integration, dict)
                    and integration.get("kind") == "github" for reference in integration.get("repository_refs", [])]
    telemetry = [reference for integration in integrations if isinstance(integration, dict)
                 and integration.get("kind") == "cloudwatch" for reference in integration.get("resource_refs", [])]
    available = {
        "space": bool(devops.get("existing_space_id")) if devops.get("space_mode") == "adopt" else False,
        "account": bool(accounts),
        "resources": any(environment.get("resource_refs") for environment in environments),
        "telemetry": bool(telemetry),
        "cluster_ref": all(environment.get("cluster_ref") for environment in environments
                           if environment.get("workload_kind") == "eks"),
        "namespace": all(environment.get("namespace") for environment in environments
                         if environment.get("workload_kind") == "eks"),
        "repository": bool(repositories),
        "entitled_sources": bool((devops.get("knowledge_policy") or {}).get("source_refs")),
        "publication_policy": bool((devops.get("knowledge_policy") or {}).get("publish_results")),
        "explicit_enablement": bool(devops.get("prevention_enabled")),
    }
    gaps = []
    for capability in capabilities:
        requirements = REQUIRED_INPUTS[capability] + (
            ("cluster_ref", "namespace", "network_access") if capability == "investigation"
            and any(environment.get("workload_kind") == "eks" for environment in environments) else ()
        )
        missing = [f"{capability}.needs_{field}" for field in requirements if not available.get(field, False)]
        gaps.extend(missing or [f"{capability}.provider_unqualified"])
    return gaps


def integration_readiness(settings: dict, observations: list[dict] | None = None,
                          *, configuration_revision: int | None = None) -> list[dict]:
    """Keep saved choices distinct from revision-matched native readbacks."""
    integrations = (settings.get("devops") or {}).get("integrations") or []
    observations = observations or []
    results = []
    for selection in integrations:
        kind = selection.get("kind")
        if kind not in {"github", "cloudwatch"}:
            results.append({"version": 1, "kind": kind, "status": "blocked",
                            "reason": "unsupported_connector"})
            continue
        matches = [observation for observation in observations
                   if observation.get("selection") == selection
                   and configuration_revision is not None
                   and observation.get("configuration_revision") == configuration_revision]
        if len(matches) > 1:
            results.append({"version": 1, "kind": kind, "status": "blocked",
                            "reason": "ambiguous_integration_observations"})
        elif not matches:
            results.append({"version": 1, "kind": kind, "status": "verifying",
                            "reason": "integration_readback_missing",
                            "events": {"status": "verifying", "reason": "event_support_unverified"}})
        else:
            if isinstance(matches[0].get("unavailable"), dict):
                failure = matches[0]["unavailable"]
                results.append({"version": 1, "kind": kind, "status": "blocked",
                                "reason": failure.get("code", "integration_readback_missing"),
                                "message": failure.get("message", "Recheck the selected integration's current provider access.")})
                continue
            try:
                results.append(qualify_source_readiness(selection, matches[0]["evidence"], matches[0]["native"]))
            except (ValueError, KeyError, TypeError, AttributeError):
                results.append({"version": 1, "kind": kind, "status": "blocked",
                                "reason": "integration_readback_mismatch"})
    return results


DEVOPS_FIELDS = frozenset({
    "hosting_connection_ref", "region", "space_mode", "existing_space_id", "accounts", "integrations",
    "access_policy_ref", "authentication_mode", "permitted_native_actions", "knowledge_policy",
    "trigger_policies", "incident_sources", "paused", "prevention_enabled", "prevention_policy", "retention_days", "browser_launch_policy",
    "launcher_role_arn", "operator_role_arn",
})
REFERENCE_FIELDS = frozenset({
    "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision",
})


def _references(value):
    if isinstance(value, dict):
        if REFERENCE_FIELDS.intersection(value):
            if REFERENCE_FIELDS != set(value) or any(
                not isinstance(item, str) or not item or item in {"latest", "HEAD", "null"}
                for item in value.values()
            ):
                raise ValueError("DevOps references must be complete and pinned")
            yield value
        else:
            for child in value.values():
                yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)


def validate_devops_selection(devops, tenant_id, project_id, selected_sources, connections):
    """Reject foreign or inferred runtime selections before storing a draft."""
    if set(devops) - DEVOPS_FIELDS:
        raise ValueError("unsupported DevOps choice")
    PreventionPolicy.from_configuration({"devops": devops})
    if devops.get("space_mode") not in {None, "create", "adopt"} or (
        bool(devops.get("existing_space_id")) != (devops.get("space_mode") == "adopt")
    ):
        raise ValueError("DevOps space adoption requires an explicit space ID")
    if devops.get("authentication_mode") not in {None, "scoped_iam_federation"}:
        raise ValueError("unsupported DevOps authentication mode")
    if devops.get("browser_launch_policy") not in {None, "disabled", "scoped_session"}:
        raise ValueError("unsupported DevOps browser policy")
    if devops.get("prevention_enabled") is True or any(
        trigger.get("enabled") for trigger in devops.get("trigger_policies", [])
    ):
        raise ValueError("DevOps draft cannot enable native automation")
    accounts = devops.get("accounts", [])
    integrations = devops.get("integrations", [])
    if not isinstance(accounts, list) or not isinstance(integrations, list) or any(
        not isinstance(account, dict) or not isinstance(account.get("environments", []), list)
        or any(not isinstance(environment, dict) for environment in account.get("environments", []))
        for account in accounts
    ):
        raise ValueError("DevOps accounts and environments must be selected explicitly")
    if any(not isinstance(integration, dict) or integration.get("kind") not in {"github", "cloudwatch"}
           for integration in integrations):
        raise ValueError("unsupported DevOps connector")
    for account in accounts:
        for environment in account.get("environments", []):
            if environment.get("environment_ref") not in (None, *selected_sources):
                raise ValueError("DevOps workload must use a selected environment")
    for reference in _references(devops):
        if (reference["tenant_id"], reference["project_id"]) != (tenant_id, project_id):
            raise ValueError("DevOps reference must belong to selected project")
        if reference["record_type"] == "connection" and reference not in connections:
            raise ValueError("DevOps connection must be explicitly authorized")
