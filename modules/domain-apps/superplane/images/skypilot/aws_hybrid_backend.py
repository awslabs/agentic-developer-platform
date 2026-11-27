"""Exact EC2 inventory for the existing fixed hybrid-script plugin."""

import hashlib
import json
from pathlib import Path
import re

from nebius_backend import (
    BasePlugin,
    PluginContext,
    Refusal,
    require,
    scope,
    cloud_name_for,
    submit_hybrid_request,
    hybrid_request_status,
    MAX_BODY,
)

PREFIX = "/internal/aws-hybrid"
COLLECTIONS = {
    "instances": ("instance_ids", r"i-[0-9a-f]{17}"),
    "disks": ("disk_ids", r"vol-[0-9a-f]{17}"),
    "spot_requests": ("spot_request_ids", r"sir-[a-z0-9]{8,32}"),
    "network_interfaces": ("network_interface_ids", r"eni-[0-9a-f]{17}"),
    "gpu_clusters": ("gpu_cluster_ids", r"(?!)"),
    "security_groups": ("security_group_ids", r"(?!)"),
}


def validate_binding(binding):
    require(
        isinstance(binding, dict)
        and set(binding) - {"spot"}
        == {
            "provider",
            "account_id",
            "region",
            "binding",
            "accelerators",
            "max_gpus_per_node",
            "node_count",
            "disk_size",
        }
    )
    require(type(binding.get("spot", True)) is bool)
    require(
        binding["provider"] == "aws" and re.fullmatch(r"\d{12}", binding["account_id"])
    )
    region = binding["binding"]
    require(
        isinstance(region, dict)
        and set(region)
        == {
            "region",
            "image_id",
            "vpc_name",
            "security_group",
            "instance_profile",
            "vpc_id",
            "security_group_id",
            "subnet_ids",
        }
    )
    for key, pattern in {
        "region": r"[a-z]{2}(?:-gov)?-[a-z]+-\d",
        "image_id": r"ami-[0-9a-f]{8,17}",
        "vpc_id": r"vpc-[0-9a-f]{8,17}",
        "security_group_id": r"sg-[0-9a-f]{8,17}",
        "instance_profile": r"[A-Za-z0-9+=,.@_-]{1,128}",
    }.items():
        require(isinstance(region[key], str) and re.fullmatch(pattern, region[key]))
    require(binding["region"] == region["region"])
    require(
        all(
            isinstance(region[k], str) and 0 < len(region[k]) <= 255
            for k in ("vpc_name", "security_group")
        )
    )
    require(
        isinstance(region["subnet_ids"], list) and 1 <= len(region["subnet_ids"]) <= 8
    )
    require(len(set(region["subnet_ids"])) == len(region["subnet_ids"]))
    require(
        all(re.fullmatch(r"subnet-[0-9a-f]{8,17}", s) for s in region["subnet_ids"])
    )
    for key, low, high in (
        ("node_count", 1, 8),
        ("max_gpus_per_node", 1, 8),
        ("disk_size", 20, 2048),
    ):
        require(type(binding[key]) is int and low <= binding[key] <= high)
    choices = binding["accelerators"]
    require(
        isinstance(choices, list)
        and 1 <= len(choices) <= 8
        and len(set(choices)) == len(choices)
    )
    require(
        all(
            isinstance(c, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}:[1-8]", c)
            and int(c.rsplit(":", 1)[1]) <= binding["max_gpus_per_node"]
            for c in choices
        )
    )
    return binding


