"""Shared installed registration profile and canonical receipt contract."""

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

REGISTRATION_FIELDS = frozenset(
    {
        "aws_account_id",
        "region",
        "cluster_arn",
        "endpoint",
        "namespace",
        "namespace_uid",
        "cluster_created_at",
        "product_id",
        "project_id",
        "credential_reference_id",
        "role_arn",
    }
)
SELECTOR_FIELDS = frozenset(
    {
        "aws_account_id",
        "product_id",
        "project_id",
        "credential_reference_id",
        "role_arn",
    }
)
RUNTIME_CHECKS = (
    "executor",
    "provider_identity",
    "provider_trust",
    "provider_actions",
    "product_worker_delivery",
    "consent",
    "network",
)


def valid_binding(binding):
    if (
        not isinstance(binding, dict)
        or set(binding) != REGISTRATION_FIELDS
        or any(not isinstance(value, str) or not value for value in binding.values())
    ):
        return False
    account, region = binding["aws_account_id"], binding["region"]
    try:
        endpoint = urlsplit(binding["endpoint"])
    except ValueError:
        return False
    return bool(
        re.fullmatch(r"[0-9]{12}", account)
        and re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", region)
        and re.fullmatch(
            rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]+",
            binding["role_arn"],
        )
        and re.fullmatch(
            rf"arn:aws:eks:{region}:{account}:cluster/[A-Za-z0-9_-]+",
            binding["cluster_arn"],
        )
        and endpoint.scheme == "https"
        and endpoint.hostname
        and endpoint.netloc.lower() == endpoint.hostname
        and not endpoint.username
        and not endpoint.password
        and endpoint.path in {"", "/"}
        and not endpoint.query
        and not endpoint.fragment
    )


def valid_selector(selector):
    if (
        not isinstance(selector, dict)
        or set(selector) != SELECTOR_FIELDS
        or any(not isinstance(value, str) or not value for value in selector.values())
    ):
        return False
    account = selector["aws_account_id"]
    return bool(
        re.fullmatch(r"[0-9]{12}", account)
        and re.fullmatch(
            rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]+",
            selector["role_arn"],
        )
    )


def matches_registered_target(profile, binding):
    key = "selector" if "selector" in profile else "binding"
    return all(profile[key][field] == binding.get(field) for field in profile[key])


def valid_compute_connection(value):
    """Public, canonical identity binding; contains no provider key material."""
    return (
        isinstance(value, dict)
        and set(value) == {"provider", "credential_id", "tenant_id", "project_id"}
        and value.get("provider") == "nebius"
        and all(
            isinstance(value.get(key), str) and re.fullmatch(pattern, value[key])
            for key, pattern in (
                (
                    "credential_id",
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                ),
                ("tenant_id", r"tenant-[a-zA-Z0-9]{8,64}"),
                ("project_id", r"project-[a-zA-Z0-9]{8,64}"),
            )
        )
    )


def valid_nebius_capacity(plan):
    return (
        isinstance(plan, dict)
        and valid_compute_connection(plan.get("compute_connection"))
        and isinstance(plan.get("region"), str)
        and re.fullmatch(r"[a-z]{2}-[a-z]+[0-9]", plan["region"])
        and (
            "batch_parallelism" not in plan
            or (
                type(plan["batch_parallelism"]) is int
                and type(plan.get("node_count")) is int
                and 1 <= plan["batch_parallelism"] <= plan["node_count"]
            )
        )
        and type(plan.get("spot")) is bool
        and type(plan.get("node_count")) is int
        and 1 <= plan["node_count"] <= 8
        and type(plan.get("max_gpus_per_node")) is int
        and 1 <= plan["max_gpus_per_node"] <= 8
        and isinstance(plan.get("accelerators"), list)
        and bool(plan["accelerators"])
        and all(
            isinstance(value, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}:[1-8]", value)
            and int(value.rsplit(":", 1)[1]) == plan["max_gpus_per_node"]
            for value in plan["accelerators"]
        )
        and type(plan.get("cpus")) is int
        and 1 <= plan["cpus"] <= 1024
        and type(plan.get("memory_gb")) is int
        and 1 <= plan["memory_gb"] <= 16384
        and type(plan.get("disk_size")) is int
        and 20 <= plan["disk_size"] <= 2048
        and not any(
            key in plan
            for key in (
                "image_id",
                "instance_type",
                "instance_profile",
                "vpc_name",
                "security_group",
                "regions",
                "provider_probe",
            )
        )
    )


