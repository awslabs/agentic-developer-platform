"""Pinned SkyPilot backend guard, mounted as sitecustomize in every child process.

AWS RunInstances otherwise tags only instances in SkyPilot 0.12.0. Propagate the
allocation tags in the same provider call to independently billable attachments,
so an interrupted launch still leaves discoverable volumes and interfaces.
"""

import json
import os
from pathlib import Path
import re
import time

import yaml


NATIVE_RSYNC_BOOTCMD = [
    "cloud-init-per",
    "instance",
    "superplane-rsync",
    "dnf",
    "-y",
    "install",
    "rsync",
]


def install_process_scan_retry():
    """Retry transient procfs exec/UID races without hiding inaccessible children."""
    import psutil
    from psutil import _pslinux

    original = _pslinux.ppid_map
    if getattr(original, "_superplane_scan_retry", False):
        return

    def ppid_map():
        for attempt in range(11):
            try:
                return original()
            except (PermissionError, psutil.AccessDenied):
                if attempt == 10:
                    raise
                time.sleep(0.05)

    ppid_map._superplane_scan_retry = True
    _pslinux.ppid_map = ppid_map


def linux_process_children(parent, recursive=False):
    """Read the selected process tree without inspecting unrelated processes.

    Linux exposes children per thread, so reading only the main thread can miss
    subprocesses launched by SkyPilot's SSH thread pool. Actual descendant
    access failures remain fatal; only processes/threads that exited are skipped.
    """
    import psutil
    from psutil import _pslinux

    parent._raise_if_pid_reused()
    root_created = psutil.Process(parent.pid).create_time()
    root = Path(_pslinux.get_procfs_path())
    result = []
    seen = {parent.pid}
    stack = [parent]
    while stack:
        process = stack.pop()
        try:
            process._raise_if_pid_reused()
            task_dir = root / str(process.pid) / "task"
            tids = list(task_dir.iterdir())
            child_pids = set()
            for task in tids:
                if not task.name.isdecimal():
                    continue
                try:
                    child_pids.update(
                        int(pid) for pid in (task / "children").read_text().split()
                    )
                except (FileNotFoundError, ProcessLookupError):
                    continue
            process._raise_if_pid_reused()
        except (FileNotFoundError, ProcessLookupError, psutil.NoSuchProcess):
            if process is parent:
                raise psutil.NoSuchProcess(parent.pid) from None
            continue
        for pid in sorted(child_pids):
            if pid in seen:
                continue
            try:
                child = psutil.Process(pid)
                # Revalidate the edge and age after the procfs snapshot. Never
                # signal an unrelated replacement PID or a reparented process.
                if child.ppid() != process.pid or child.create_time() < root_created:
                    continue
                process._raise_if_pid_reused()
                child._raise_if_pid_reused()
            except psutil.NoSuchProcess:
                continue
            seen.add(pid)
            result.append(child)
            if recursive:
                stack.append(child)
    parent._raise_if_pid_reused()
    return result


def install_process_children_fallback():
    """Keep psutil's normal path, but isolate procfs denial to the requested tree."""
    import psutil

    original = psutil.Process.children
    if getattr(original, "_superplane_children_fallback", False):
        return

    def children(self, recursive=False):
        try:
            return original(self, recursive=recursive)
        except (PermissionError, psutil.AccessDenied):
            return linux_process_children(self, recursive=recursive)

    children._superplane_children_fallback = True
    psutil.Process.children = children


