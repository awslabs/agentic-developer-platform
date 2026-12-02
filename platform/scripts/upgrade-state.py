#!/usr/bin/env python3
"""Discover an existing deployment and retain its account-specific configuration.

Uses AWS CLI credentials (including credential_process). Snapshots stay in a
private run directory, never in a build archive or a committed tfvars file.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request

# Shared capacity-subnet rules (#5830), also used by the CI apply path so a routine
# apply and an --update run cannot disagree about which subnets the cluster keeps.
# This module is loaded by path in tests, so sys.path may not contain its directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "modules/agent-context/scripts"))
from worker_door_build import build_only_state  # noqa: E402
import capacity_subnets  # noqa: E402
from native_credential_inputs import native_credential_settings  # noqa: E402
from github_user_access_inputs import retained_settings as github_user_access_settings  # noqa: E402
from product_profile_inputs import retained_settings as product_profile_settings  # noqa: E402
from product_onboarding_inputs import retained_settings as product_onboarding_settings  # noqa: E402
from product_dispatch_inputs import gitlab_flow_settings, product_dispatch_settings  # noqa: E402
from crew_dashboard_inputs import retained_settings as crew_dashboard_settings  # noqa: E402
from agent_control_inputs import retained_settings as agent_control_settings  # noqa: E402
from teardown import instances as teardown_instances, protected as teardown_protected  # noqa: E402


def aws(*args):
    proc = subprocess.run(["aws", *args, "--output", "json"], text=True, capture_output=True)
    if proc.returncode:
        # No secret values or CLI input payloads in diagnostics.
        raise RuntimeError(f"AWS {args[0]} {args[1]} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def resources(state, kind=None):
    for resource in state.get("resources", []):
        if resource.get("mode") != "managed" or (kind and resource["type"] != kind):
            continue
        for instance in resource.get("instances", []):
            yield resource, instance["attributes"]


def output(state, name, default=None):
    return state.get("outputs", {}).get(name, {}).get("value", default)


def integration_outputs(state):
    """Ignore stale endpoints only when teardown left retained resources alone.

    Targeted teardown preserves credential containers/versions and their keys in
    state. Terraform can also retain old outputs after removing the API. Use the
    same resource classification as teardown; any remaining non-retained resource
    keeps endpoint preservation strict, including partially removed deployments.
    """
    owned = {address for address, _, _ in teardown_instances(state)}
    if not owned - teardown_protected(state):
        return {}
    return {key: value["value"] for key, value in state.get("outputs", {}).items()
            if key in ("webhook_url", "github_oauth_callback_url", "github_sign_in_url", "gateway_ws_endpoint")}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")
    path.chmod(0o600)


def legacy_worker_settings(state):
    """Recognize an installed serving legacy identity, never infer it from defaults.

    Ordinary code upgrades preserve this mode. Activating protected authority is
    a separate migration; an activated or partially retired identity cannot use
    this compatibility path.
    """
    rollout = output(state, 'worker_security_rollout', {})
    saved = output(state, 'release_configuration', {})
    if not isinstance(rollout, dict) or not isinstance(saved, dict):
        return {}
    if not (rollout.get('active') is False and rollout.get('admission_paused') is False
            and rollout.get('legacy_admin_retired') is False
            and rollout.get('service_account') == 'agent-scaledjob-sa'):
        return {}
    if saved:
        if not all(saved.get(k) is False for k in (
                'agent_authority_enabled', 'agent_legacy_worker_admin_retired',
                'agent_task_source_isolation_confirmed', 'agent_worker_admission_paused')):
            return {}
    else:
        # Releases predating release_configuration still record the deployed
        # ConfigMap. Recover its actual flags rather than assuming defaults.
        maps = [a.get('data', {}) for r, a in resources(state, 'kubernetes_config_map') if r['name'] == 'worker_gateway']
        if len(maps) != 1 or any(maps[0].get(k) != 'false' for k in (
                'AGENT_AUTHORITY_ENABLED', 'AGENT_TASK_SOURCE_ISOLATION_CONFIRMED')):
            return {}
    arn = rollout.get('worker_role_arn', '')
    if not re.fullmatch(r'arn:aws:iam::[0-9]{12}:role/adp-(dev|staging|prod)-agent-scaledjob-role', arn):
        return {}
    roles = [a for r, a in resources(state, 'aws_iam_role') if r['name'] == 'agent_scaledjob']
    accounts = [a for r, a in resources(state, 'kubernetes_service_account') if r['name'] == 'agent_scaledjob_sa']
    if len(roles) != 1 or roles[0].get('arn') != arn or roles[0].get('permissions_boundary'):
        return {}
    if len(accounts) != 1:
        return {}
    metadata = (accounts[0].get('metadata') or [{}])[0]
    if (metadata.get('name') != 'agent-scaledjob-sa' or metadata.get('namespace') != 'adp-agents'
            or metadata.get('annotations', {}).get('eks.amazonaws.com/role-arn') != arn):
        return {}
    return dict(agent_legacy_upgrade_role_arn=arn, agent_authority_enabled=False,
                agent_worker_admission_paused=False, agent_legacy_worker_admin_retired=False,
                agent_task_source_isolation_confirmed=False, agent_authority_runtime_ready=False,
                agent_authority_legacy_workers_drained=False)


def legacy_chat_settings(state, saved):
    """Recover omitted chat inputs from this target's Terraform-owned parameters.

    Older release_configuration outputs omitted these settings even when they
    were enabled. An output can therefore exist without carrying the chat
    inputs. Explicit retained inputs take precedence over resource recovery.
    """
    result = {}
    mapping = {
        "feature_chat": "feature_chat_enabled",
        "feature_assistant_ui": "feature_assistant_ui_enabled",
        "model_root_bindings": "model_root_bindings",
    }
    for name, key in mapping.items():
        if key in (saved or {}):
            continue
        matches = [attrs for resource, attrs in resources(state, "aws_ssm_parameter")
                   if not resource.get("module") and resource["name"] == name]
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError(f"Ambiguous retained chat input: {key}")
        value = matches[0].get("value")
        if key == "model_root_bindings":
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                raise ValueError("Invalid retained model_root_bindings") from None
            if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
                raise ValueError("Invalid retained model_root_bindings")
        else:
            if value not in ("true", "false"):
                raise ValueError(f"Invalid retained chat input: {key}")
            value = value == "true"
        result[key] = value
    return result


def gitlab_ingress_settings(state, saved):
    """Recover omitted GitLab selections before the first webhook update."""
    keys = ("gitlab_webhook_enabled", "gitlab_legacy_webhook_secret_enabled",
            "gitlab_model_policy_enabled", "gitlab_project_registry_enabled")
    functions = [a for r, a in resources(state, "aws_lambda_function")
                 if not r.get("module") and r["name"] == "gitlab_webhook"]
    secrets = [a for r, a in resources(state, "aws_secretsmanager_secret")
               if not r.get("module") and r["name"] == "gitlab_webhook_secret"]
    if len(functions) > 1 or len(secrets) > 1:
        raise ValueError("Ambiguous retained GitLab ingress ownership")
    if not functions and not secrets and not any(key in (saved or {}) for key in keys):
        return {}
    environment = (functions[0].get("environment") or [{}])[0].get("variables", {}) if functions else {}
    # A failed legacy create may have persisted the secret before the Lambda.
    # Retain that selected module instead of deleting its owned credential.
    values = {keys[0]: bool(functions or secrets), keys[1]: bool(secrets)}
    for key, name in ((keys[2], "ADP_GITLAB_MODEL_POLICY_ENABLED"),
                      (keys[3], "ADP_GITLAB_PROJECT_REGISTRY_ENABLED")):
        value = environment.get(name, "false")
        if value not in ("true", "false"):
            raise ValueError(f"Invalid retained GitLab ingress input: {key}")
        values[key] = value == "true"
    for key in keys:
        if key in (saved or {}):
            if type(saved[key]) is not bool:
                raise ValueError(f"Invalid retained GitLab ingress input: {key}")
            values[key] = saved[key]
    return values


def probe_scheduler_settings(state, saved):
    """Older outputs omitted the scheduler; preserve its actual hold and limits."""
    names = {'persona_model_probe_enabled', 'persona_model_probe_schedule', 'persona_model_probe_deadline_seconds'}
    rows = [attrs for resource, attrs in resources(state, 'kubernetes_cron_job_v1')
            if resource.get('name') == 'persona_model_probe' and not resource.get('module')]
    if not rows or names.issubset(saved or {}):
        return {}
    if len(rows) != 1:
        raise ValueError('Ambiguous retained persona model probe scheduler')
    spec = rows[0]['spec'][0]
    deadline = spec['job_template'][0]['spec'][0]['active_deadline_seconds']
    if type(spec.get('suspend')) is not bool or not spec.get('schedule') or not isinstance(deadline, (int, float)):
        raise ValueError('Invalid retained persona model probe scheduler')
    values = {'persona_model_probe_enabled': not spec['suspend'], 'persona_model_probe_schedule': spec['schedule'],
              'persona_model_probe_deadline_seconds': deadline}
    return {key: value for key, value in values.items() if key not in (saved or {})}


def release_settings(state, module):
    """Retain account-local inputs; never import platform dev activation flags."""
    native = {**native_credential_settings(state), **github_user_access_settings(state), **product_profile_settings(state), **product_onboarding_settings(state),
              **crew_dashboard_settings(state), **agent_control_settings(state)} if module == "gateway" else {}
    dispatch = {**product_dispatch_settings(state), **gitlab_flow_settings(state)} if module == "gateway" else {}
    if os.environ.get("ADP_PORTABLE_RELEASE_CONFIG") != "true":
        # Security cutovers remain authoritative on subsequent source updates,
        # even when an older operator overlay still contains legacy defaults.
        saved = output(state, "release_configuration", {})
        security = {
            'platform': {'agent_authority_legacy_workers_drained', 'agent_legacy_worker_admin_retired'},
            'gateway': {'orchestration_agent_authority_enabled', 'gitlab_automation_table',
                'gitlab_origin_arn', 'gitlab_origin_dns',
                'task_api_prerequisites_enabled', 'task_api_artifact_bucket_name', 'task_api_flags', 'task_api_runtime_bindings',
                'enable_codex_validation_route', 'codex_validation_lambda_invoke_arn'},
            'webhook-ingress': {'agent_authority_prepared', 'agent_authority_enabled',
                'agent_authority_runtime_ready', 'agent_authority_legacy_workers_drained',
                'agent_task_source_isolation_confirmed', 'agent_legacy_worker_admin_retired',
                'agent_worker_admission_paused', 'agent_authority_worker_image_digests',
                'agent_explanations_enabled', 'agent_control_enabled',
                'internal_human_tasks_enabled', 'internal_human_tasks_admission_ready', 'internal_task_artifact_bucket_name',
                'task_api_worker_enabled', 'task_api_recovery_enabled', 'task_api_admission_enabled', 'task_api_human_enabled',
                'persona_model_probe_enabled', 'persona_model_probe_schedule', 'persona_model_probe_deadline_seconds',
                'gitlab_automation_table', 'gitlab_automation_instance', 'codex_validation_service_endpoint',
                'task_persona_tools', 'task_tool_invoke_resources'},
        }
        if not isinstance(saved, dict):
            raise ValueError(f"Invalid retained {module} security configuration")
        gitlab = gitlab_ingress_settings(state, saved) if module == "webhook-ingress" else {}
        scheduler = probe_scheduler_settings(state, saved) if module == 'webhook-ingress' else {}
        return {**{key: value for key, value in saved.items() if key in security.get(module, set())}, **native, **dispatch, **gitlab, **scheduler}
    contract = Path(__file__).resolve().parents[2] / "config/release-defaults/preserved-inputs.json"
    keys = set(json.loads(contract.read_text())[module])
    saved = output(state, "release_configuration")
    if module == "gateway" and isinstance(saved, dict):
        saved = {key: value for key, value in saved.items() if key != "orchestration_dispatch_repo"}
    if saved is not None and (not isinstance(saved, dict) or set(saved) - keys):
        raise ValueError(f"Invalid retained {module} release configuration")
    chat = legacy_chat_settings(state, saved) if module == "gateway" else {}
    # Older outputs existed without carrying ingress/mixed-mode selections.
    gitlab = gitlab_ingress_settings(state, saved) if module == "webhook-ingress" else {}
    scheduler = probe_scheduler_settings(state, saved) if module == 'webhook-ingress' else {}
    if module == "gateway" and "create_test_users" not in (saved or {}) and any(
            r["type"] == "aws_cognito_user" and r["name"] in {"test_user", "test_admin"}
            for r, _ in resources(state)):
        raise ValueError("Existing test users have no retained configuration; use a reviewed direct upgrade with original "
                         "target-specific tfvars before a portable upgrade, to avoid deleting the only administrator")
    if saved is not None:
        return {**chat, **saved, **native, **dispatch, **gitlab, **scheduler}
    # Older states did not retain inputs. Basic settings can be recovered from
    # their resources. Activated Task/authority configurations need exact original
    # inputs; guessing could disable active work or copy another account's proof.
    for resource, attrs in resources(state):
        variables = (attrs.get("environment") or [{}])[0].get("variables", {}) if resource["type"] == "aws_lambda_function" else {}
        if any(str(variables.get(k, "false")).lower() == "true" for k in (
                "AGENT_AUTHORITY_ENABLED", "ADP_TASK_API_ADMISSION_ENABLED", "ADP_TASK_API_RECOVERY_ENABLED")):
            raise ValueError(f"Existing {module} has activated runtime settings without a retained configuration; "
                             "run one reviewed direct upgrade with its original target-specific tfvars to record them")
        if resource["name"] == "gateway_task_api" and resource["type"] == "aws_iam_policy":
            raise ValueError("Existing Task API requires its original target-specific configuration before portable upgrades")
    result = {}
    for resource, attrs in resources(state):
        kind = resource["type"]
        if module == "platform" and kind == "aws_vpc":
            result["vpc_cidr"] = attrs["cidr_block"]
        if module == "platform" and kind == "aws_eks_cluster":
            result["eks_cluster_version"] = attrs["version"]
        if module == "gateway" and kind == "aws_db_instance":
            result.update(rds_instance_class=attrs["instance_class"], rds_allocated_storage=attrs["allocated_storage"])
        if module == "gateway" and kind == "aws_elasticache_replication_group":
            result["redis_node_type"] = attrs["node_type"]
        # The ingestion grant lived in its own inline policy, then moved into the
        # consolidated data policy (#7944); during that cutover the retained copy
        # sits under gateway_role_legacy. Any of them carries the same statement.
        if (module == "gateway" and kind in ("aws_iam_role_policy", "aws_iam_policy")
                and resource["name"] in ("gateway_ingestion_sqs_publish", "gateway_role", "gateway_role_legacy")):
            policy = json.loads(attrs["policy"])
            statements = [s for s in policy.get("Statement", []) if s.get("Sid") == "IngestionSQSPublish"]
            if statements:
                queues = [s["Resource"] for s in statements if s.get("Effect") == "Allow"]
                if len(queues) != 1 or not isinstance(queues[0], str) or not re.fullmatch(
                        r"arn:[a-z0-9-]+:sqs:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]+(?:\.fifo)?", queues[0]):
                    raise ValueError("Existing ingestion permission requires its original target-specific configuration")
                result.update(enable_agent_context_sqs=True, agent_context_ingestion_queue_arn=queues[0])
        if module == "gateway" and kind == "aws_lambda_function" and resource["name"] == "tick":
            env = (attrs.get("environment") or [{}])[0].get("variables", {})
            if "FEATURE_ORCHESTRATION_ENGINE_ENABLED" in env:
                result["orchestration_engine_enabled"] = env["FEATURE_ORCHESTRATION_ENGINE_ENABLED"] == "true"
    return {**result, **chat, **native, **dispatch, **gitlab, **scheduler}


def preserve_access(state, cluster, extra=(), requested_cidrs=()):
    # Only retain entries already owned as cluster admins by platform Terraform.
    # Listing every EKS principal here would promote namespace-scoped users.
    admins = [a["principal_arn"] for r, a in resources(state, "aws_eks_access_entry")
              if r.get("module") == "module.eks" and r["name"] == "admins"]
    cidrs = cluster["resourcesVpcConfig"].get("publicAccessCidrs", [])
    for cidr in [*cidrs, *requested_cidrs]:
        ipaddress.ip_network(cidr)
    return {"extra_cluster_admin_principal_arns": sorted(set(admins) | set(extra)),
            "eks_public_access_cidrs": sorted(set(cidrs) | set(requested_cidrs)),
            "eks_endpoint_public_access": cluster["resourcesVpcConfig"].get("endpointPublicAccess", True),
            "eks_endpoint_private_access": cluster["resourcesVpcConfig"].get("endpointPrivateAccess", True)}


def retain_capacity_subnets(state, cluster, requested=None):
    """Keep additional existing capacity subnets in the cluster's subnet set (#5830).

    An operator relieves pod-IP exhaustion by adding already-existing private
    subnets to the cluster's own subnet set, which is what Auto Mode's managed
    `default` NodeClass reads. Those ids are account-specific, so they are not in
    the repository. Without rediscovery here, the next routine update would plan
    the repository's empty default, shrink the subnet set back, and re-break pod
    scheduling on every node launched afterwards.

    The rules (what counts as an addition, and never narrowing the live set as a
    side effect of absent configuration) live in capacity_subnets, shared with the
    CI apply path so both behave identically -- the failure being prevented is the
    same one. In particular the baseline is the networking module's PRIVATE subnets,
    not every Terraform-managed subnet: Terraform also manages public subnets, so
    the broader rule would let a managed-but-not-baseline subnet be neither retained
    nor recognised and disappear from the cluster's set unannounced.

    `requested` is merged in for the same reason the access CIDRs are: the exported
    tfvars file is applied as a -var-file AFTER the repository overlays, so it
    overrides TF_VAR_ -- an operator adding a subnet during an update run would
    otherwise have their export silently dropped. An operator export that OMITS a
    live addition is refused rather than applied as a removal.
    """
    additions = capacity_subnets.live_additions(state, cluster["resourcesVpcConfig"].get("subnetIds", []))
    zones = {}
    if additions:
        described = aws("ec2", "describe-subnets", "--subnet-ids", *sorted(additions))["Subnets"]
        found = {s["SubnetId"]: s.get("AvailabilityZone") for s in described}
        zones = {s: found.get(s) for s in sorted(additions)}
    return capacity_subnets.effective_additions(requested, capacity_subnets.as_zone_map(zones))


def repository_encryption(state):
    # ECR encryption is immutable. Older repositories can use AWS-managed KMS
    # keys or AES256; selecting the new module key would replace their images.
    result = {}
    for resource, attrs in resources(state, "aws_ecr_repository"):
        if resource.get("module") != "module.ecr" or resource["name"] != "main":
            continue
        configuration = attrs.get("encryption_configuration", [])
        if len(configuration) != 1:
            raise ValueError("Cannot recover existing ECR repository encryption")
        encryption = configuration[0]
        kind, key = encryption.get("encryption_type"), encryption.get("kms_key")
        if kind not in ("AES256", "KMS", "KMS_DSSE") or (kind != "AES256" and not key):
            raise ValueError("Cannot recover existing ECR repository encryption key")
        result[attrs["name"]] = {"encryption_type": kind, "kms_key": key if kind != "AES256" else None}
    return result


def broker_settings(variables):
    mapping = {"ALLOWLIST_MODE": "github_auth_allowlist_mode",
               "ALLOWED_ORGS": "github_auth_allowed_orgs",
               "GITHUB_TOKEN_SECRET_ARN": "github_auth_token_secret_arn"}
    result = {dest: variables[key] for key, dest in mapping.items() if key in variables}
    # Older brokers did not have the explicit open-signup opt-in variable.
    result["github_auth_allow_open_signup"] = variables.get(
        "ALLOW_OPEN_SIGNUP", str(variables.get("ALLOWLIST_MODE") == "open").lower()) == "true"
    return result


def gateway_layer_settings(gateway_state, account, environment):
    """Keep the installed layer package and retention policy on normal updates.

    A release promotion uses immutable S3 keys with skip_destroy=True. The
    repository's fresh-deploy defaults point at mutable CodeBuild upload keys;
    reverting a promoted account to those defaults replaces and deletes its
    pinned layer versions even when the build recipes have not changed.
    """
    result = {}
    for label, module, name in (
            ("pyjwt", "module.lambda_authorizer[0]", "pyjwt-py313"),
            ("psycopg2", "module.budget_lambda[0]", "psycopg2-py312")):
        matches = [attrs for resource, attrs in resources(gateway_state, "aws_lambda_layer_version")
                   if resource.get("module") == module and resource["name"] == label]
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError(f"Ambiguous installed {label} layer")
        layer = matches[0]
        key = layer.get("s3_key", "")
        filename = re.escape(name + ".zip")
        if (layer.get("s3_bucket") != f"adp-terraform-state-{account}"
                or layer.get("layer_name") != f"bedrockgw-{environment}-{name}"
                or not re.fullmatch(rf"(?:lambda-layers/{filename}|adp-releases/sha256/[0-9a-f]{{64}}/{filename})", key)
                or not isinstance(layer.get("skip_destroy"), bool)):
            raise ValueError(f"Cannot preserve installed {label} layer")
        result[f"{label}_layer_s3_key"] = key
        result[f"{label}_layer_skip_destroy"] = layer["skip_destroy"]
    return result


def gateway_engine_settings(gateway_state, webhook_state, account, region, environment):
    """Retain an already-wired tick without enabling an unconfigured engine.

    Match its existing selectors to the owning webhook state. Missing ownership
    evidence refuses preparation rather than clearing live selectors or guessing
    queue/table permissions. Preserve the existing tenant-secret scope exactly.
    """
    module = "module.orchestration_tick[0]"
    ticks = [a for r, a in resources(gateway_state, "aws_lambda_function")
             if r.get("module") == module and r["name"] == "tick"]
    if not ticks:
        return {}
    if len(ticks) != 1:
        raise ValueError("Ambiguous existing orchestration tick")
    variables = (ticks[0].get("environment") or [{}])[0].get("variables") or {}
    if not isinstance(variables, dict):
        raise ValueError("Cannot recover existing orchestration tick environment")
    result = {}
    partitions = set()

    def owned(kind, selector, key):
        matches = [a for _, a in resources(webhook_state, kind) if a.get(key) == selector]
        if len(matches) != 1:
            raise ValueError("Cannot recover existing orchestration resource ownership")
        attrs = matches[0]
        arn = attrs.get("arn", "")
        parts = arn.split(":", 5)
        if len(parts) != 6 or parts[0] != "arn" or parts[3:5] != [region, account]:
            raise ValueError("Existing orchestration resource belongs to another target")
        partitions.add(parts[1])
        if len(partitions) != 1:
            raise ValueError("Existing orchestration resources belong to different partitions")
        return attrs, parts[1]

    queue = variables.get("BG_ORCH_DISPATCH_QUEUE_URL", "")
    if queue:
        attrs, _ = owned("aws_sqs_queue", queue, "url")
        result.update(orchestration_dispatch_queue_url=queue,
                      orchestration_dispatch_queue_arn=attrs["arn"])
    table = variables.get("WEBHOOK_EVENTS_TABLE", "")
    if table:
        attrs, _ = owned("aws_dynamodb_table", table, "name")
        encryption = attrs.get("server_side_encryption") or []
        if len(encryption) != 1 or not encryption[0].get("kms_key_arn"):
            raise ValueError("Cannot recover existing orchestration table encryption")
        result.update(orchestration_webhook_events_table=table,
                      orchestration_webhook_events_kms_key_arn=encryption[0]["kms_key_arn"])

    # The optional acknowledgement grant is independent of queue/table wiring.
    # An observed policy with no grant means it was never enabled; a missing
    # policy for a wired tick cannot establish that absence safely.
    policies = [a for r, a in resources(gateway_state, "aws_iam_role_policy")
                if r.get("module") == module and r["name"] == "tick"]
    if not policies and not result:
        return result
    if len(policies) != 1:
        raise ValueError("Cannot recover existing orchestration tenant-secret scope policy")
    document = json.loads(policies[0]["policy"])
    if not isinstance(document, dict):
        raise ValueError("Cannot recover existing orchestration tenant-secret scope policy")
    statements = document.get("Statement", [])
    statements = [statements] if isinstance(statements, dict) else statements
    if not isinstance(statements, list) or any(not isinstance(statement, dict) for statement in statements):
        raise ValueError("Cannot recover existing orchestration tenant-secret scope policy")
    scopes = []
    for statement in statements:
        actions = statement.get("Action", [])
        actions = [actions] if isinstance(actions, str) else actions
        if not isinstance(actions, list) or any(not isinstance(action, str) for action in actions):
            raise ValueError("Cannot recover existing orchestration tenant-secret scope policy")
        if not any(action == "*" or action.lower().startswith("secretsmanager:")
                   or "*" in action.partition(":")[0] or "?" in action.partition(":")[0]
                   for action in actions) and "NotAction" not in statement:
            continue
        # Terraform exposes one unconditional GetSecretValue resource string.
        # Refuse any policy shape that would lose permissions or restrictions
        # when represented by that input, including conditions and deny rules.
        if (statement.get("Effect") != "Allow" or actions != ["secretsmanager:GetSecretValue"]
                or any(key in statement for key in ("Condition", "NotAction", "NotResource"))):
            raise ValueError("Cannot preserve existing orchestration tenant-secret scope policy")
        values = statement.get("Resource", [])
        values = [values] if isinstance(values, str) else values
        if not isinstance(values, list) or not values:
            raise ValueError("Cannot recover existing orchestration tenant-secret scope policy")
        scopes.extend(values)
    if not scopes:
        return result
    if len(scopes) != 1 or not isinstance(scopes[0], str):
        raise ValueError("Cannot represent existing orchestration tenant-secret scope exactly")
    scope = scopes[0]
    parts = scope.split(":", 5)
    if (len(parts) != 6 or parts[0] != "arn" or not re.fullmatch(r"aws(?:-[a-z0-9]+)*", parts[1]) or parts[2] != "secretsmanager"
            or parts[3:5] != [region, account] or (partitions and parts[1] not in partitions)
            or not parts[5].startswith(f"secret:adp/{environment}/tenants/")
            or parts[5] == f"secret:adp/{environment}/tenants/"):
        raise ValueError("Existing orchestration tenant-secret scope is outside the target")
    result["orchestration_github_app_secret_arn_pattern"] = scope
    return result


def factory_settings(state):
    result = {"enable_github_apps": False, "seed_agent_registry": False}
    configured_org = output(state, "github_org")
    if configured_org is not None:
        result["github_org"] = configured_org
    prefix = output(state, "secrets_prefix", "")
    match = re.match(r"adp/([^/]+)/gh-app", prefix)
    if match:
        result["github_org"] = match[1]
    for resource, attrs in resources(state):
        if (resource["type"] == "aws_iam_role" and resource["name"] == "runner"
                and resource.get("module") == "module.runner_iam"):
            result["runner_role_name"] = attrs["name"]
        if resource["type"] == "aws_dynamodb_table_item" and resource["name"] == "scaledjob_worker_agent":
            result["seed_agent_registry"] = True
        if resource["type"] == "kubernetes_secret" and resource.get("module", "").startswith("module.arc_runner"):
            data = attrs.get("data", {})
            installation = data.get("github_app_installation_id")
            if not installation:
                raise ValueError("Existing ARC secret has no installation ID; refusing to reset it")
            result.update(enable_github_apps=True, github_app_dev_installation_id=installation,
                          runner_namespace=attrs["metadata"][0]["namespace"])
        if resource["type"] == "helm_release" and resource["name"] == "arc_runner_set":
            # Helm records the final chart values as JSON in metadata.
            metadata = attrs.get("metadata", [])
            if isinstance(metadata, list):
                metadata = metadata[0] if metadata else {}
            values = json.loads(metadata.get("values", "{}"))
            url = values.get("githubConfigUrl", "")
            match = re.fullmatch(r"https://github.com/([^/]+)(?:/([^/]+))?/?", url)
            if not match:
                raise ValueError("Cannot recover existing ARC GitHub URL; refusing default organization")
            result.update(github_org=match[1], github_repo=match[2] or "")
    if result["enable_github_apps"] and not result.get("github_org"):
        raise ValueError("Cannot recover existing GitHub organization")
    return result


def marker_key_snapshot(states, environment):
    """Read only metadata for the one Terraform-owned worker signing key."""
    state = states.get("webhook-ingress", {})
    owned = [instance["attributes"] for resource in state.get("resources", [])
             if resource.get("mode") == "managed" and resource.get("type") == "aws_secretsmanager_secret"
             and resource.get("name") == "marker_signing_key" and not resource.get("module")
             for instance in resource.get("instances", []) if not instance.get("deposed")]
    if not owned:
        return None
    name = f"adp/{environment}/webhook-ingress/marker-signing-key"
    if (len(owned) != 1 or not state.get("lineage") or owned[0].get("name") != name
            or not re.fullmatch(rf"arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{{12}}:secret:{re.escape(name)}-[A-Za-z0-9]{{6}}",
                                owned[0].get("arn", ""))):
        raise ValueError("Worker marker key has no unique canonical owner")
    attrs = owned[0]
    arn = attrs["arn"]
    meta = aws("secretsmanager", "describe-secret", "--secret-id", arn)
    if meta.get("ARN") != arn or meta.get("Name") != name or meta.get("DeletedDate"):
        raise ValueError("Worker marker key metadata differs from its canonical owner")
    # This API has no CLI/SDK paginator. Follow its service NextToken explicitly,
    # including versions without staging labels; a first page is not an inventory.
    versions, token, seen_tokens, seen_versions = [], None, set(), set()
    while True:
        token_args = ("--next-token", token) if token is not None else ()
        inventory = aws("secretsmanager", "list-secret-version-ids", "--secret-id", arn, "--include-deprecated", *token_args)
        if not isinstance(inventory, dict):
            raise ValueError("Worker marker key version inventory is incomplete or invalid")
        page = inventory.get("Versions")
        if (inventory.get("ARN") != arn or inventory.get("Name") != name
                or not isinstance(page, list)
                or any(not isinstance(v, dict) or not isinstance(v.get("VersionId"), str) or not v["VersionId"]
                       or not isinstance(v.get("VersionStages", []), list)
                       or any(not isinstance(stage, str) for stage in v.get("VersionStages", [])) for v in page)):
            raise ValueError("Worker marker key version inventory is incomplete or invalid")
        page_ids = [v["VersionId"] for v in page]
        if len(set(page_ids)) != len(page_ids) or seen_versions.intersection(page_ids):
            raise ValueError("Worker marker key version inventory contains duplicate versions")
        versions.extend(page)
        seen_versions.update(page_ids)
        if "NextToken" not in inventory:
            break
        token = inventory["NextToken"]
        if not isinstance(token, str) or not token.strip() or token in seen_tokens:
            raise ValueError("Worker marker key version inventory pagination is invalid")
        seen_tokens.add(token)
    return {
        "owner": {"address": "aws_secretsmanager_secret.marker_signing_key", "state_lineage": state["lineage"],
                  **{key: attrs.get(key) for key in ("arn", "name", "kms_key_id", "tags_all")}},
        "metadata": {"arn": arn, "name": name, "kms_key_id": meta.get("KmsKeyId"),
                     "tags": sorted(meta.get("Tags", []), key=lambda tag: (tag["Key"], tag["Value"]))},
        "versions": sorted(({"version_id": v["VersionId"], "stages": sorted(v.get("VersionStages", []))}
                            for v in versions), key=lambda v: v["version_id"]),
    }


def integration_snapshot(states, environment):
    prefixes = (f"adp/{environment}/",)
    secrets = {}
    for item in aws("secretsmanager", "list-secrets")["SecretList"]:
        name = item["Name"]
        # Include legacy org-owned apps and per-tenant apps, without reading values.
        relevant = (name.startswith(prefixes) and any(k in name for k in ("github", "webhook", "oauth"))) or "/gh-app-" in name
        if relevant:
            meta = aws("secretsmanager", "describe-secret", "--secret-id", item["ARN"])
            secrets[item["ARN"]] = sorted(v for v, stages in meta.get("VersionIdsToStages", {}).items() if "AWSCURRENT" in stages)
    mappings = {}
    for state in states.values():
        for _, attrs in resources(state, "aws_dynamodb_table"):
            if attrs.get("hash_key") != "identity_type" or "identity-index" not in attrs["name"]:
                continue
            rows = []
            for kind in ("github_installation_id", "org_installation"):
                data = aws("dynamodb", "query", "--table-name", attrs["name"], "--consistent-read",
                           "--key-condition-expression", "identity_type = :kind",
                           "--expression-attribute-values", json.dumps({":kind": {"S": kind}}))
                for row in data.get("Items", []):
                    rows.append({k: v for k, v in row.items() if k in (
                        "identity_type", "identity_value", "org_id", "tenant_id", "installation_id", "app_id")})
            mappings[attrs["name"]] = rows
    result = {"secrets": secrets, "mappings": mappings}
    marker = marker_key_snapshot(states, environment)
    if marker is not None:
        result["marker_key"] = marker
        secrets[marker["owner"]["arn"]] = sorted(v["version_id"] for v in marker["versions"] if "AWSCURRENT" in v["stages"])
    return result


def verified_first_marker_initialization(before, after, arn, receipt):
    """Permit the installer's first version, never key rotation or recovery."""
    original, current = before.get("marker_key"), after.get("marker_key")
    if not isinstance(original, dict) or not isinstance(current, dict) or not isinstance(receipt, dict):
        return False
    owner = original.get("owner", {})
    version = receipt.get("version_id")
    name = f"adp/{before.get('environment')}/webhook-ingress/marker-signing-key"
    return (owner.get("address") == "aws_secretsmanager_secret.marker_signing_key"
            and owner.get("arn") == arn and owner.get("name") == name
            and bool(owner.get("state_lineage"))
            and bool(re.fullmatch(rf"arn:aws:secretsmanager:[a-z0-9-]+:{re.escape(before.get('account', ''))}:secret:{re.escape(name)}-[A-Za-z0-9]{{6}}", arn))
            and current.get("owner") == owner and current.get("metadata") == original.get("metadata")
            and isinstance(original.get("metadata"), dict)
            and original["metadata"].get("arn") == arn and original["metadata"].get("name") == name
            and before["secrets"].get(arn) == [] and original.get("versions") == []
            and receipt.get("phase") == "verified" and receipt.get("secret_arn") == arn
            and receipt.get("state_lineage") == owner["state_lineage"]
            and isinstance(version, str) and bool(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", version))
            and receipt.get("operation_id") == version
            and isinstance(receipt.get("payload_sha256"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", receipt["payload_sha256"]))
            and after["secrets"].get(arn) == [version]
            and current.get("versions") == [{"version_id": version, "stages": ["AWSCURRENT"]}])


def assert_integrations_preserved(before, after, marker_initialization=None):
    original_marker = before.get("marker_key")
    if original_marker is not None:
        current_marker = after.get("marker_key", {})
        if any(current_marker.get(key) != original_marker.get(key) for key in ("owner", "metadata")):
            raise ValueError("Worker marker ownership, KMS or metadata changed during upgrade")
    initialized_marker = None
    for arn, versions in before["secrets"].items():
        if after["secrets"].get(arn) != versions:
            if verified_first_marker_initialization(before, after, arn, marker_initialization):
                initialized_marker = {"secret_arn": arn, "version_id": marker_initialization["version_id"]}
            else:
                raise ValueError(f"Protected credential version changed or disappeared: {arn}")
    if original_marker is not None and initialized_marker is None and after["marker_key"]["versions"] != original_marker["versions"]:
        raise ValueError("Existing worker marker version inventory changed during upgrade")
    for table, rows in before["mappings"].items():
        for row in rows:
            if not any(all(candidate.get(k) == v for k, v in row.items()) for candidate in after["mappings"].get(table, [])):
                raise ValueError(f"Existing GitHub installation mapping changed in {table}")
    return initialized_marker


def gateway_api_origin_settings(state, account, region):
    """Retain the API origin wired after the gateway's initial deployment.

    The Ingress-managed ALB inputs are not in release_configuration. Bind them
    through the original CloudFront resources instead of defaulting them off
    when preparing an upgrade or an optional module's routing-only plan.
    """
    frontends = [attrs for resource, attrs in resources(state, "aws_cloudfront_distribution")
                 if resource.get("module") == "module.cloudfront" and resource["name"] == "frontend"]
    api_origins = [attrs for resource, attrs in resources(state, "aws_cloudfront_vpc_origin")
                   if resource.get("module") == "module.cloudfront" and resource["name"] == "api"]
    paths = {"/api/*", "/.well-known/*"}
    routes = [route for frontend in frontends for route in (frontend.get("ordered_cache_behavior") or [])
              if route.get("path_pattern") in paths]
    if not api_origins and not routes:
        return {}
    # The gateway root exposes only the VPC API inputs (its public ALB input is
    # empty). Refuse legacy custom-origin routes rather than invent a migration.
    error = "Cannot preserve gateway API routing: original CloudFront bindings are incomplete or ambiguous"
    if len(frontends) != 1 or len(api_origins) != 1:
        raise ValueError(error)
    api = api_origins[0]
    if not api.get("id"):
        raise ValueError(error)
    origins = [origin for origin in (frontends[0].get("origin") or [])
               if any(config.get("vpc_origin_id") == api["id"] for config in (origin.get("vpc_origin_config") or []))]
    if len(origins) != 1 or len(routes) != 2 or {route["path_pattern"] for route in routes} != paths:
        raise ValueError(error)
    origin = origins[0]
    if not origin.get("origin_id") or any(route.get("target_origin_id") != origin["origin_id"] for route in routes):
        raise ValueError(error)
    endpoints = api.get("vpc_origin_endpoint_config") or []
    configs = origin.get("vpc_origin_config") or []
    if len(endpoints) != 1 or len(configs) != 1:
        raise ValueError(error)
    arn, dns = endpoints[0].get("arn", ""), origin.get("domain_name", "")
    if (not isinstance(arn, str) or not re.fullmatch(
            rf"arn:aws:elasticloadbalancing:{re.escape(region)}:{re.escape(account)}:loadbalancer/app/[A-Za-z0-9-]+/[A-Za-z0-9]+", arn)
            or not isinstance(dns, str) or not re.fullmatch(r"[a-zA-Z0-9.-]+", dns)
            or not dns.endswith(f".{region}.elb.amazonaws.com")):
        raise ValueError("Cannot preserve gateway API routing: ALB binding differs from the target account or region")
    settings = dict(enable_vpc_origin=True, internal_alb_arn=arn, internal_alb_dns=dns)
    for name in ("read", "keepalive"):
        value = configs[0].get(f"origin_{name}_timeout")
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 60:
            raise ValueError("Cannot preserve gateway API routing: invalid retained origin timeout")
        settings[f"vpc_origin_{name}_timeout"] = value
    return settings


def gitlab_origin_settings(state):
    """Recover routing even from releases predating its retained input fields."""
    values = {}
    for resource, attrs in resources(state):
        if resource["type"] == "aws_cloudfront_vpc_origin" and "gitlab" in resource["name"]:
            values["gitlab_origin_arn"] = attrs["vpc_origin_endpoint_config"][0]["arn"]
        if resource["type"] == "aws_cloudfront_distribution":
            for origin in attrs.get("origin", []):
                if "gitlab" in origin.get("origin_id", "").lower():
                    values["gitlab_origin_dns"] = origin["domain_name"]
    return values


def prepare(args):
    directory = Path(args.directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    identity = aws("sts", "get-caller-identity")
    if identity["Account"] != args.account:
        raise ValueError("Target account differs from caller identity")
    bucket = f"adp-terraform-state-{args.account}"
    keys = {x["Key"] for x in aws("s3api", "list-objects-v2", "--bucket", bucket,
                                   "--prefix", args.environment + "/").get("Contents", [])}
    states = {}
    for name in ("platform", "gateway", "webhook-ingress", "agent-factory", "agent-context"):
        key = f"{args.environment}/" + ("platform" if name == "platform" else "modules/" + name) + "/terraform.tfstate"
        if key not in keys:
            continue
        path = directory / f"{name}-before.tfstate"
        aws("s3api", "get-object", "--bucket", bucket, "--key", key, str(path))
        path.chmod(0o600)
        state = json.loads(path.read_text())
        if list(resources(state)):
            states[name] = state
    if "platform" not in states:
        raise ValueError("--update requires existing platform state")
    build_only = [name for name in states if name == "agent-context" and build_only_state(
        states[name], account=args.account, region=args.region, environment=args.environment)]
    runtime_modules = [name for name in states if name not in build_only]
    cluster_name = output(states["platform"], "eks_cluster_name")
    if cluster_name != f"adp-{args.environment}-eks-cluster":
        raise ValueError("Platform state names an unexpected EKS cluster")
    cluster = aws("eks", "describe-cluster", "--name", cluster_name)["cluster"]
    if cluster["status"] != "ACTIVE":
        raise ValueError("--update requires an ACTIVE EKS cluster")
    requested = json.loads(os.environ.get("TF_VAR_eks_public_access_cidrs", "[]"))
    if cluster["resourcesVpcConfig"].get("endpointPublicAccess"):
        if not requested:
            with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as response:
                address = ipaddress.ip_address(response.read().decode().strip())
            requested = [str(address) + ("/32" if address.version == 4 else "/128")]
    platform = release_settings(states["platform"], "platform")
    platform.update(preserve_access(states["platform"], cluster,
                               json.loads(os.environ.get("TF_VAR_extra_cluster_admin_principal_arns", "[]")), requested))
    platform.update(environment=args.environment, aws_region=args.region)
    platform["capacity_existing_cluster"] = cluster_name
    platform["additional_private_subnet_ids_by_az"] = retain_capacity_subnets(
        states["platform"], cluster,
        json.loads(os.environ.get("TF_VAR_additional_private_subnet_ids_by_az", "{}")))
    platform["ecr_repository_encryption"] = repository_encryption(states["platform"])
    platform["retained_upgrade_kms_key_ids"] = [a["id"] for r, a in resources(states["platform"], "aws_kms_key")
                                               if not r.get("module") and r["name"] == "retained_upgrade"]
    write_json(directory / "platform.tfvars.json", platform)
    write_json(directory / "eks-access.json", {"publicAccessCidrs": platform["eks_public_access_cidrs"]})
    gateway_state = states.get("gateway", {})
    gateway = release_settings(gateway_state, "gateway")
    if gateway.get("create_test_users") and args.environment not in ("dev", "test"):
        raise ValueError("Existing test users are forbidden outside dev/test. Verify a replacement administrator and "
                         "review their retirement before disabling create_test_users in a direct upgrade.")
    gateway.update(environment=args.environment, aws_region=args.region)
    gateway.update(gateway_layer_settings(gateway_state, args.account, args.environment))
    gateway.update(gateway_engine_settings(gateway_state, states.get("webhook-ingress", {}),
                                           args.account, args.region, args.environment))
    brokers = [a for r, a in resources(gateway_state, "aws_lambda_function") if "github_auth_broker" in r.get("module", "")]
    gateway["enable_github_auth_broker"] = bool(brokers)
    broker_before = {}
    if brokers:
        broker_before = aws("lambda", "get-function-configuration", "--function-name", brokers[0]["function_name"])["Environment"]["Variables"]
        gateway.update(broker_settings(broker_before))
    # Retain runtime-wired API routing, optional GitLab and customer hostnames.
    gateway.update(gateway_api_origin_settings(gateway_state, args.account, args.region))
    gateway.update(gitlab_origin_settings(gateway_state))
    for resource, attrs in resources(gateway_state):
        if resource["type"] != "aws_cloudfront_distribution":
            continue
        aliases = attrs.get("aliases") or []
        if len(aliases) > 1:
            raise ValueError("Multiple CloudFront aliases require explicit environment configuration")
        if aliases:
            gateway["frontend_domain_name"] = aliases[0]
            gateway["frontend_acm_certificate_arn"] = attrs["viewer_certificate"][0]["acm_certificate_arn"]
    write_json(directory / "gateway.tfvars.json", gateway)
    factory = factory_settings(states.get("agent-factory", {}))
    if "agent-factory" in states and "github_org" not in factory:
        raise ValueError("Existing factory state has no organization; provide its original configuration before upgrading")
    factory.update(environment=args.environment, aws_region=args.region, gateway_deployed="gateway" in states,
                   enable_agent_context_rbac="agent-context" in runtime_modules)
    write_json(directory / "agent-factory.tfvars.json", factory)
    write_json(directory / "agent-context.tfvars.json", {"environment": args.environment, "aws_region": args.region})
    ws = states.get("webhook-ingress", {})
    webhook = release_settings(ws, "webhook-ingress")
    webhook.update(environment=args.environment, aws_region=args.region, eks_cluster_name=cluster_name)
    webhook["gitlab_webhook_enabled"] = any("gitlab" in r["name"] for r, _ in resources(ws, "aws_lambda_function"))
    webhook["enable_adversarial_e2e"] = any(r["name"] == "adversarial_evidence" for r, _ in resources(ws, "aws_s3_bucket"))
    for r, attrs in resources(ws, "aws_lambda_function"):
        if r["name"] == "github_webhook":
            variables = aws("lambda", "get-function-configuration", "--function-name", attrs["function_name"])["Environment"]["Variables"]
            for key, var in (("INTERNAL_API_KEY_ARN", "internal_api_key_arn"), ("GATEWAY_API_URL", "gateway_api_url")):
                if variables.get(key):
                    webhook[var] = variables[key]
            for key, var in (("ORG_TENANT_AUTO_CREATE", "org_tenant_auto_create"),
                             ("REQUIRE_SIGNED_PROVENANCE", "require_signed_provenance")):
                if key in variables:
                    webhook[var] = variables[key].lower() == "true"
            webhook["identity_index_table_name"] = variables["IDENTITY_INDEX_TABLE"]
    write_json(directory / "webhook-ingress.tfvars.json", webhook)
    snapshot = integration_snapshot(states, args.environment)
    snapshot.update(account=args.account, environment=args.environment, modules=list(states),
                    preserved_image_builders=build_only,
                    outputs={name: integration_outputs(state) for name, state in states.items()},
                    broker_function=brokers[0]["function_name"] if brokers else None,
                    broker_settings={k: v for k, v in broker_before.items() if k in (
                        "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET_ARN", "CALLBACK_URL", "FRONTEND_URL",
                        "ALLOWLIST_MODE", "ALLOWED_ORGS", "ALLOW_OPEN_SIGNUP", "GITHUB_TOKEN_SECRET_ARN")})
    write_json(directory / "integration-before.json", snapshot)
    old_cidrs = set(cluster["resourcesVpcConfig"].get("publicAccessCidrs", []))
    env = {"UPGRADE_MODULES": ",".join(runtime_modules), "UPGRADE_BROKER_ENABLED": str(bool(brokers)).lower(),
           "UPGRADE_NEEDS_EKS_ACCESS": str(cluster["resourcesVpcConfig"].get("endpointPublicAccess", False)
               and set(platform["eks_public_access_cidrs"]) != old_cidrs).lower()}
    (directory / "context.env").write_text("\n".join(f"export {k}={shlex.quote(v)}" for k, v in env.items()) + "\n")
    print("Discovered existing modules: " + ", ".join(runtime_modules))
    if build_only:
        print("Preserving image builder outside runtime deployment scope: " + ", ".join(build_only))
    print(f"Saved GitHub preservation snapshot ({len(snapshot['secrets'])} secrets, "
          f"{sum(map(len, snapshot['mappings'].values()))} installation rows); secret values were not read")


def open_access(args):
    directory = Path(args.directory)
    before = json.loads((directory / "integration-before.json").read_text())
    if aws("sts", "get-caller-identity")["Account"] != before["account"]:
        raise ValueError("EKS access update account differs from the snapshot")
    cluster = f"adp-{before['environment']}-eks-cluster"
    desired = json.loads((directory / "eks-access.json").read_text())["publicAccessCidrs"]
    current = aws("eks", "describe-cluster", "--name", cluster)["cluster"]
    if current["status"] == "ACTIVE" and set(current["resourcesVpcConfig"].get("publicAccessCidrs", [])) == set(desired):
        print("EKS access already matches the saved upgrade configuration")
        return
    result = aws("eks", "update-cluster-config", "--name", cluster,
                 "--resources-vpc-config", "file://" + str(directory / "eks-access.json"))
    update_id = result["update"]["id"]
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        update = aws("eks", "describe-update", "--name", cluster, "--update-id", update_id)["update"]
        if update["status"] == "Successful":
            print("EKS access update completed; existing CIDRs retained")
            return
        if update["status"] in ("Failed", "Cancelled"):
            raise ValueError(f"EKS access update {update['status']}")
        print("Waiting for EKS access update...", flush=True)
        time.sleep(10)
    raise ValueError("Timed out waiting for EKS access update")


def prepare_factory(args):
    """Prepare an additive factory install when an older deployment omitted it."""
    directory = Path(args.directory)
    before = json.loads((directory / "integration-before.json").read_text())
    if aws("sts", "get-caller-identity")["Account"] != before["account"]:
        raise ValueError("Factory installation account differs from upgrade account")
    target = directory / "agent-factory.tfvars.json"
    settings = json.loads(target.read_text())
    if not settings.get("runner_role_name"):
        # A legacy CodeBuild role can occupy the IRSA role's original name.
        # Never import or repurpose an unowned role, even on a partial retry.
        names = {role["RoleName"] for role in aws("iam", "list-roles")["Roles"]}
        prefix = f"adp-{settings['environment']}-agent"
        available = next((name for name in (f"{prefix}-runner-role", f"{prefix}-factory-runner-role")
                          if name not in names), None)
        if not available:
            raise ValueError("Both factory runner role names are occupied outside factory state; refusing to adopt them")
        settings["runner_role_name"] = available
        print(f"Factory runner will use a new dedicated IAM role: {available}")
    if "agent-factory" in before["modules"]:
        write_json(target, settings)
        return  # prepare already recovered the existing integration settings.
    missing = {"gateway", "webhook-ingress"} - set(before["modules"])
    if missing:
        raise ValueError("Required agent-factory installation needs existing " + ", ".join(sorted(missing)) +
                         "; restore those prerequisites before upgrading")
    # Recover the legacy secret namespace from the existing environment, never
    # from the repository's platform-account terraform.tfvars. This does not
    # register an App or enable ARC; existing tenant Apps remain untouched.
    allowed = before.get("broker_settings", {}).get("ALLOWED_ORGS", "").strip()
    valid_org = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
    if args.github_org and not re.fullmatch(valid_org, args.github_org):
        raise ValueError("ADP_GITHUB_ORG must name a single valid GitHub organization")
    org = args.github_org or (allowed if re.fullmatch(valid_org, allowed) else "")
    settings.update(github_org=org, github_repo="", github_app_dev_installation_id="",
                    enable_github_apps=False, seed_agent_registry=False,
                    runner_namespace="arc-runners", gateway_deployed=True)
    write_json(target, settings)
    print("Required agent-factory is missing; the upgrade will install it through the saved-plan gate")


def verify(args):
    """Keep every prior result, and never expose a stale success as current."""
    directory = Path(args.directory)
    attempt = Path(tempfile.mkdtemp(prefix="verification-attempt-", dir=directory))
    names = ("integration-verification.json", "module-verification.json")
    for name in names:
        current = directory / name
        if current.exists():
            prior = attempt / ("previous-" + name)
            prior.write_bytes(current.read_bytes())
            prior.chmod(0o600)

    def publish(name, result):
        result = dict(result, attempt=attempt.name)
        write_json(attempt / name, result)
        temporary = directory / (name + ".tmp")
        write_json(temporary, result)
        temporary.replace(directory / name)

    for name in names:
        publish(name, {"status": "running", "preserved": False})
    try:
        integration, modules = verify_integrations(args)
    except (ValueError, RuntimeError, KeyError, OSError, TypeError) as error:
        for name in names:
            publish(name, {"status": "failed", "preserved": False, "error": str(error)})
        raise
    publish(names[0], dict(integration, status="passed"))
    publish(names[1], dict(modules, status="passed"))


def verify_integrations(args):
    directory = Path(args.directory)
    before = json.loads((directory / "integration-before.json").read_text())
    if aws("sts", "get-caller-identity")["Account"] != before["account"]:
        raise ValueError("Verification account differs from upgrade account")
    states = {name: json.loads((directory / f"{name}-before.tfstate").read_text()) for name in before["modules"]}
    required = set(getattr(args, "require_module", []))
    modules = set(before.get("outputs", {})) | required
    for name in sorted(modules):
        expected = before.get("outputs", {}).get(name, {})
        # Older snapshots may contain outputs from a credentials-only remnant.
        # Classify the original state, never the newly deployed resources.
        if name in states and not integration_outputs(states[name]):
            expected = {}
        key = f"{before['environment']}/" + ("platform" if name == "platform" else "modules/" + name) + "/terraform.tfstate"
        target = directory / f"{name}-after.tfstate"
        aws("s3api", "get-object", "--bucket", f"adp-terraform-state-{before['account']}", "--key", key, str(target))
        target.chmod(0o600)
        current = json.loads(target.read_text())
        if name in before.get("preserved_image_builders", []):
            if current != states[name]:
                raise ValueError("Preserved context-mcp image builder state changed during core upgrade")
            if name in required:
                raise ValueError("Image builder prerequisites do not establish agent-context runtime installation")
        if name in required and not list(resources(current)):
            raise ValueError(f"Required module {name} has no deployed resources")
        for key, value in expected.items():
            if output(current, key) != value:
                raise ValueError(f"Existing integration endpoint changed: {name}/{key}")
        states[name] = current
    after = integration_snapshot(states, before["environment"])
    marker_path = directory / "marker-initialization.json"
    marker_initialization = json.loads(marker_path.read_text()) if marker_path.exists() else None
    initialized_marker = assert_integrations_preserved(before, after, marker_initialization)
    if before["broker_function"]:
        variables = aws("lambda", "get-function-configuration", "--function-name", before["broker_function"])["Environment"]["Variables"]
        for key, value in before["broker_settings"].items():
            if variables.get(key) != value:
                raise ValueError(f"Existing GitHub broker setting changed: {key}")
    result = {"preserved": True, "secret_count": len(before["secrets"]),
              "installation_rows": sum(map(len, before["mappings"].values()))}
    if initialized_marker is not None:
        result["first_marker_initialization"] = initialized_marker
        print("Canonical first worker marker initialization verified")
    print("Existing credentials, installation mappings and broker settings preserved")
    return result, {"required": sorted(required), "verified": sorted(modules)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "verify", "open-access", "prepare-factory"))
    parser.add_argument("--directory", required=True)
    parser.add_argument("--account")
    parser.add_argument("--environment", default="dev")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--github-org", default="")
    parser.add_argument("--require-module", action="append", default=[],
                        choices=("platform", "gateway", "webhook-ingress", "agent-factory", "agent-context"))
    args = parser.parse_args()
    os.environ["AWS_REGION"] = args.region
    os.environ["AWS_DEFAULT_REGION"] = args.region
    {"prepare": prepare, "verify": verify, "open-access": open_access, "prepare-factory": prepare_factory}[args.command](args)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, KeyError, OSError) as exc:
        sys.exit(str(exc))
