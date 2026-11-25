"""Check selected Nebius capacity before SkyPilot creates an SG, disk or VM."""

import hashlib
import json
from pathlib import Path
import re
import time

import yaml

BINDING = "superplane_binding"
FIELDS = {
    "capacity",
    "org",
    "workspace",
    "operation",
    "allocation",
    "credential",
    "tenant",
    "project",
    "region",
    "node-count",
    "max-gpus-per-node",
    "disk-gb",
    "spot-only",
    "deadline",
    "cpus",
    "memory-gb",
}


def require(value):
    if not value:
        raise ValueError(
            "Nebius selected resources differ from the approved allocation"
        )


def binding(labels, cloud_name):
    require(isinstance(labels, dict))
    values = {
        k.removeprefix("superplane-"): v
        for k, v in labels.items()
        if k.startswith("superplane-")
    }
    require(
        set(values) in (FIELDS, FIELDS | {"accelerators"})
        and all(isinstance(v, str) for v in values.values())
    )
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", values["org"]))
    for field in ("workspace", "operation", "allocation", "credential"):
        require(
            re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                values[field],
            )
        )
    for field, prefix in (("tenant", "tenant"), ("project", "project")):
        require(re.fullmatch(prefix + r"-[a-zA-Z0-9]{8,64}", values[field]))
    name = (
        "sp-"
        + hashlib.sha256(
            json.dumps(
                [values["org"], values["workspace"], values["allocation"]]
            ).encode()
        ).hexdigest()[:32]
    )
    require(values["capacity"] == name)
    require(cloud_name == name + "-" + hashlib.sha256(name.encode()).hexdigest()[:8])
    require(re.fullmatch(r"[a-z]{2}-[a-z]+[0-9]", values["region"]))
    require(values["spot-only"] in {"true", "false"})
    for key, low, high in (
        ("node-count", 1, 8),
        ("max-gpus-per-node", 1, 8),
        ("disk-gb", 20, 2048),
        ("cpus", 1, 1024),
        ("memory-gb", 1, 16384),
    ):
        require(re.fullmatch(r"[1-9][0-9]*", values[key]))
        require(low <= int(values[key]) <= high)
    require(re.fullmatch(r"[1-9][0-9]{0,11}", values["deadline"]))
    require(time.time() < int(values["deadline"]) <= time.time() + 86400)
    return values


def verify(region, cloud_name, config, identity, resources_for_instance=None):
    """Pure configuration checks plus one current provider identity read."""
    provider = config.provider_config
    node = config.node_config
    values = binding(provider.get(BINDING), cloud_name)
    require(region == values["region"] == provider.get("region"))
    require(provider.get("project_id") == values["project"])
    require(provider.get("use_static_ip_address") is False)
    require(provider.get("use_internal_ips") is False)
    require(type(config.count) is int and config.count == int(values["node-count"]))
    require(
        type(node.get("DiskSize")) is int and node["DiskSize"] == int(values["disk-gb"])
    )
    # MEDIUM maps to NETWORK_SSD with exact GiB; HIGH/LOW silently round by93GiB.
    require(str(node.get("disk_tier")) == "DiskTier.MEDIUM")
    require(
        type(node.get("use_spot")) is bool
        and node["use_spot"] == (values["spot-only"] == "true")
    )
    require(node.get("filesystems") in (None, []))
    require(str(node.get("network_tier")) in {"NetworkTier.STANDARD"})
    if "accelerators" in values:
        choices = json.loads(values["accelerators"])
        require(isinstance(choices, list) and bool(choices))
        require(
            all(
                isinstance(choice, str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}:[1-8]", choice)
                for choice in choices
            )
        )
        if resources_for_instance is None:
            from sky.clouds import Nebius

            def resources_for_instance(instance_type):
                return (
                    Nebius.get_accelerators_from_instance_type(instance_type),
                    *Nebius.get_vcpus_mem_from_instance_type(instance_type),
                )

        accelerators, cpus, memory = resources_for_instance(
            node.get("InstanceType", "")
        )
        require(isinstance(accelerators, dict) and len(accelerators) == 1)
        family, count = next(iter(accelerators.items()))
        require(
            f"{family}:{int(count)}" in choices
            and 1 <= count <= int(values["max-gpus-per-node"])
        )
        require(cpus >= int(values["cpus"]) and memory >= int(values["memory-gb"]))
    else:
        # Existing approved requests predate the accelerator-choice label.
        preset = re.fullmatch(
            r"gpu-h100-sxm_([1-8])gpu-([1-9][0-9]*)vcpu-([1-9][0-9]*)gb",
            node.get("InstanceType", ""),
        )
        require(preset is not None)
        require(int(preset[1]) == int(values["max-gpus-per-node"]))
        require(
            int(preset[2]) >= int(values["cpus"])
            and int(preset[3]) >= int(values["memory-gb"])
        )
    # No fabric is requested by this path; the operation owns ordinary nodes.
    group = provider.get("security_group")
    require(
        isinstance(group, dict)
        and set(group)
        in (
            {"GroupName", "ManagedBySkyPilot"},
            {"GroupName", "ManagedBySkyPilot", "GroupId"},
        )
    )
    require(
        group["GroupName"] == "sky-sg-" + cloud_name
        and group["ManagedBySkyPilot"] is True
    )
    current = identity()
    require(current.get("provider") == "nebius" and current.get("configured") is True)
    require(current.get("credential_id") == values["credential"])
    require(
        current.get("tenant_id") == values["tenant"]
        and current.get("project_id") == values["project"]
        and current.get("region") == region
    )
    return values


def install():
    from sky.provision import nebius
    from sky.provision.nebius import config as config_module, instance
    from sky.utils import common_utils

    if getattr(nebius.bootstrap_instances, "_superplane_nebius_guard", False):
        return
    original_template = common_utils.fill_template
    original_bootstrap = config_module.bootstrap_instances
    original_run = instance.run_instances

    def fill_template(template_ref, variables, output_path):
        if Path(template_ref).name != "nebius-ray.yml.j2":
            return original_template(template_ref, variables, output_path)
        # The pinned upstream template omits labels and ProvisionConfig.tags is
        # always empty. Preserve the reviewed labels in the provider document.
        binding(variables.get("labels"), variables.get("cluster_name_on_cloud"))
        result = original_template(template_ref, variables, output_path)
        path = Path(output_path)
        document = yaml.safe_load(path.read_text())
        require(document["cluster_name"] == variables["cluster_name_on_cloud"])
        require(BINDING not in document["provider"])
        document["provider"][BINDING] = dict(variables["labels"])
        path.write_text(yaml.safe_dump(document))
        return result

    def identity():
        from nebius_backend import Provider
        from sky import skypilot_config

        current = Provider().identity()
        require(
            skypilot_config.get_effective_region_config(
                cloud="nebius",
                region=current["region"],
                keys=("fabric",),
                default_value=None,
            )
            is None
        )
        return current

    def bootstrap(region, cluster_name, config):
        verify(region, cluster_name, config, identity)
        return original_bootstrap(region, cluster_name, config)

    def run(region, cluster_name, cluster_name_on_cloud, config):
        verify(region, cluster_name_on_cloud, config, identity)
        values = config.provider_config[BINDING]
        require(cluster_name == values["superplane-capacity"])
        return original_run(region, cluster_name, cluster_name_on_cloud, config)

    bootstrap._superplane_nebius_guard = True
    run._superplane_nebius_guard = True
    common_utils.fill_template = fill_template
    nebius.bootstrap_instances = config_module.bootstrap_instances = bootstrap
    nebius.run_instances = instance.run_instances = run