def prepare_native_file_transfer(client, parameters):
    """Install the vendor image's missing rsync before cloud-init creates SSH users."""
    labels = {
        tag["Key"]: tag["Value"]
        for spec in parameters.get("TagSpecifications", [])
        if spec["ResourceType"] == "instance"
        for tag in spec.get("Tags", [])
    }
    if (
        labels.get("superplane-spot-only") != "true"
        or "superplane-approved-regions" not in labels
    ):
        return
    # The caller has already verified the exact account, selected regional AMI,
    # node profile, network, disk and Spot contract. Only the official native
    # image needs this preparation; prepared/custom images remain untouched.
    images = client.describe_images(ImageIds=[parameters["ImageId"]])["Images"]
    if len(images) != 1 or images[0].get("ImageId") != parameters["ImageId"]:
        raise ValueError("native bootstrap image identity unavailable")
    image = images[0]
    if image.get("OwnerId") != "602401143452" or not re.fullmatch(
        r"amazon-eks-node-al2023-x86_64-nvidia-[0-9]+\.[0-9]+-v[0-9]{8}",
        image.get("Name", ""),
    ):
        return
    if image.get("Architecture") != "x86_64" or image.get("State") != "available":
        raise ValueError("native bootstrap image is not available")
    raw = parameters.get("UserData")
    if (
        not isinstance(raw, str)
        or not raw.startswith("#cloud-config\n")
        or len(raw.encode()) > 16384
    ):
        raise ValueError("native bootstrap requires bounded SkyPilot cloud-config")
    try:
        config = yaml.safe_load(raw)
    except yaml.YAMLError:
        raise ValueError("native bootstrap cloud-config is invalid") from None
    # SkyPilot 0.12 creates its dedicated default SSH user in users-groups,
    # after bootcmd. A late runcmd/task setup would race internal_file_mounts.
    if (
        not isinstance(config, dict)
        or not isinstance(config.get("users"), list)
        or len(config["users"]) != 1
        or not isinstance(config["users"][0], dict)
        or config["users"][0].get("name") != "ubuntu"
        or not isinstance(config.get("bootcmd", []), list)
    ):
        raise ValueError("native bootstrap SSH user or boot order is unsupported")
    commands = config.get("bootcmd", [])
    config["bootcmd"] = [
        NATIVE_RSYNC_BOOTCMD,
        *[c for c in commands if c != NATIVE_RSYNC_BOOTCMD],
    ]
    rendered = "#cloud-config\n" + yaml.safe_dump(config, sort_keys=False)
    if len(rendered.encode()) > 16384:
        raise ValueError("native bootstrap cloud-config exceeds EC2 limit")
    parameters["UserData"] = rendered


def prepare_instances(parameters):
    specs = parameters.setdefault("TagSpecifications", [])
    instances = [s for s in specs if s["ResourceType"] == "instance"]
    if len(instances) != 1:
        raise ValueError("one governed instance tag set required")
    pairs = instances[0].get("Tags", [])
    labels = {tag["Key"]: tag["Value"] for tag in pairs}
    if len(labels) != len(pairs):
        raise ValueError("ambiguous instance tags")
    capacity = labels.get("superplane-capacity", "")
    if not re.fullmatch(r"sp-[a-f0-9]{32}", capacity):
        raise ValueError("governed allocation tag required")
    ownership = {"superplane-capacity": capacity}
    hybrid_keys = {
        "superplane-org",
        "superplane-workspace",
        "superplane-operation",
        "superplane-allocation",
    }
    resources = ["volume", "network-interface"]
    if hybrid_keys & labels.keys():
        if not hybrid_keys <= labels.keys() or any(
            not isinstance(labels[key], str) or not 1 <= len(labels[key]) <= 256
            for key in hybrid_keys
        ):
            raise ValueError("complete hybrid allocation tags required")
        ownership.update({key: labels[key] for key in sorted(hybrid_keys)})
        if parameters.get("InstanceMarketOptions", {}).get("MarketType") == "spot":
            resources.append("spot-instances-request")
        elif not (
            labels.get("superplane-placement") == "native-aws-v1"
            and labels.get("superplane-spot-only") == "false"
            and "InstanceMarketOptions" not in parameters
        ):
            raise ValueError("AWS hybrid purchase mode differs from its native plan")
    for resource in resources:
        matches = [s for s in specs if s["ResourceType"] == resource]
        if len(matches) > 1:
            raise ValueError("ambiguous provider resource tags")
        if not matches:
            matches = [{"ResourceType": resource, "Tags": []}]
            specs.extend(matches)
        tags = matches[0]["Tags"]
        for key, value in ownership.items():
            existing = [t for t in tags if t["Key"] == key]
            if existing and (len(existing) != 1 or existing[0]["Value"] != value):
                raise ValueError("provider allocation tag mismatch")
            if not existing:
                tags.append({"Key": key, "Value": value})