def valid_native_aws_policy(value):
    return (
        isinstance(value, dict)
        and {"version", "instance_profile"}
        <= set(value)
        <= {"version", "instance_profile", "spot"}
        and type(value.get("spot", True)) is bool
        and type(value["version"]) is int
        and value["version"] == 1
        and isinstance(value["instance_profile"], str)
        and bool(re.fullmatch(r"[A-Za-z0-9+=,.@_-]{1,128}", value["instance_profile"]))
    )


def valid_hybrid_resources(plan):
    accelerators = plan.get("accelerators")
    return (
        isinstance(plan.get("hybrid"), dict)
        and bool(plan["hybrid"])
        and "compute_connection" not in plan
        and "node_bootstrap" not in plan
        and type(plan.get("max_gpus_per_node")) is int
        and 1 <= plan["max_gpus_per_node"] <= 8
        and plan.get("physical_gpus") == plan["max_gpus_per_node"]
        and isinstance(accelerators, list)
        and bool(accelerators)
        and all(
            isinstance(value, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}:[1-8]", value)
            and int(value.rsplit(":", 1)[1]) <= plan["max_gpus_per_node"]
            for value in accelerators
        )
    )


def valid_native_aws_capacity(plan):
    return (
        valid_native_aws_policy(plan.get("aws_native_placement"))
        and plan.get("spot") is plan["aws_native_placement"].get("spot", True)
        and not any(
            key in plan
            for key in (
                "regions",
                "region",
                "image_id",
                "instance_type",
                "vpc_name",
                "vpc_id",
                "subnet_ids",
                "security_group",
                "security_group_id",
                "instance_profile",
                "provider_probe",
                "network",
                "node_bootstrap",
                "compute_connection",
            )
        )
        and valid_hybrid_resources(plan)
    )