class Provider:
    def __init__(self, binding):
        import boto3
        from botocore.config import Config

        self.binding = validate_binding(binding)
        config = Config(
            connect_timeout=10, read_timeout=20, retries={"max_attempts": 2}
        )
        session = boto3.Session(region_name=binding["region"])
        identity = session.client("sts", config=config).get_caller_identity()
        require(identity["Account"] == binding["account_id"])
        self.ec2 = session.client("ec2", config=config)

    def identity(self):
        return {**self.binding, "configured": True}

    def pages(self, method, key, **kwargs):
        token, seen, rows = None, set(), []
        for _ in range(1000):
            response = getattr(self.ec2, method)(
                **kwargs, **({"NextToken": token} if token else {})
            )
            rows.extend(response[key])
            token = response.get("NextToken")
            if not token:
                return rows
            require(token not in seen)
            seen.add(token)
        raise Refusal("AWS inventory pagination did not complete")


def handle_for(name):
    from sky import global_user_state

    handle = global_user_state.get_handle_from_cluster_name(name)
    if handle is not None:
        require(
            str(handle.launched_resources.cloud).lower() == "aws"
            and handle.cluster_name == name
        )
    return handle


def allocation_tags(value):
    return {
        "superplane-capacity": value["cluster_name"],
        "superplane-org": value["org_id"],
        "superplane-workspace": value["workspace_id"],
        "superplane-operation": value["operation_id"],
        "superplane-allocation": value["allocation_id"],
    }


def tags_of(row, field="Tags"):
    tags = row.get(field, [])
    require(len({t["Key"] for t in tags}) == len(tags))
    return {t["Key"]: t["Value"] for t in tags}


def owned(row, value, tag_field="Tags"):
    tags = tags_of(row, tag_field)
    require(all(tags.get(k) == v for k, v in allocation_tags(value).items()))
    return tags