def verify_region_binding(client, parameters):
    """Check the actually-selected region and image before EC2 creates capacity.

    SkyPilot chooses which approved region/image alternative to use; that choice
    must be re-verified here, at the moment of creation, rather than trusted from
    whatever the task requested. A region or image outside the approved bounded
    set must never reach RunInstances, even if something upstream misbehaved.
    Regional AMI IDs are not portable across regions, so each pair -- not just
    each region or each image alone -- is checked together.
    """
    bindings = [
        tag["Value"]
        for spec in parameters.get("TagSpecifications", [])
        if spec["ResourceType"] == "instance"
        for tag in spec.get("Tags", [])
        if tag["Key"] == "superplane-approved-regions"
    ]
    if not bindings:
        return  # Single-region plans bind region/image at the server config level.
    if len(bindings) != 1:
        raise ValueError("ambiguous approved regional bindings")
    try:
        approved = json.loads(bindings[0])
    except ValueError:
        raise ValueError("approved regional bindings unavailable") from None
    if (
        not isinstance(approved, list)
        or not 1 <= len(approved) <= 4
        or any(
            not isinstance(entry, list)
            or len(entry) != 2
            or not all(isinstance(v, str) for v in entry)
            for entry in approved
        )
    ):
        raise ValueError("approved regional bindings malformed")
    selected_region = client.meta.region_name
    selected_image = parameters.get("ImageId")
    if (
        not isinstance(selected_image, str)
        or [
            selected_region,
            selected_image,
        ]
        not in approved
    ):
        raise ValueError("selected region and image are outside the approved set")


def verify_gpu_limit(client, parameters):
    """Check SkyPilot's selected machine before EC2 creates any capacity.

    SkyPilot accelerator counts are minimum requirements, so selecting one GPU
    can yield an eight-GPU instance. The approved plan reserves a physical upper
    bound; a catalog match alone cannot authorize exceeding it.
    """
    limits = [
        tag["Value"]
        for spec in parameters.get("TagSpecifications", [])
        if spec["ResourceType"] == "instance"
        for tag in spec.get("Tags", [])
        if tag["Key"] == "superplane-max-gpus-per-node"
    ]
    if not limits:
        return  # Original fixed-instance plans retain their existing contract.
    if (
        len(limits) != 1
        or not isinstance(limits[0], str)
        or not re.fullmatch(r"[1-8]", limits[0])
        or not isinstance(parameters.get("InstanceType"), str)
        or "LaunchTemplate" in parameters
        or "InstanceRequirements" in parameters
    ):
        raise ValueError("explicit physical GPU limit and instance type required")
    selected = parameters["InstanceType"]
    records = client.describe_instance_types(InstanceTypes=[selected])["InstanceTypes"]
    if len(records) != 1 or records[0].get("InstanceType") != selected:
        raise ValueError("selected instance GPU capacity unavailable")
    gpus = records[0].get("GpuInfo", {}).get("Gpus", [])
    if (
        not gpus
        or any(type(gpu.get("Count")) is not int or gpu["Count"] <= 0 for gpu in gpus)
        or sum(gpu["Count"] for gpu in gpus) > int(limits[0])
    ):
        raise ValueError(
            "selected machine exceeds approved GPU capacity or is not a GPU instance"
        )


