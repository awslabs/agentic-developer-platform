"""Typed calls to the existing SkyPilot Nebius plugin; no launch or retry policy.

The caller supplies its current issue authorization callback and retains returned
public inventory metadata in its existing operation record. This module never
reads provider keys, persists activation input, or grants credential consent.
"""

import base64
import copy
import hashlib
import ipaddress
import json
import re
import time
import uuid

from harness_jobs.identity import OperationRefused

PREFIX = "/internal/nebius"
SCOPE_FIELDS = {
    "org_id",
    "workspace_id",
    "allocation_id",
    "operation_id",
    "cluster_name",
}
BINDING_FIELDS = {"provider", "credential_id", "tenant_id", "project_id", "region"}
SCRIPT_DIGESTS = {
    "hybrid_node": "44f52d125b7c98b69c1b4bfecef90aae0e839dce198fcb83f7ba6c11b3e25da9",
    "hybrid_wireguard": "7bac84892b03acc505b78e9d9b82ead1ffe4dc35157ea0fa61680b41e093267b",
}


def require(condition):
    if not condition:
        raise OperationRefused("Hybrid backend metadata or operation binding differs")


def uuid_value(value):
    try:
        require(isinstance(value, str) and str(uuid.UUID(value)) == value)
    except (ValueError, TypeError, AttributeError):
        raise OperationRefused("Hybrid operation identity is invalid") from None


def provider_id(value, prefix):
    require(
        isinstance(value, str) and re.fullmatch(prefix + r"[a-zA-Z0-9]{8,64}", value)
    )


def ids(values, prefix, maximum=32):
    require(isinstance(values, list) and len(values) <= maximum)
    for value in values:
        provider_id(value, prefix)
    require(len(set(values)) == len(values))
    return set(values)


def scope_value(value):
    require(isinstance(value, dict) and set(value) == SCOPE_FIELDS)
    require(
        isinstance(value["org_id"], str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value["org_id"])
    )
    for field in ("workspace_id", "allocation_id", "operation_id"):
        uuid_value(value[field])
    expected = (
        "sp-"
        + hashlib.sha256(
            json.dumps(
                [value["org_id"], value["workspace_id"], value["allocation_id"]]
            ).encode()
        ).hexdigest()[:32]
    )
    require(value["cluster_name"] == expected)
    return copy.deepcopy(value)


def cloud_name(value, cluster_name):
    require(
        isinstance(value, str)
        and re.fullmatch(re.escape(cluster_name) + r"(?:-[a-f0-9]{8})?", value)
    )