def inventory(value, provider=None, handle=None):
    require(
        set(value)
        <= {
            "org_id",
            "workspace_id",
            "allocation_id",
            "operation_id",
            "cluster_name",
            "cloud_cluster_name",
            "binding",
        }
        | {key for key, _ in COLLECTIONS.values()}
    )
    name = scope(value)
    binding = validate_binding(value["binding"])
    provider = provider or Provider(binding)
    require(provider.identity() == {**binding, "configured": True})
    handle = handle if handle is not None else handle_for(name)
    if handle is not None:
        require(handle.launched_resources.region == binding["region"])
    cloud_name = cloud_name_for(name, handle, value.get("cloud_cluster_name"))
    known = {}
    for key, pattern in COLLECTIONS.values():
        items = value.get(key, [])
        require(
            isinstance(items, list)
            and len(items) <= 64
            and len(set(items)) == len(items)
        )
        require(all(isinstance(i, str) and re.fullmatch(pattern, i) for i in items))
        known[key] = set(items)
    filters = [{"Name": "tag:superplane-capacity", "Values": [name]}]
    selected = binding["binding"]
    output = {k: [] for k in COLLECTIONS}
    base = {"parent_id": binding["account_id"], "region": binding["region"]}
    reservations = provider.pages("describe_instances", "Reservations", Filters=filters)
    attached_disks, attached_enis = set(), set()
    for reservation in reservations:
        require(reservation["OwnerId"] == binding["account_id"])
        for item in reservation["Instances"]:
            owned(item, value)
            if item["State"]["Name"] == "terminated":
                continue
            require(
                item["ImageId"] == selected["image_id"]
                and item["VpcId"] == selected["vpc_id"]
                and item["SubnetId"] in selected["subnet_ids"]
            )
            require(
                item.get("InstanceLifecycle")
                == ("spot" if binding.get("spot", True) else None)
            )
            require(
                item.get("IamInstanceProfile", {}).get("Arn")
                == f"arn:aws:iam::{binding['account_id']}:instance-profile/{selected['instance_profile']}"
            )
            groups = sorted(g["GroupId"] for g in item["SecurityGroups"])
            require(groups == [selected["security_group_id"]])
            # Provider chooses the instance type; verify its actual GPU shape
            # against the requested model alternatives, never a hardcoded type.
            from sky import catalog as service_catalog

            gpus = service_catalog.get_accelerators_from_instance_type(
                item["InstanceType"], clouds="aws"
            )
            require(isinstance(gpus, dict) and len(gpus) == 1)
            model, count = next(iter(gpus.items()))
            require(
                isinstance(count, (int, float))
                and not isinstance(count, bool)
                and int(count) == count
                and count >= 1
                and count <= binding["max_gpus_per_node"]
                and any(
                    choice.rsplit(":", 1)[0] == model
                    and int(choice.rsplit(":", 1)[1]) <= count
                    for choice in binding["accelerators"]
                )
            )
            disks = [
                d["Ebs"]["VolumeId"]
                for d in item.get("BlockDeviceMappings", [])
                if "Ebs" in d
            ]
            require(
                disks
                and all(
                    d["Ebs"].get("DeleteOnTermination") is True
                    for d in item.get("BlockDeviceMappings", [])
                    if "Ebs" in d
                )
            )
            attached_disks.update(disks)
            attached_enis.update(
                e["NetworkInterfaceId"] for e in item.get("NetworkInterfaces", [])
            )
            addresses = sorted(
                {
                    item[k]
                    for k in ("PrivateIpAddress", "PublicIpAddress")
                    if item.get(k)
                }
            )
            output["instances"].append(
                {
                    **base,
                    "id": item["InstanceId"],
                    "name": cloud_name,
                    "state": item["State"]["Name"].upper(),
                    "gpu_model": model,
                    "gpu_count": int(count),
                    "addresses": addresses,
                    "disk_ids": sorted(disks),
                    "gpu_cluster_id": "",
                    "security_group_ids": groups,
                }
            )
    require(len(output["instances"]) <= binding["node_count"])
    specs = (
        (
            "disks",
            "describe_volumes",
            "Volumes",
            "VolumeId",
            "State",
            known["disk_ids"] | attached_disks,
        ),
        (
            "network_interfaces",
            "describe_network_interfaces",
            "NetworkInterfaces",
            "NetworkInterfaceId",
            "Status",
            known["network_interface_ids"] | attached_enis,
        ),
        (
            "spot_requests",
            "describe_spot_instance_requests",
            "SpotInstanceRequests",
            "SpotInstanceRequestId",
            "State",
            known["spot_request_ids"],
        ),
    )
    for collection, method, result_key, id_key, state_key, retained in specs:
        rows = provider.pages(method, result_key, Filters=filters)
        for item in rows:
            # DescribeNetworkInterfaces uses TagSet; other EC2 inventories use Tags.
            owned(
                item, value, "TagSet" if collection == "network_interfaces" else "Tags"
            )
            status = item[state_key]
            if collection == "spot_requests" and status in {
                "closed",
                "cancelled",
                "failed",
            }:
                continue
            if collection == "disks":
                require(
                    item["Size"] <= binding["disk_size"]
                    and item.get("Encrypted") is True
                )
                require(
                    all(
                        a["InstanceId"] in {i["id"] for i in output["instances"]}
                        for a in item.get("Attachments", [])
                    )
                )
            elif collection == "network_interfaces":
                require(
                    item["OwnerId"] == binding["account_id"]
                    and item["VpcId"] == selected["vpc_id"]
                    and item["SubnetId"] in selected["subnet_ids"]
                )
            output[collection].append(
                {
                    **base,
                    "id": item[id_key],
                    "name": cloud_name,
                    "state": status.upper().replace("-", "_"),
                }
            )
    # Filtered absence is insufficient for retained IDs: a retagged live resource
    # must be refused rather than falsely marked deleted. ID filters tolerate
    # already-deleted resources while still enumerating every matching page.
    checks = (
        (
            "instances",
            "describe_instances",
            "Reservations",
            "instance-id",
            "InstanceId",
        ),
        ("disks", "describe_volumes", "Volumes", "volume-id", "VolumeId"),
        (
            "network_interfaces",
            "describe_network_interfaces",
            "NetworkInterfaces",
            "network-interface-id",
            "NetworkInterfaceId",
        ),
        (
            "spot_requests",
            "describe_spot_instance_requests",
            "SpotInstanceRequests",
            "spot-instance-request-id",
            "SpotInstanceRequestId",
        ),
    )
    for collection, method, key, filter_name, id_key in checks:
        id_field, _ = COLLECTIONS[collection]
        expected = known[id_field] | (
            attached_disks
            if collection == "disks"
            else attached_enis
            if collection == "network_interfaces"
            else set()
        )
        current = {r["id"] for r in output[collection]}
        if expected - current:
            rows = provider.pages(
                method,
                key,
                Filters=[{"Name": filter_name, "Values": sorted(expected - current)}],
            )
            if collection == "instances":
                rows = [i for r in rows for i in r["Instances"]]
            for row in rows:
                owned(
                    row,
                    value,
                    "TagSet" if collection == "network_interfaces" else "Tags",
                )
                require(
                    collection == "instances"
                    and row["State"]["Name"] == "terminated"
                    or collection == "spot_requests"
                    and row["State"] in {"closed", "cancelled", "failed"}
                )
    require(
        attached_disks <= {r["id"] for r in output["disks"]}
        and attached_enis <= {r["id"] for r in output["network_interfaces"]}
    )
    return {
        "provider": "aws",
        "account_id": binding["account_id"],
        "region": binding["region"],
        "operation_id": value["operation_id"],
        "cluster_name": name,
        "cloud_cluster_name": cloud_name,
        "complete": True,
        "ownership_basis": "exact-allocation-ec2-tags",
        **output,
        **{
            "absent_" + key: sorted(known[key] - {i["id"] for i in output[collection]})
            for collection, (key, _) in COLLECTIONS.items()
        },
    }