def verify_spot_only(parameters):
    """Preserve Spot-only requests; match explicitly sealed native On-Demand."""
    tags = [
        tag["Value"]
        for spec in parameters.get("TagSpecifications", [])
        if spec["ResourceType"] == "instance"
        for tag in spec.get("Tags", [])
        if tag["Key"] == "superplane-spot-only"
    ]
    market = parameters.get("InstanceMarketOptions")
    if tags == ["false"]:
        native = [
            tag["Value"]
            for spec in parameters.get("TagSpecifications", [])
            if spec["ResourceType"] == "instance"
            for tag in spec.get("Tags", [])
            if tag["Key"] == "superplane-placement"
        ]
        if (
            native != ["native-aws-v1"]
            or "InstanceMarketOptions" in parameters
            or "LaunchTemplate" in parameters
        ):
            raise ValueError("native allocation requires On-Demand instances")
        return
    spot_options = market.get("SpotOptions", {}) if isinstance(market, dict) else None
    if tags and (
        tags != ["true"]
        or not isinstance(market, dict)
        or market.get("MarketType") != "spot"
        or not isinstance(spot_options, dict)
        or spot_options.get("SpotInstanceType", "one-time") != "one-time"
        or spot_options.get("InstanceInterruptionBehavior", "terminate") != "terminate"
        or "LaunchTemplate" in parameters
    ):
        raise ValueError("registered allocation requires Spot instances")


def selected_account(client):
    import boto3

    credentials = client._request_signer._credentials.get_frozen_credentials()
    sts = boto3.client(
        "sts",
        region_name=client.meta.region_name,
        aws_access_key_id=credentials.access_key,
        aws_secret_access_key=credentials.secret_key,
        aws_session_token=credentials.token,
    )
    return sts.get_caller_identity()["Account"]


def verify_selected_binding(client, parameters):
    """Validate the trusted candidate's full binding at the EC2 mutation boundary."""
    pairs = [
        tag
        for spec in parameters.get("TagSpecifications", [])
        if spec["ResourceType"] == "instance"
        for tag in spec.get("Tags", [])
    ]
    labels = {t["Key"]: t["Value"] for t in pairs}
    if "superplane-approved-regions" not in labels:
        return
    required = {
        "binding-version",
        "account",
        "region",
        "image",
        "vpc",
        "subnets",
        "security-group",
        "profile",
        "disk-gb",
        "node-count",
    }
    if any(
        sum(t["Key"] == "superplane-" + key for t in pairs) != 1 for key in required
    ):
        raise ValueError("complete regional binding required")

    def value(key):
        return labels["superplane-" + key]

    if (
        value("binding-version") != "1"
        or client.meta.region_name != value("region")
        or parameters.get("ImageId") != value("image")
        or "LaunchTemplate" in parameters
        or "InstanceRequirements" in parameters
    ):
        raise ValueError("regional launch binding mismatch")
    if selected_account(client) != value("account"):
        raise ValueError("selected provider account mismatch")
    profile = parameters.get("IamInstanceProfile")
    expected_arn = (
        f"arn:aws:iam::{value('account')}:instance-profile/{value('profile')}"
    )
    if profile not in ({"Name": value("profile")}, {"Arn": expected_arn}):
        raise ValueError("node profile not approved")
    interfaces = parameters.get("NetworkInterfaces")
    if interfaces is not None:
        if (
            len(interfaces) != 1
            or interfaces[0].get("DeviceIndex") != 0
            or "NetworkInterfaceId" in interfaces[0]
            or "SubnetId" in parameters
            or "SecurityGroupIds" in parameters
            or "SecurityGroups" in parameters
        ):
            raise ValueError("ambiguous instance networking")
        subnet = interfaces[0].get("SubnetId")
        groups = interfaces[0].get("Groups")
    else:
        subnet = parameters.get("SubnetId")
        groups = parameters.get("SecurityGroupIds")
        if "SecurityGroups" in parameters:
            raise ValueError("security group IDs required")
    if subnet not in value("subnets").split(",") or groups != [value("security-group")]:
        raise ValueError("selected network is outside approval")
    subnets = client.describe_subnets(SubnetIds=[subnet])["Subnets"]
    security = client.describe_security_groups(GroupIds=groups)["SecurityGroups"]
    if (
        len(subnets) != 1
        or subnets[0].get("SubnetId") != subnet
        or subnets[0].get("VpcId") != value("vpc")
        or subnets[0].get("OwnerId") != value("account")
        or len(security) != 1
        or security[0].get("GroupId") != groups[0]
        or security[0].get("VpcId") != value("vpc")
        or security[0].get("OwnerId") != value("account")
    ):
        raise ValueError("selected network ownership mismatch")
    for key in ("MinCount", "MaxCount"):
        if type(parameters.get(key)) is not int or not 1 <= parameters[key] <= int(
            value("node-count")
        ):
            raise ValueError("instance count exceeds approval")
    disks = parameters.get("BlockDeviceMappings", [])
    if (
        len(disks) != 1
        or "Ebs" not in disks[0]
        or disks[0]["Ebs"].get("Encrypted") is not True
        or type(disks[0]["Ebs"].get("VolumeSize")) is not int
        or not 1 <= disks[0]["Ebs"]["VolumeSize"] <= int(value("disk-gb"))
    ):
        raise ValueError("explicit encrypted bounded root disk required")


