"""Explicit serving policy projection; no workload or credential defaults."""

import ipaddress
import importlib.util
import json
import re
from functools import lru_cache
from urllib.parse import urlsplit

from .config import MODULE, digest, require


@lru_cache(maxsize=1)
def registered_contract():
    """Load the pure shared validator from this checkout in a bare installer."""
    source = MODULE / "contracts/superplane_contracts/registered_profiles.py"
    spec = importlib.util.spec_from_file_location(
        "_installed_registration_contract", source
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.valid_profile


DIRECTORY = "/etc/superplane/controller-profiles"
FILENAME = "profiles.json"
PATH = DIRECTORY + "/" + FILENAME
MAX_POLICY_BYTES = 262144  # Match the API's mounted policy reader.
POLICY_ENV_CHUNK_BYTES = 65536  # Below Linux's per-string exec limit.
# Reject unexpected input before it can enter a rendered manifest or receipt.
# The pinned image remains authoritative for field values and plan semantics.
PROFILE_FIELDS = {
    "cluster_id",
    "cluster_arn",
    "endpoint",
    "namespace",
    "provider_account_id",
    "region",
    "image_id",
    "instance_type",
    "node_count",
    "disk_size",
    "instance_profile",
    "vpc_name",
    "security_group",
    "service_cidr",
    "certificate_authority",
    "workload",
    "model_options",
    "physical_gpus",
    "max_runtime_seconds",
    "max_cost_micros",
    "credential_reference",
    "serving_auth_contract",
}
GPU_PROFILE_FIELDS = (PROFILE_FIELDS - {"instance_type"}) | {
    "accelerators",
    "max_gpus_per_node",
    "cpus",
    "memory_gb",
}
# A bounded set of complete regional bindings replacing the single-region
# fields. Each entry names its own region, image, VPC, security group and
# node identity; SkyPilot -- not this installer or the executor -- selects
# among them. The workspace's own EKS cluster stays in the fixed region
# named by cluster_arn regardless of which entry is eventually used.
REGIONAL_BINDING_FIELDS = {
    "region",
    "image_id",
    "vpc_name",
    "security_group",
    "instance_profile",
}
REGIONAL_PROFILE_FIELDS = (GPU_PROFILE_FIELDS - REGIONAL_BINDING_FIELDS) | {"regions"}
REGIONAL_BINDING_FIELDS |= {"vpc_id", "security_group_id", "subnet_ids"}
REGISTRATION_FIELDS = {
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
SELECTOR_FIELDS = {
    "aws_account_id",
    "product_id",
    "project_id",
    "credential_reference_id",
    "role_arn",
}


def valid_registration_selector(selector):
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


def valid_registration_binding(binding):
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


def policy(env):
    value = env.get("controller_profiles")
    if value is None:
        return None
    require(
        isinstance(value, dict)
        and set(value) == {"version", "tenants"}
        and type(value["version"]) is int
        and value["version"] == 1
        and isinstance(value["tenants"], dict)
        and set(value["tenants"]) == {env.get("org_id")},
        "controller_profiles must name exactly this installation's domain organization",
    )
    tenant = value["tenants"][env["org_id"]]
    require(
        isinstance(tenant, dict)
        and set(tenant)
        in (
            {"adp_org_id", "workspaces"},
            {"adp_org_id", "workspaces", "registered_profiles"},
        )
        and tenant["adp_org_id"] == env.get("adp_org_id")
        and isinstance(tenant["workspaces"], dict)
        and (tenant["workspaces"] or tenant.get("registered_profiles")),
        "controller_profiles requires the canonical ADP organization and explicit workspaces",
    )
    registered = tenant.get("registered_profiles", {})
    require(
        isinstance(registered, dict) and len(registered) <= 128,
        "registered profiles must be a bounded installation policy",
    )
    for profile_id, profile in registered.items():
        if (
            isinstance(profile, dict)
            and isinstance(profile.get("plan"), dict)
            and (
                profile["plan"].get("provider") == "nebius"
                or profile["plan"].get("bootstrap_mode") == "skypilot-hybrid"
            )
        ):
            require(
                isinstance(profile_id, str)
                and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", profile_id)
                and registered_contract()(profile),
                "registered "
                + (
                    "Nebius"
                    if profile["plan"].get("provider") == "nebius"
                    else "AWS hybrid"
                )
                + " profile must bind an exact shared capacity contract to one Product target",
            )
            continue
        require(
            isinstance(profile_id, str)
            and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", profile_id)
            and isinstance(profile, dict)
            and set(profile) in ({"binding", "plan"}, {"selector", "plan"})
            and (
                valid_registration_selector(profile["selector"])
                if "selector" in profile
                else valid_registration_binding(profile["binding"])
            )
            and isinstance(profile["plan"], dict)
            and profile["plan"].get("provider") == "aws"
            and profile["plan"].get("spot") is True
            and all(
                type(profile["plan"].get(key)) is int and profile["plan"][key] > 0
                for key in (
                    "node_count",
                    "physical_gpus",
                    "max_cost_micros",
                    "max_runtime_seconds",
                )
            )
            and profile["plan"]["node_count"] <= 8
            and profile["plan"]["physical_gpus"] <= 8
            and profile["plan"]["max_runtime_seconds"] <= 86400
            and isinstance(profile["plan"].get("model_options"), dict)
            and isinstance(profile["plan"].get("workload"), dict)
            and bool(profile["plan"]["workload"])
            and (
                not profile["plan"]["model_options"]
                if profile["plan"]["workload"].get("kind") == "batch"
                else bool(profile["plan"]["model_options"])
            )
            and (
                bool(profile["plan"].get("regions"))
                or isinstance(profile["plan"].get("region"), str)
            ),
            "registered profile must bind a complete Spot plan to one Product target",
        )
    for workspace_id, profiles in tenant["workspaces"].items():
        require(
            isinstance(workspace_id, str)
            and re.fullmatch(
                r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", workspace_id
            )
            and isinstance(profiles, dict)
            and profiles,
            "controller_profiles requires workspace UUIDs and nonempty profile maps",
        )
        for profile_id, profile in profiles.items():
            require(
                isinstance(profile_id, str)
                and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", profile_id)
                and isinstance(profile, dict)
                and (set(profile) - {"network_probe", "node_bootstrap"})
                in (
                    PROFILE_FIELDS,
                    GPU_PROFILE_FIELDS,
                    REGIONAL_PROFILE_FIELDS,
                    REGIONAL_PROFILE_FIELDS | {"network"},
                ),
                "controller_profiles has an invalid profile identity",
            )
            if "node_bootstrap" in profile:
                native = profile["node_bootstrap"]
                # Keep the local installer dependency-light. The pinned image's
                # build_deployment_preview below applies the canonical native
                # validator, including the closed runtime manifest and digests.
                require(
                    "regions" in profile
                    and "network" in profile
                    and isinstance(native, dict)
                    and set(native)
                    == {
                        "version",
                        "runtime_manifest",
                        "bootstrap_wrapper_sha256",
                        "probe_wrapper_sha256",
                    }
                    and type(native["version"]) is int
                    and native["version"] == 1
                    and isinstance(native["runtime_manifest"], dict)
                    and all(
                        isinstance(native[key], str)
                        and re.fullmatch(r"[a-f0-9]{64}", native[key])
                        for key in (
                            "bootstrap_wrapper_sha256",
                            "probe_wrapper_sha256",
                        )
                    ),
                    "node_bootstrap requires a closed native descriptor and regional network profile",
                )
            if "regions" in profile:
                require(
                    isinstance(profile["regions"], list)
                    and 1 <= len(profile["regions"]) <= 4
                    and all(
                        isinstance(entry, dict)
                        and set(entry) == REGIONAL_BINDING_FIELDS
                        and all(
                            isinstance(entry[key], str)
                            for key in entry
                            if key != "subnet_ids"
                        )
                        and isinstance(entry["subnet_ids"], list)
                        and 1 <= len(entry["subnet_ids"]) <= 4
                        and all(
                            isinstance(s, str)
                            and re.fullmatch(r"subnet-[a-f0-9]{8,17}", s)
                            for s in entry["subnet_ids"]
                        )
                        and re.fullmatch(r"vpc-[a-f0-9]{8,17}", entry["vpc_id"])
                        and re.fullmatch(
                            r"sg-[a-f0-9]{8,17}", entry["security_group_id"]
                        )
                        for entry in profile["regions"]
                    )
                    and len({entry["region"] for entry in profile["regions"]})
                    == len(profile["regions"])
                    and len({entry["image_id"] for entry in profile["regions"]})
                    == len(profile["regions"]),
                    "controller_profiles regional bindings must be a bounded set of "
                    "distinct regions with distinct, region-scoped image IDs",
                )
            workload = profile.get("workload", {})
            if "network_probe" in profile:
                probe = profile["network_probe"]
                require(
                    isinstance(probe, dict)
                    and set(probe)
                    == {
                        "version",
                        "service_name",
                        "namespace",
                        "service_uid",
                        "port",
                        "cidrs",
                    }
                    and type(probe["version"]) is int
                    and probe["version"] == 1
                    and probe["namespace"] == profile["namespace"]
                    and isinstance(probe["service_name"], str)
                    and re.fullmatch(
                        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", probe["service_name"]
                    )
                    and isinstance(probe["service_uid"], str)
                    and re.fullmatch(r"[a-zA-Z0-9-]{1,128}", probe["service_uid"])
                    and type(probe["port"]) is int
                    and 1 <= probe["port"] <= 65535
                    and isinstance(probe["cidrs"], list)
                    and 1 <= len(probe["cidrs"]) <= 4
                    and isinstance(workload, dict)
                    and workload.get("kind") == "batch"
                    and workload.get("command")
                    == ["python3", "-m", "superplane_executor.network_workload_probe"]
                    and workload.get("args") == [],
                    "network_probe requires an explicit bound Service and probe command",
                )
                try:
                    service_network = ipaddress.ip_network(
                        profile["service_cidr"], strict=True
                    )
                    ranges = [
                        ipaddress.ip_network(c, strict=True) for c in probe["cidrs"]
                    ]
                    valid = len(set(ranges)) == len(ranges) and all(
                        c.subnet_of(service_network) for c in ranges
                    )
                except (ValueError, TypeError):
                    valid = False
                require(
                    valid,
                    "network_probe addresses must remain inside the cluster Service CIDR",
                )
            require(
                isinstance(workload, dict)
                and set(workload)
                == {
                    "kind",
                    "image",
                    "command",
                    "args",
                    "gpu_count",
                    "cpu",
                    "memory",
                    "port",
                    "auth_secret",
                }
                and workload.get("kind") in {"serving", "batch"}
                and isinstance(workload.get("image"), str)
                and re.fullmatch(
                    r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", workload["image"]
                )
                and (
                    (
                        workload["kind"] == "serving"
                        and profile.get("serving_auth_contract")
                        == "superplane-token-file-header-v1"
                        and isinstance(workload.get("auth_secret"), str)
                        and re.fullmatch(
                            r"[a-z][a-z0-9-]{0,62}", workload["auth_secret"]
                        )
                    )
                    or (
                        workload["kind"] == "batch"
                        and workload["auth_secret"] is None
                        and workload["port"] is None
                        and profile["serving_auth_contract"] is None
                    )
                ),
                "Profiles require an immutable image; serving requires workspace authentication and batch cannot expose an endpoint",
            )
            require(
                isinstance(profile.get("credential_reference"), dict)
                and set(profile["credential_reference"])
                == {"credential_id", "credential_service", "credential_label"}
                and isinstance(profile.get("model_options"), dict)
                and set(profile["model_options"])
                == (
                    set()
                    if workload["kind"] == "batch"
                    else {
                        "model_name",
                        "precision",
                        "serving_framework",
                        "replicas",
                        "gpu_per_replica",
                        "tensor_parallel_size",
                        "max_model_len",
                    }
                ),
                "Profiles accept only opaque credential references and documented model options",
            )
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    require(
        len(encoded.encode()) <= MAX_POLICY_BYTES,
        "controller_profiles exceeds the API policy bound (256 KiB)",
    )
    return encoded


def policy_environment(encoded):
    """Transport supported policies without one oversized process environment value."""
    require(
        len(encoded.encode()) <= MAX_POLICY_BYTES, "Profile policy exceeds API bound"
    )
    if len(encoded.encode()) <= POLICY_ENV_CHUNK_BYTES:
        return {"SUPERPLANE_INSTALLATION_PROFILES": encoded}
    # policy() emits ASCII JSON, including escaped non-ASCII field values.
    require(encoded.isascii(), "Profile transport requires canonical ASCII JSON")
    chunks = [
        encoded[i : i + POLICY_ENV_CHUNK_BYTES]
        for i in range(0, len(encoded), POLICY_ENV_CHUNK_BYTES)
    ]
    return {
        "SUPERPLANE_INSTALLATION_PROFILE_CHUNKS": str(len(chunks)),
        **{
            f"SUPERPLANE_INSTALLATION_PROFILE_{i}": value
            for i, value in enumerate(chunks)
        },
    }


def validate_profiles(env, *, control_plane_only):
    encoded = policy(env)
    require(
        control_plane_only or encoded is not None,
        "Full installation requires explicit controller_profiles; management-only may omit serving policy",
    )
    if encoded is not None and not control_plane_only:
        tenant = env["controller_profiles"]["tenants"][env["org_id"]]
        require(
            env["workspace_id"] in tenant["workspaces"]
            or bool(tenant.get("registered_profiles")),
            "controller_profiles must include the selected workspace or registered profiles",
        )
        expected = {
            "cluster_id": env["cluster_id"],
            "cluster_arn": f"arn:aws:eks:{env['region']}:{env['account_id']}:cluster/{env['workspace_cluster']}",
            "namespace": env["workspace_namespace"],
            "provider_account_id": env["account_id"],
        }
        for profile in selected_profiles(env).values():
            # The EKS control plane's own region is always the installation's
            # region above. A regional profile's compute "regions" name where
            # SkyPilot may place machines, which is a separate, bounded choice
            # checked by REGIONAL_BINDING_FIELDS validation above -- not here.
            checks = (
                expected
                if "regions" in profile
                else {**expected, "region": env["region"]}
            )
            require(
                all(profile[key] == value for key, value in checks.items()),
                "Selected controller profile does not match the installation workspace target",
            )


def selected_profiles(env):
    return env["controller_profiles"]["tenants"][env["org_id"]]["workspaces"].get(
        env["workspace_id"], {}
    )


def verify_cluster_profiles(env, cluster):
    """Bind policy to the independently queried selected EKS cluster before writes."""
    validate_profiles(env, control_plane_only=False)
    for profile in selected_profiles(env).values():
        require(
            profile["cluster_arn"] == cluster.get("arn")
            and profile["endpoint"] == cluster.get("endpoint")
            and profile["certificate_authority"]
            == cluster.get("certificateAuthority", {}).get("data"),
            "Selected controller profile endpoint or public CA differs from the observed workspace cluster",
        )


def projection(env):
    encoded = policy(env)
    if encoded is None:
        return None
    sha = digest(env["controller_profiles"])
    return {
        "name": "superplane-controller-profiles-" + sha[:16],
        "sha256": sha,
        "content": encoded,
    }


# Runs only inside the pinned API image during authorized preflight/verification.
# The maintained builder checks the complete closed profile/plan contract,
# including real CA decoding, resource bounds and the exact serving invocation.
# This is syntax/configuration evidence, not canonical database binding or serving
# readiness, which require an actual approved API request and provider execution.
VERIFY_PROGRAM = """import hashlib,json,os
from pathlib import Path
from app.services.registered_profiles import valid_profile
from superplane_executor.deployment_plan import BATCH_FIELDS,build_deployment_preview
path=os.environ.get("SUPERPLANE_CONTROLLER_PROFILES_FILE")
if path:
    with Path(path).open("rb") as source: raw=source.read(262145)
elif "SUPERPLANE_INSTALLATION_PROFILE_CHUNKS" in os.environ:
    count=int(os.environ["SUPERPLANE_INSTALLATION_PROFILE_CHUNKS"])
    assert 1<=count<=4
    chunks=[os.environ["SUPERPLANE_INSTALLATION_PROFILE_"+str(i)].encode() for i in range(count)]
    assert all(0<len(chunk)<=65536 for chunk in chunks)
    raw=b"".join(chunks)
else: raw=os.environ["SUPERPLANE_INSTALLATION_PROFILES"].encode()
assert len(raw)<=262144
document=json.loads(raw)
assert set(document)=={"version","tenants"} and document["version"]==1
count=0
for org_id,tenant in document["tenants"].items():
    assert set(tenant) in ({"adp_org_id","workspaces"},{"adp_org_id","workspaces","registered_profiles"}) and tenant["adp_org_id"]
    for workspace_id,profiles in tenant["workspaces"].items():
        for profile_id,profile in profiles.items():
            target={key:profile[key] for key in ("cluster_id","cluster_arn","endpoint","namespace","provider_account_id")}
            kind=profile["workload"]["kind"]
            batch={key:profile["workload"][key] for key in BATCH_FIELDS} if kind=="batch" else None
            build_deployment_preview(org_id=org_id,workspace_id=workspace_id,request_id="67f38780-b5ca-5d73-99a3-3e91f43540cd",profile_id=profile_id,profile=profile,target=target,name="installation-validation",model_options=profile["model_options"],workload_kind=kind,batch_options=batch)
            count+=1
    for profile in tenant.get("registered_profiles",{}).values():
        assert valid_profile(profile)
        count+=1
assert count>0
encoded=json.dumps(document,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
print(json.dumps({"sha256":hashlib.sha256(encoded).hexdigest(),"profiles":count,"validated":True,"workload_ready":False}))
"""


def verify_result(result, env):
    expected = projection(env)
    tenant = env["controller_profiles"]["tenants"][env["org_id"]]
    profile_count = sum(len(profiles) for profiles in tenant["workspaces"].values())
    profile_count += len(tenant.get("registered_profiles", {}))
    require(
        isinstance(result, dict)
        and result.get("validated") is True
        and result.get("sha256") == expected["sha256"]
        and type(result.get("profiles")) is int
        and result["profiles"] == profile_count
        and result.get("workload_ready") is False,
        "Pinned API image did not validate the exact installed controller profiles",
    )
    return result
