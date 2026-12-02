"""Reject changed Nebius selections before either provisioning entrypoint runs."""

import hashlib
import json
import sys
import time
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from installation import skypilot_nebius_guard as guard


def fixture():
    values = {
        "org": "synthetic",
        "workspace": "00000000-0000-0000-0000-000000000001",
        "operation": "00000000-0000-0000-0000-000000000002",
        "allocation": "00000000-0000-0000-0000-000000000003",
        "credential": "00000000-0000-0000-0000-000000000004",
        "tenant": "tenant-fixture0001",
        "project": "project-fixture0001",
        "region": "eu-north1",
        "node-count": "2",
        "max-gpus-per-node": "1",
        "disk-gb": "100",
        "spot-only": "false",
        "cpus": "16",
        "memory-gb": "64",
        "deadline": str(int(time.time()) + 600),
    }
    values["capacity"] = (
        "sp-"
        + hashlib.sha256(
            json.dumps(
                [values["org"], values["workspace"], values["allocation"]]
            ).encode()
        ).hexdigest()[:32]
    )
    cloud = (
        values["capacity"]
        + "-"
        + hashlib.sha256(values["capacity"].encode()).hexdigest()[:8]
    )
    labels = {"superplane-" + key: value for key, value in values.items()}
    config = SimpleNamespace(
        count=2,
        tags={},
        provider_config={
            guard.BINDING: labels,
            "region": "eu-north1",
            "project_id": values["project"],
            "use_static_ip_address": False,
            "use_internal_ips": False,
            "security_group": {
                "GroupName": "sky-sg-" + cloud,
                "ManagedBySkyPilot": True,
            },
        },
        node_config={
            "DiskSize": 100,
            "disk_tier": "DiskTier.MEDIUM",
            "use_spot": False,
            "filesystems": [],
            "network_tier": "NetworkTier.STANDARD",
            "InstanceType": "gpu-h100-sxm_1gpu-16vcpu-200gb",
        },
    )
    identity = {
        "provider": "nebius",
        "configured": True,
        "credential_id": values["credential"],
        "tenant_id": values["tenant"],
        "project_id": values["project"],
        "region": values["region"],
    }
    return cloud, config, identity


@pytest.mark.parametrize("spot", [False, True])
def test_exact_selection_passes_with_either_explicit_spot_choice(spot):
    cloud, config, current = fixture()
    config.node_config["use_spot"] = spot
    config.provider_config[guard.BINDING]["superplane-spot-only"] = str(spot).lower()
    result = guard.verify("eu-north1", cloud, config, lambda: current)
    assert result["project"] == current["project_id"]
    assert config.tags == {}  # Pinned SkyPilot drops task labels here.


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "unknown_label",
        "allocation",
        "cloud",
        "deadline",
        "region",
        "project",
        "identity",
        "tenant",
        "credential",
        "static_ip",
        "count",
        "spot",
        "disk",
        "disk_rounding",
        "filesystems",
        "fabric",
        "gpu",
        "cpu",
        "memory",
        "othergpu",
        "byo_sg",
        "foreign_sg",
        "private",
    ],
)
def test_invalid_selected_capacity_never_reaches_original_effect(fault):
    cloud, c, current = fixture()
    labels = c.provider_config[guard.BINDING]
    if fault == "missing":
        c.provider_config.pop(guard.BINDING)
    elif fault == "unknown_label":
        labels["superplane-unknown"] = "x"
    elif fault == "allocation":
        labels["superplane-allocation"] = "00000000-0000-0000-0000-000000000009"
    elif fault == "cloud":
        cloud += "foreign"
    elif fault == "deadline":
        labels["superplane-deadline"] = "1"
    elif fault == "region":
        c.provider_config["region"] = "eu-west1"
    elif fault == "project":
        c.provider_config["project_id"] = "project-another0001"
    elif fault == "identity":
        current["region"] = "eu-west1"
    elif fault == "tenant":
        current["tenant_id"] = "tenant-another0001"
    elif fault == "credential":
        current["credential_id"] = "00000000-0000-0000-0000-000000000009"
    elif fault == "static_ip":
        c.provider_config["use_static_ip_address"] = True
    elif fault == "count":
        c.count = 3
    elif fault == "spot":
        c.node_config["use_spot"] = True
    elif fault == "disk":
        c.node_config["DiskSize"] = 200
    elif fault == "disk_rounding":
        c.node_config["disk_tier"] = "DiskTier.HIGH"
    elif fault == "filesystems":
        c.node_config["filesystems"] = [{"filesystem_id": "foreign"}]
    elif fault == "fabric":
        c.node_config["network_tier"] = "NetworkTier.BEST"
    elif fault == "gpu":
        c.node_config["InstanceType"] = "gpu-h100-sxm_8gpu-128vcpu-1600gb"
    elif fault == "cpu":
        c.node_config["InstanceType"] = "gpu-h100-sxm_1gpu-8vcpu-200gb"
    elif fault == "memory":
        c.node_config["InstanceType"] = "gpu-h100-sxm_1gpu-16vcpu-32gb"
    elif fault == "othergpu":
        c.node_config["InstanceType"] = "gpu-a100-sxm_1gpu-16vcpu-200gb"
    elif fault == "byo_sg":
        c.provider_config["security_group"]["ManagedBySkyPilot"] = False
    elif fault == "foreign_sg":
        c.provider_config["security_group"]["GroupName"] = "foreign"
    elif fault == "private":
        c.provider_config["use_internal_ips"] = True
    with pytest.raises(ValueError):
        guard.verify("eu-north1", cloud, c, lambda: current)