def wrapping_key(public):
    import os
    import stat
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    # SkyPilot persists this existing allocation-user SSH key across API restarts.
    # Restore only the existing DB key after a Pod replacement; never generate
    # a replacement key or persist activation plaintext here.
    user_hash = hashlib.sha256(public["cluster_name"].encode()).hexdigest()[:8]
    key = Path.home() / ".sky" / "clients" / user_hash / "ssh" / "sky-key"
    try:
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        from sky.utils import auth_utils

        require(auth_utils.create_ssh_key_files_from_db(str(key)) is True)
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_mode & 0o077 == 0
        )
        raw = stream.read(65537)
    require(0 < len(raw) <= 65536)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"adp-superplane-aws-hybrid-request-v1",
    ).derive(raw)


class AWSHybridBackendPlugin(BasePlugin):
    load_contexts = frozenset({PluginContext.UVICORN})

    def install(self, extension_context):
        from fastapi import HTTPException, Request
        from starlette.concurrency import run_in_threadpool

        async def read(request, function):
            try:
                require(not request.url.query)
                raw = bytearray()
                async for part in request.stream():
                    raw.extend(part)
                    require(len(raw) <= MAX_BODY)
                return await function(json.loads(raw))
            except Exception:
                raise HTTPException(
                    409, "AWS hybrid operation incomplete; inspect original operation"
                ) from None

        async def identity(request: Request):
            return await read(
                request,
                lambda body: run_in_threadpool(lambda: Provider(body).identity()),
            )

        async def inventory_route(request: Request):
            return await read(request, lambda body: run_in_threadpool(inventory, body))

        async def placement_route(request: Request):
            from aws_native_placement import placement

            return await read(request, lambda body: run_in_threadpool(placement, body))

        async def action(request: Request):
            return await read(
                request, lambda body: submit_hybrid_request(body, request)
            )

        async def status(request: Request):
            return await read(request, hybrid_request_status)

        for path, handler in (
            ("identity", identity),
            ("inventory", inventory_route),
            ("placement", placement_route),
            ("hybrid-action", action),
            ("hybrid-action-status", status),
        ):
            extension_context.app.add_api_route(
                PREFIX + "/" + path, handler, methods=["POST"]
            )