def valid_aws_hybrid_capacity(plan):
    """Existing regional bindings or an explicitly approved native Sky policy."""
    if "aws_native_placement" in plan:
        return valid_native_aws_capacity(plan)
    regions = plan.get("regions")
    cluster_arn = plan.get("cluster_arn", "")
    return (
        isinstance(regions, list)
        and len(regions) == 1
        and isinstance(regions[0], dict)
        and isinstance(regions[0].get("region"), str)
        and bool(re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", regions[0]["region"]))
        and isinstance(cluster_arn, str)
        and len(cluster_arn.split(":")) == 6
        and regions[0]["region"] != cluster_arn.split(":")[3]
        and valid_hybrid_resources(plan)
    )


def valid_profile(profile):
    if not isinstance(profile, dict) or set(profile) not in (
        {"binding", "plan"},
        {"selector", "plan"},
    ):
        return False
    plan = profile["plan"]
    return (
        (
            valid_selector(profile["selector"])
            if "selector" in profile
            else valid_binding(profile["binding"])
        )
        and isinstance(plan, dict)
        and (
            "aws_native_placement" not in plan
            or (
                plan.get("provider") == "aws"
                and plan.get("bootstrap_mode") == "skypilot-hybrid"
                and valid_native_aws_capacity(plan)
            )
        )
        and (
            (
                plan.get("provider") == "aws"
                and (plan.get("spot") is True or valid_native_aws_capacity(plan))
                and (
                    plan.get("bootstrap_mode") != "skypilot-hybrid"
                    or valid_aws_hybrid_capacity(plan)
                )
            )
            or (
                plan.get("provider") == "nebius"
                and valid_nebius_capacity(plan)
                and isinstance(plan.get("workload"), dict)
                and plan["workload"].get("kind") in {"batch", "serving"}
                and isinstance(plan.get("hybrid"), dict)
            )
        )
        and type(plan.get("node_count")) is int
        and 1 <= plan["node_count"] <= 8
        and type(plan.get("physical_gpus")) is int
        and 1
        <= plan["physical_gpus"]
        <= (16 if plan.get("provider") == "nebius" else 8)
        and (
            plan.get("provider") != "nebius"
            or plan["physical_gpus"] == plan["max_gpus_per_node"]
        )
        and type(plan.get("max_cost_micros")) is int
        and plan["max_cost_micros"] > 0
        and type(plan.get("max_runtime_seconds")) is int
        and 1 <= plan["max_runtime_seconds"] <= 86400
        and isinstance(plan.get("model_options"), dict)
        and isinstance(plan.get("workload"), dict)
        and bool(plan["workload"])
        and (
            not plan["model_options"]
            if plan["workload"].get("kind") == "batch"
            else bool(plan["model_options"])
        )
        and (
            bool(plan.get("regions"))
            or isinstance(plan.get("region"), str)
            or valid_native_aws_capacity(plan)
        )
        and (
            "provider_probe" not in plan
            or valid_provider_probe(
                plan, profile.get("selector", profile.get("binding"))
            )
        )
    )


def valid_provider_probe(plan, target):
    """Only installed, account-bound Spot candidates may supply launch proof."""
    probes = plan.get("provider_probe")
    regions = plan.get("regions", [plan.get("region")])
    if (
        not isinstance(regions, list)
        or not 1 <= len(regions) <= 4
        or not isinstance(probes, list)
        or len(probes) != len(regions)
        or not isinstance(target, dict)
    ):
        return False
    names = [
        entry.get("region") if isinstance(entry, dict) else entry for entry in regions
    ]
    if any(
        not isinstance(name, str)
        or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", name)
        for name in names
    ) or len(set(names)) != len(names):
        return False
    account = target.get("aws_account_id")
    seen = set()
    for probe in probes:
        if not isinstance(probe, dict) or set(probe) != {
            "region",
            "image_id",
            "instance_type",
            "subnet_id",
            "security_group_ids",
            "instance_profile_arn",
        }:
            return False
        region = probe["region"]
        if not isinstance(region, str) or region not in names or region in seen:
            return False
        seen.add(region)
        if not all(
            isinstance(probe[key], str) and re.fullmatch(pattern, probe[key])
            for key, pattern in (
                ("image_id", r"ami-[a-f0-9]{8,17}"),
                ("instance_type", r"[a-z][a-z0-9-]*\.[a-z0-9]+"),
                ("subnet_id", r"subnet-[a-f0-9]{8,17}"),
                (
                    "instance_profile_arn",
                    rf"arn:aws:iam::{re.escape(str(account))}:instance-profile/[A-Za-z0-9+=,.@_/-]+",
                ),
            )
        ):
            return False
        groups = probe["security_group_ids"]
        if (
            not isinstance(groups, list)
            or not 1 <= len(groups) <= 5
            or any(not isinstance(group, str) for group in groups)
            or len(groups) != len(set(groups))
            or any(not re.fullmatch(r"sg-[a-f0-9]{8,17}", group) for group in groups)
        ):
            return False
    return seen == set(names)


def binding_for_registered_target(
    workspace, cluster, account, organization, membership=None, registration=None
):
    """Read the registration receipt, not a caller's mutable target description."""
    try:
        binding = json.loads(workspace.operation_request_json)
        references = json.loads(account.adp_credential_ids_json)
        external = cluster.actual_state_json["external_registration"]
        digest = hashlib.sha256(
            json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        shared = getattr(workspace, "shared_cluster_id", None) is not None
        if shared:
            from .registered_membership import registered_membership

            namespace_uid = registered_membership(
                workspace,
                cluster,
                membership,
                registration,
                binding=binding,
                digest=digest,
            )
        else:
            if membership is not None:
                raise ValueError("dedicated registration has shared membership")
            namespace_uid = external["namespace_uid"]
        if (
            workspace.org_id != organization.id
            or workspace.org_id != cluster.org_id
            or workspace.org_id != account.org_id
            or workspace.cluster_id != cluster.id
            or workspace.aws_account_id != account.id
            or (not shared and cluster.workspace_id != workspace.id)
            or workspace.status != "registered"
            or cluster.status != "registered"
            or cluster.cloud_provider != "aws"
            or account.provider != "aws"
            or account.status not in {"registered", "Active"}
            or binding["schema_version"] != 1
            or set(binding)
            != REGISTRATION_FIELDS | {"schema_version", "name", "cluster_name"}
            or workspace.name != binding["name"]
            or cluster.name != binding["cluster_name"]
            or not isinstance(references, list)
            or binding["credential_reference_id"] not in references
            or binding["aws_account_id"] != account.account_identifier
            or binding["cluster_arn"] != cluster.eks_cluster_arn
            or binding["endpoint"] != cluster.endpoint
            or binding["namespace"] != workspace.namespace_name
            or binding["namespace_uid"] != namespace_uid
            or binding["cluster_created_at"] != external["cluster_created_at"]
            or (not shared and external["binding_digest"] != digest)
            or binding["project_id"] is None
            or (
                not shared
                and account.cross_account_role_arn
                and account.cross_account_role_arn != binding["role_arn"]
            )
            or not binding["role_arn"].startswith(
                f"arn:aws:iam::{account.account_identifier}:role/"
            )
            or not organization.adp_org_id
            or not REGISTRATION_FIELDS <= binding.keys()
        ):
            raise ValueError("registered target binding changed")
        return binding
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        raise ValueError("registered target binding unavailable") from None


def render_registered_profiles(org_id, adp_org_id, profiles, *, workspaces=None):
    """Produce repeatable installation policy; no workspace-specific file edits."""
    if (
        not org_id
        or not adp_org_id
        or not isinstance(profiles, dict)
        or len(profiles) > 128
        or not isinstance(workspaces if workspaces is not None else {}, dict)
    ):
        raise ValueError("registered profile installation identity unavailable")
    for profile in profiles.values():
        if not valid_profile(profile):
            raise ValueError("registered profile configuration invalid")
    return (
        json.dumps(
            {
                "version": 1,
                "tenants": {
                    str(org_id): {
                        "adp_org_id": str(adp_org_id),
                        "workspaces": workspaces if workspaces is not None else {},
                        "registered_profiles": profiles,
                    }
                },
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        + "\n"
    )


def probe_registered_profiles(
    path,
    org_id,
    adp_org_id,
    binding,
    checks,
    *,
    required_checks=RUNTIME_CHECKS,
    profile_id=None,
):
    """Read-only execution-context eligibility; never predicts available GPU capacity."""
    missing = []
    if not isinstance(checks, dict):
        checks = {}
    missing.extend(name for name in required_checks if checks.get(name) is not True)
    if not path:
        return {
            "available": False,
            "profiles": [],
            "missing": ["installation", *missing],
        }
    try:
        with Path(path).open("rb") as source:
            raw = source.read(262145)
        if len(raw) > 262144:
            raise ValueError("oversize policy")
        policy = json.loads(raw)
        tenant = policy["tenants"][str(org_id)]
        if (
            policy["version"] != 1
            or set(policy) != {"version", "tenants"}
            or tenant["adp_org_id"] != str(adp_org_id)
            or not isinstance(tenant["registered_profiles"], dict)
            or len(tenant["registered_profiles"]) > 128
            or not isinstance(binding, dict)
            or not REGISTRATION_FIELDS <= binding.keys()
        ):
            raise ValueError("invalid installation or target")
        profiles = sorted(
            candidate_id
            for candidate_id, profile in tenant["registered_profiles"].items()
            if (profile_id is None or profile_id == candidate_id)
            and isinstance(profile, dict)
            and valid_profile(profile)
            and valid_binding({key: binding[key] for key in REGISTRATION_FIELDS})
            and matches_registered_target(profile, binding)
        )
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return {
            "available": False,
            "profiles": [],
            "missing": ["installation", *missing],
        }
    if not profiles:
        missing.insert(0, "registered_profile")
    return {
        "available": not missing,
        "profiles": profiles,
        "missing": missing,
    }


def installed_profile(path, org_id, adp_org_id, profile_id, binding):
    with Path(path).open("rb") as source:
        raw = source.read(262145)
    if len(raw) > 262144:
        raise ValueError("oversize installation")
    document = json.loads(raw)
    tenant = document["tenants"][str(org_id)]
    profile = tenant["registered_profiles"][profile_id]
    if (
        document["version"] != 1
        or tenant["adp_org_id"] != str(adp_org_id)
        or not valid_profile(profile)
        or not matches_registered_target(profile, binding)
    ):
        raise ValueError("installed profile changed")
    # Selectors describe reusable account/Product templates. Namespace authority
    # comes from the canonical registration receipt; fully bound profiles retain
    # their exact namespace. Bind before readiness hashes or request compilation
    # so every consumer observes the same workspace-specific profile.
    if "selector" in profile and "namespace" in profile["plan"]:
        profile["plan"]["namespace"] = binding["namespace"]
    return profile