def state(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", value))


def private_input(scope, script, value):
    require(script in SCRIPT_DIGESTS and isinstance(value, dict))
    require(value.get("operation_id") == scope["operation_id"])
    if script == "hybrid_wireguard":
        require(
            value.get("role") == "node" and value.get("action") in {"add", "verify"}
        )
        require(
            set(value) - {"private_api_dns", "provider_private_ips"}
            == {
                "operation_id",
                "role",
                "action",
                "gateway_vpc_ip",
                "gateway_vpc_cidr",
                "node_tunnel_ip",
                "gateway_public_key",
                "gateway_tunnel_ip",
                "gateway_endpoint",
                "port",
                "allowed_cidrs",
            }
        )
        require(
            "private_api_dns" not in value or type(value["private_api_dns"]) is bool
        )
        if "provider_private_ips" in value:
            peers = value["provider_private_ips"]
            require(isinstance(peers, list) and 0 < len(peers) <= 64)
            try:
                require(
                    all(
                        isinstance(ip, str) and ipaddress.IPv4Address(ip).is_private
                        for ip in peers
                    )
                    and peers == sorted(set(peers))
                )
            except ValueError:
                require(False)
    else:
        require(value.get("action") in {"join", "finalize"})
        fields = {
            "operation_id",
            "action",
            "gateway_node_ip",
            "gateway_vpc_cidr",
            "network_mode",
            "eks_remote_node_cidrs",
            "region",
        }
        fields |= (
            {
                "cluster_name",
                "activation_id",
                "activation_code",
                "nodeadm_sha256",
                "expected_gpus",
            }
            if value["action"] == "join"
            else {"managed_node_id"}
        )
        require(fields <= set(value) <= fields | {"nodeadm_validation_skips"})
    try:
        require(len(json.dumps(value).encode()) <= 65536)
    except (TypeError, ValueError):
        raise OperationRefused("Invalid private hybrid step input") from None
    return copy.deepcopy(value)


class NebiusBackend:
    """Use a configured SkyPilot transport and the original issue's authority."""

    prefix = PREFIX
    instance_prefix = "computeinstance-"

    def __init__(self, sky, selected, authorize):
        require(isinstance(selected, dict) and set(selected) == BINDING_FIELDS)
        require(selected["provider"] == "nebius" and callable(authorize))
        uuid_value(selected["credential_id"])
        provider_id(selected["tenant_id"], "tenant-")
        provider_id(selected["project_id"], "project-")
        require(
            isinstance(selected["region"], str)
            and re.fullmatch(r"[a-z][a-z0-9-]{1,63}", selected["region"])
        )
        self.sky, self.selected, self.authorize = (
            sky,
            copy.deepcopy(selected),
            authorize,
        )

    async def _request(self, method, path, **kwargs):
        # No cached consent, native materialization, alternate token or retries.
        await self.authorize()
        kwargs.setdefault("timeout", 20)
        response = await self.sky.request(method, self.prefix + path, **kwargs)
        try:
            value = response.json()
            require(isinstance(value, dict))
            return value
        except (ValueError, TypeError):
            raise OperationRefused("Hybrid backend response is invalid") from None

    async def identity(self):
        value = await self._request("GET", "/identity")
        require(set(value) == BINDING_FIELDS | {"configured"})
        require(value["configured"] is True)
        require({key: value[key] for key in BINDING_FIELDS} == self.selected)
        return value

    def _retention(self, previous, scope):
        if previous is None:
            return {
                "instance_ids": [],
                "disk_ids": [],
                "gpu_cluster_ids": [],
                "security_group_ids": [],
            }
        require(
            isinstance(previous, dict)
            and set(previous)
            == {
                "version",
                "scope",
                "binding",
                "cloud_cluster_name",
                "instance_ids",
                "disk_ids",
                "gpu_cluster_ids",
                "security_group_ids",
            }
        )
        require(type(previous["version"]) is int and previous["version"] == 1)
        require(
            previous["scope"] == {k: v for k, v in scope.items() if k != "operation_id"}
            and previous["binding"] == self.selected
        )
        cloud_name(previous["cloud_cluster_name"], scope["cluster_name"])
        ids(previous["instance_ids"], "computeinstance-")
        ids(previous["disk_ids"], "computedisk-")
        ids(previous["gpu_cluster_ids"], r"[a-z][a-z0-9]*-")
        ids(previous["security_group_ids"], r"[a-z][a-z0-9]*-")
        return {
            key: copy.deepcopy(previous[key])
            for key in (
                "cloud_cluster_name",
                "instance_ids",
                "disk_ids",
                "gpu_cluster_ids",
                "security_group_ids",
            )
        }

    async def inventory(self, scope, previous=None):
        """Return complete instance/disk/GPU-cluster/security-group observations.

        The backend enumerates every provider page. `complete` is accepted only
        when returned known-ID absence exactly complements its current records.
        Retention accumulates exact IDs and is bound to the original scope.
        """
        scope = scope_value(scope)
        known = self._retention(previous, scope)
        value = await self._request("POST", "/inventory", json={**scope, **known})
        require(
            set(value)
            == BINDING_FIELDS
            | {
                "operation_id",
                "cluster_name",
                "cloud_cluster_name",
                "complete",
                "ownership_basis",
                "instances",
                "disks",
                "absent_instance_ids",
                "absent_disk_ids",
                "gpu_clusters",
                "security_groups",
                "absent_gpu_cluster_ids",
                "absent_security_group_ids",
            }
        )
        require({key: value[key] for key in BINDING_FIELDS} == self.selected)
        require(
            value["operation_id"] == scope["operation_id"]
            and value["cluster_name"] == scope["cluster_name"]
        )
        require(
            value["complete"] is True
            and value["ownership_basis"] == "exact-allocation-cloud-name"
        )
        cloud_name(value["cloud_cluster_name"], scope["cluster_name"])
        if "cloud_cluster_name" in known:
            require(value["cloud_cluster_name"] == known["cloud_cluster_name"])
        pattern = (
            re.escape(value["cloud_cluster_name"]) + r"-[a-f0-9]{4}-(?:head|worker)"
        )
        require(isinstance(value["instances"], list) and len(value["instances"]) <= 32)
        require(isinstance(value["disks"], list) and len(value["disks"]) <= 32)
        current_instances, attached, current_disks = set(), set(), set()
        for item in value["instances"]:
            require(
                isinstance(item, dict)
                and set(item)
                == {
                    "id",
                    "name",
                    "parent_id",
                    "state",
                    "addresses",
                    "disk_ids",
                    "gpu_cluster_id",
                    "security_group_ids",
                }
            )
            provider_id(item["id"], "computeinstance-")
            require(
                item["id"] not in current_instances
                and item["parent_id"] == self.selected["project_id"]
            )
            require(
                isinstance(item["name"], str) and re.fullmatch(pattern, item["name"])
            )
            state(item["state"])
            require(
                isinstance(item["addresses"], list) and len(item["addresses"]) <= 16
            )
            try:
                require(
                    all(
                        isinstance(a, str) and str(ipaddress.ip_address(a)) == a
                        for a in item["addresses"]
                    )
                )
                require(len(set(item["addresses"])) == len(item["addresses"]))
            except ValueError:
                raise OperationRefused(
                    "Nebius instance addresses are invalid"
                ) from None
            attached |= ids(item["disk_ids"], "computedisk-")
            current_instances.add(item["id"])
        for item in value["disks"]:
            require(
                isinstance(item, dict)
                and set(item)
                == {
                    "id",
                    "name",
                    "parent_id",
                    "state",
                    "read_write_attachment",
                    "read_only_attachments",
                }
            )
            provider_id(item["id"], "computedisk-")
            require(
                item["id"] not in current_disks
                and item["parent_id"] == self.selected["project_id"]
            )
            require(
                isinstance(item["name"], str)
                and re.fullmatch("disk-" + pattern, item["name"])
            )
            state(item["state"])
            if item["read_write_attachment"] != "":
                provider_id(item["read_write_attachment"], "computeinstance-")
            ids(item["read_only_attachments"], "computeinstance-")
            current_disks.add(item["id"])
        require(attached <= current_disks)
        require(
            ids(value["absent_instance_ids"], "computeinstance-")
            == set(known["instance_ids"]) - current_instances
        )
        require(
            ids(value["absent_disk_ids"], "computedisk-")
            == set(known["disk_ids"]) - current_disks
        )
        current_extra = {}
        for collection, key, expected_name in (
            ("gpu_clusters", "gpu_cluster_ids", value["cloud_cluster_name"]),
            (
                "security_groups",
                "security_group_ids",
                "sky-sg-" + value["cloud_cluster_name"],
            ),
        ):
            records = value[collection]
            require(isinstance(records, list) and len(records) <= 32)
            observed_ids = set()
            for record in records:
                fields = {"id", "name", "parent_id"} | (
                    {"instance_ids", "reconciling"}
                    if collection == "gpu_clusters"
                    else {"state"}
                )
                require(isinstance(record, dict) and set(record) == fields)
                provider_id(record["id"], r"[a-z][a-z0-9]*-")
                require(
                    record["id"] not in observed_ids
                    and record["name"] == expected_name
                    and record["parent_id"] == self.selected["project_id"]
                )
                if collection == "gpu_clusters":
                    ids(record["instance_ids"], "computeinstance-")
                    require(type(record["reconciling"]) is bool)
                else:
                    state(record["state"])
                observed_ids.add(record["id"])
            require(
                ids(value["absent_" + key], r"[a-z][a-z0-9]*-")
                == set(known[key]) - observed_ids
            )
            current_extra[key] = observed_ids
        for item in value["instances"]:
            if item["gpu_cluster_id"]:
                provider_id(item["gpu_cluster_id"], r"[a-z][a-z0-9]*-")
                require(item["gpu_cluster_id"] in current_extra["gpu_cluster_ids"])
            else:
                require(item["gpu_cluster_id"] == "")
            require(
                ids(item["security_group_ids"], r"[a-z][a-z0-9]*-")
                <= current_extra["security_group_ids"]
            )
        retained = {
            "version": 1,
            "scope": {k: v for k, v in scope.items() if k != "operation_id"},
            "binding": copy.deepcopy(self.selected),
            "cloud_cluster_name": value["cloud_cluster_name"],
            "instance_ids": sorted(set(known["instance_ids"]) | current_instances),
            "disk_ids": sorted(set(known["disk_ids"]) | current_disks),
        }
        for key, current in current_extra.items():
            retained[key] = sorted(set(known[key]) | current)
            ids(retained[key], r"[a-z][a-z0-9]*-")
        ids(retained["instance_ids"], "computeinstance-")
        ids(retained["disk_ids"], "computedisk-")
        return {"observation": value, "retention": retained}

    def inventory_seed(self, scope, cloud_cluster_name):
        scope = scope_value(scope)
        cloud_name(cloud_cluster_name, scope["cluster_name"])
        return {
            "version": 1,
            "scope": {k: v for k, v in scope.items() if k != "operation_id"},
            "binding": copy.deepcopy(self.selected),
            "cloud_cluster_name": cloud_cluster_name,
            "instance_ids": [],
            "disk_ids": [],
            "gpu_cluster_ids": [],
            "security_group_ids": [],
        }

    def hybrid_handle(self, scope, instance_id, script, action, request_id, deadline):
        scope = scope_value(scope)
        provider_id(instance_id, self.instance_prefix)
        require(script in SCRIPT_DIGESTS)
        require(
            action
            in ({"join", "finalize"} if script == "hybrid_node" else {"add", "verify"})
        )
        uuid_value(request_id)
        require(type(deadline) is int and time.time() < deadline <= time.time() + 900)
        return {
            **scope,
            "instance_id": instance_id,
            "script": script,
            "script_sha256": SCRIPT_DIGESTS[script],
            "action": action,
            "request_id": request_id,
            "deadline": deadline,
            "binding": copy.deepcopy(self.selected),
        }

    def _handle(self, handle, *, historical_read=False):
        require(
            isinstance(handle, dict)
            and set(handle)
            == SCOPE_FIELDS
            | {
                "instance_id",
                "script",
                "script_sha256",
                "action",
                "request_id",
                "deadline",
                "binding",
            }
        )
        scope_value({k: handle[k] for k in SCOPE_FIELDS})
        provider_id(handle["instance_id"], self.instance_prefix)
        uuid_value(handle["request_id"])
        require(type(handle["deadline"]) is int and handle["deadline"] > 0)
        require(
            handle["binding"] == self.selected and handle["script"] in SCRIPT_DIGESTS
        )
        if historical_read:
            # Only an owner recovery observation opts in. This cannot authorize
            # execution with old code or refresh the original bounded deadline.
            require(
                handle["deadline"] < time.time()
                and isinstance(handle["script_sha256"], str)
                and re.fullmatch(r"[0-9a-f]{64}", handle["script_sha256"])
            )
        else:
            require(handle["script_sha256"] == SCRIPT_DIGESTS[handle["script"]])
        require(
            handle["action"]
            in (
                {"join", "finalize"}
                if handle["script"] == "hybrid_node"
                else {"add", "verify"}
            )
        )

    async def submit_hybrid_action(
        self, scope, instance_id, script, input, *, request_id, deadline
    ):
        """Submit once; caller records hybrid_handle before this network request."""
        scope = scope_value(scope)
        payload = private_input(scope, script, input)
        handle = self.hybrid_handle(
            scope, instance_id, script, payload["action"], request_id, deadline
        )
        body = {k: v for k, v in handle.items() if k != "action"}
        body["input"] = payload
        value = await self._request("POST", "/hybrid-action", json=body)
        require(value == handle)
        return handle

    async def hybrid_action_status(self, handle):
        """Read only the original request; never resubmit after an uncertain call."""
        self._handle(handle)
        value = await self._request("POST", "/hybrid-action-status", json=handle)
        require(
            set(value) == {"handle", "status", "result"} and value["handle"] == handle
        )
        require(
            value["status"]
            in {
                "NOT_FOUND",
                "PENDING",
                "WAITING",
                "RUNNING",
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
            }
        )
        if value["status"] == "SUCCEEDED":
            self._action_result(handle, value["result"])
        else:
            require(value["result"] is None)
        return value

    def _action_result(self, handle, value):
        require(isinstance(value, dict))
        require(
            set(value)
            == {"operation_id", "instance_id", "script", "script_sha256", "result"}
        )
        require(
            all(
                value[key] == expected
                for key, expected in {
                    "operation_id": handle["operation_id"],
                    "instance_id": handle["instance_id"],
                    "script": handle["script"],
                    "script_sha256": handle["script_sha256"],
                }.items()
            )
        )
        result = value["result"]
        require(isinstance(result, dict))
        if handle["script"] == "hybrid_node":
            require(set(result) == {"status", "managed_node_id", "workload_verified"})
            require(
                result["status"]
                == ("joined" if handle["action"] == "join" else "kubelet-configured")
            )
            require(
                isinstance(result["managed_node_id"], str)
                and re.fullmatch(r"mi-[a-f0-9]{17}", result["managed_node_id"])
            )
            require(result["workload_verified"] is False)
        elif handle["action"] == "add":
            require(set(result) == {"status", "node_public_key", "verified"})
            require(
                result["status"] == "node-configured" and result["verified"] is False
            )
            try:
                require(
                    isinstance(result["node_public_key"], str)
                    and len(base64.b64decode(result["node_public_key"], validate=True))
                    == 32
                )
            except (ValueError, TypeError):
                raise OperationRefused("Hybrid node public key is invalid") from None
        else:
            require(
                result
                == {"status": "tunnel-verified", "kubernetes_logs_verified": False}
            )
        return value