def verify_native_placement(client, parameters):
    """Check native SkyPilot placement without a user-selected region or AMI.

    The approved request fixes ownership, shared node identity and resource
    limits. SkyPilot resolves its GPU image and default account network; verify
    these observed values before using the existing complete binding checks.
    """
    pairs = [
        tag
        for spec in parameters.get("TagSpecifications", [])
        if spec["ResourceType"] == "instance"
        for tag in spec.get("Tags", [])
    ]
    labels = {tag["Key"]: tag["Value"] for tag in pairs}
    if "superplane-placement" not in labels:
        return
    if labels["superplane-placement"] != "native-aws-v1" or len(pairs) != len(labels):
        raise ValueError("unknown or ambiguous native placement contract")
    if any(
        key in labels
        for key in (
            "superplane-approved-regions",
            "superplane-binding-version",
            "superplane-region",
            "superplane-image",
            "superplane-vpc",
            "superplane-subnets",
            "superplane-security-group",
        )
    ):
        raise ValueError("native placement cannot contain a fixed regional binding")
    for name, pattern in {
        "account": r"\d{12}",
        "profile": r"[A-Za-z0-9+=,.@_-]{1,128}",
        "node-count": r"[1-8]",
        "disk-gb": r"[1-9][0-9]{1,3}",
        "max-gpus-per-node": r"[1-8]",
        "spot-only": r"true|false",
    }.items():
        if not isinstance(labels.get("superplane-" + name), str) or not re.fullmatch(
            pattern, labels["superplane-" + name]
        ):
            raise ValueError("native placement requires complete approved limits")
    if not 20 <= int(labels["superplane-disk-gb"]) <= 2048:
        raise ValueError("native root disk bound invalid")
    verify_spot_only(parameters)
    region = client.meta.region_name
    instance_type = parameters.get("InstanceType")
    from sky.clouds import AWS
    from sky.provision.aws import adp_fallback_cleanup

    if getattr(adp_fallback_cleanup, "NATIVE_SECURITY_GROUPS", False) is not True:
        raise ValueError("native AWS placement requires synchronous fallback cleanup")

    image = parameters.get("ImageId")
    if not isinstance(instance_type, str) or image != AWS._get_default_ami(
        region, instance_type
    ):
        raise ValueError("native placement must use SkyPilot's selected default image")
    images = client.describe_images(ImageIds=[image])["Images"]
    if len(images) != 1 or any(
        images[0].get(key) != value
        for key, value in {
            "ImageId": image,
            "State": "available",
            "Architecture": "x86_64",
            "Public": True,
            "RootDeviceType": "ebs",
        }.items()
    ):
        raise ValueError("native image is not a public available x86 GPU image")
    interfaces = parameters.get("NetworkInterfaces")
    if interfaces is not None:
        if not isinstance(interfaces, list) or len(interfaces) != 1:
            raise ValueError("one native network interface required")
        subnet = interfaces[0].get("SubnetId")
        groups = interfaces[0].get("Groups")
    else:
        subnet, groups = parameters.get("SubnetId"), parameters.get("SecurityGroupIds")
    if not isinstance(subnet, str) or not isinstance(groups, list) or len(groups) != 1:
        raise ValueError("native subnet and one SkyPilot security group required")
    subnets = client.describe_subnets(SubnetIds=[subnet])["Subnets"]
    security = client.describe_security_groups(GroupIds=groups)["SecurityGroups"]
    if len(subnets) != 1 or len(security) != 1:
        raise ValueError("native network identity unavailable")
    vpc = subnets[0].get("VpcId")
    vpcs = client.describe_vpcs(VpcIds=[vpc])["Vpcs"]
    if len(vpcs) != 1 or vpcs[0].get("VpcId") != vpc or not vpcs[0].get("IsDefault"):
        raise ValueError("native placement requires an existing default VPC")
    if {tag["Key"]: tag["Value"] for tag in security[0].get("Tags", [])}.get(
        "skypilot"
    ) != "true":
        raise ValueError("native security group is not managed by SkyPilot")
    # Do not rewrite the task or persist a fabricated approval. This local copy
    # reuses the existing ownership/profile/network/disk/count validation only.
    import copy

    checked = copy.deepcopy(parameters)
    tags = next(
        spec["Tags"]
        for spec in checked["TagSpecifications"]
        if spec["ResourceType"] == "instance"
    )
    tags.extend(
        {"Key": "superplane-" + key, "Value": value}
        for key, value in {
            "approved-regions": json.dumps([[region, image]], separators=(",", ":")),
            "binding-version": "1",
            "region": region,
            "image": image,
            "vpc": vpc,
            "subnets": subnet,
            "security-group": groups[0],
        }.items()
    )
    verify_selected_binding(client, checked)