def test_template_propagation_and_both_effect_hooks_recheck_before_call(
    monkeypatch, tmp_path
):
    cloud, c, current = fixture()
    effects = []
    modules = {
        name: ModuleType(name)
        for name in [
            "sky",
            "sky.provision",
            "sky.provision.nebius",
            "sky.provision.nebius.config",
            "sky.provision.nebius.instance",
            "sky.utils",
            "sky.utils.common_utils",
            "sky.skypilot_config",
            "nebius_backend",
        ]
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    for name, module in modules.items():
        if "." in name:
            parent, attribute = name.rsplit(".", 1)
            setattr(modules[parent], attribute, module)

    def template(ref, variables, output_path):
        with open(output_path, "w") as out:
            yaml.safe_dump({"cluster_name": cloud, "provider": {}}, out)

    common = modules["sky.utils.common_utils"]
    common.fill_template = template

    def bootstrap(*args):
        effects.append("security-group")

    def run(*args):
        effects.append("instance-and-managed-disk")

    config = modules["sky.provision.nebius.config"]
    config.bootstrap_instances = bootstrap
    instance = modules["sky.provision.nebius.instance"]
    instance.run_instances = run
    nebius = modules["sky.provision.nebius"]
    nebius.bootstrap_instances = bootstrap
    nebius.run_instances = run
    modules["nebius_backend"].Provider = lambda: SimpleNamespace(
        identity=lambda: current
    )
    modules["sky.skypilot_config"].get_effective_region_config = lambda **kwargs: None
    guard.install()
    installed = nebius.bootstrap_instances
    guard.install()
    assert nebius.bootstrap_instances is installed
    output = tmp_path / "node.yaml"
    common.fill_template(
        "nebius-ray.yml.j2",
        {"labels": c.provider_config[guard.BINDING], "cluster_name_on_cloud": cloud},
        str(output),
    )
    assert (
        yaml.safe_load(output.read_text())["provider"][guard.BINDING]
        == c.provider_config[guard.BINDING]
    )
    nebius.bootstrap_instances("eu-north1", cloud, c)
    nebius.run_instances(
        "eu-north1", c.provider_config[guard.BINDING]["superplane-capacity"], cloud, c
    )
    assert effects == ["security-group", "instance-and-managed-disk"]
    effects.clear()
    c.node_config["InstanceType"] = "gpu-h100-sxm_8gpu-128vcpu-1600gb"
    for call, args in [
        (config.bootstrap_instances, ("eu-north1", cloud, c)),
        (
            instance.run_instances,
            (
                "eu-north1",
                c.provider_config[guard.BINDING]["superplane-capacity"],
                cloud,
                c,
            ),
        ),
    ]:
        with pytest.raises(ValueError):
            call(*args)
    assert effects == []


@pytest.mark.parametrize("count", [1, 4, 8])
def test_node_count_is_checked_against_request_instead_of_two_node_scenario(count):
    cloud, config, current = fixture()
    config.count = count
    config.provider_config[guard.BINDING]["superplane-node-count"] = str(count)
    assert guard.verify("eu-north1", cloud, config, lambda: current)[
        "node-count"
    ] == str(count)


def test_gpu_choices_use_skypilot_catalogue_for_selected_machine():
    cloud, config, current = fixture()
    config.provider_config[guard.BINDING]["superplane-accelerators"] = (
        '["H100:1","A100:1"]'
    )
    config.node_config["InstanceType"] = "selected-catalogue-machine"
    guard.verify(
        "eu-north1",
        cloud,
        config,
        lambda: current,
        lambda instance: ({"A100": 1}, 16, 200),
    )
    with pytest.raises(ValueError):
        guard.verify(
            "eu-north1",
            cloud,
            config,
            lambda: current,
            lambda instance: ({"L40S": 1}, 16, 200),
        )