def install():
    from botocore.client import BaseClient

    install_process_scan_retry()
    install_process_children_fallback()
    original = BaseClient._make_api_call
    if getattr(original, "_superplane_guard", False):
        return

    def guarded(client, operation_name, api_params):
        if client.meta.service_model.service_name == "ec2":
            if operation_name == "RunInstances":
                prepare_instances(api_params)
                verify_spot_only(api_params)
                verify_gpu_limit(client, api_params)
                verify_region_binding(client, api_params)
                verify_selected_binding(client, api_params)
                verify_native_placement(client, api_params)
                prepare_native_file_transfer(client, api_params)
            elif operation_name in {
                "AllocateAddress",
                "CreateVolume",
                "CreateNetworkInterface",
            }:
                # This reviewed backend supports attachments created atomically
                # with instances, not separately created orphanable resources.
                raise ValueError("separate allocation resource creation is unsupported")
        return original(client, operation_name, api_params)

    guarded._superplane_guard = True
    guarded._superplane_gpu_limit = True
    guarded._superplane_regional_binding = True
    guarded._superplane_spot_guard = True
    guarded._superplane_native_placement = True
    BaseClient._make_api_call = guarded


if os.environ.get("SUPERPLANE_SKYPILOT_GOVERNED") == "true":
    install()
    # Only the explicit installed Nebius connection opts into the pinned path.
    from pathlib import Path

    if Path("/skypilot-bootstrap/nebius-connection.json").is_file():
        try:
            from skypilot_nebius_guard import install as install_nebius_guard

            install_nebius_guard()
        except Exception as exc:
            # Python otherwise logs sitecustomize errors and continues unguarded.
            raise SystemExit(
                "Nebius provisioning guard could not be installed"
            ) from exc
