"""AWS inventory adapter; reuse the existing fixed-script request protocol."""

import copy
import ipaddress
import re

from .nebius_backend import NebiusBackend, cloud_name, require, scope_value

COLLECTIONS = {
    "instances": ("instance_ids", r"i-[0-9a-f]{17}"),
    "disks": ("disk_ids", r"vol-[0-9a-f]{17}"),
    "spot_requests": ("spot_request_ids", r"sir-[a-z0-9]{8,32}"),
    "network_interfaces": ("network_interface_ids", r"eni-[0-9a-f]{17}"),
    "gpu_clusters": ("gpu_cluster_ids", r"(?!)"),
    "security_groups": ("security_group_ids", r"(?!)"),
}


def exact_ids(values, pattern):
    require(isinstance(values, list) and len(values) <= 64)
    require(all(isinstance(v, str) and re.fullmatch(pattern, v) for v in values))
    require(len(set(values)) == len(values))
    return set(values)


class AWSHybridBackend(NebiusBackend):
    prefix = "/internal/aws-hybrid"
    instance_prefix = "i-"

    def __init__(self, sky, selected, authorize):
        require(
            isinstance(selected, dict)
            and set(selected) - {"spot"}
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
        require(type(selected.get("spot", True)) is bool)
        require(selected["provider"] == "aws" and callable(authorize))
        require(re.fullmatch(r"[0-9]{12}", selected["account_id"]))
        require(selected["region"] == selected["binding"]["region"])
        self.sky, self.selected, self.authorize = (
            sky,
            copy.deepcopy(selected),
            authorize,
        )

    @classmethod
    def from_plan(cls, sky, plan, authorize):
        require(plan.hybrid is not None and plan.data["version"] == 4)
        require(len(plan.region_bindings) == 1 and plan.spot_only)
        return cls(
            sky,
            {
                "provider": "aws",
                "account_id": plan.data["provider_account_id"],
                "region": plan.region_bindings[0]["region"],
                "binding": plan.region_bindings[0],
                **{
                    k: plan.data[k]
                    for k in (
                        "accelerators",
                        "max_gpus_per_node",
                        "node_count",
                        "disk_size",
                    )
                },
            },
            authorize,
        )

    async def identity(self):
        value = await self._request("POST", "/identity", json=self.selected)
        require(value == {**self.selected, "configured": True})
        return value

    def _retention(self, previous, scope):
        if previous is None:
            return {key: [] for key, _ in COLLECTIONS.values()}
        require(
            set(previous)
            == {"version", "scope", "binding", "cloud_cluster_name"}
            | {k for k, _ in COLLECTIONS.values()}
        )
        require(previous["version"] == 1 and previous["binding"] == self.selected)
        require(
            previous["scope"] == {k: v for k, v in scope.items() if k != "operation_id"}
        )
        cloud_name(previous["cloud_cluster_name"], scope["cluster_name"])
        for key, pattern in COLLECTIONS.values():
            exact_ids(previous[key], pattern)
        return {
            k: copy.deepcopy(v)
            for k, v in previous.items()
            if k not in {"version", "scope", "binding"}
        }

    def inventory_seed(self, scope, cloud_cluster_name):
        scope = scope_value(scope)
        cloud_name(cloud_cluster_name, scope["cluster_name"])
        return {
            "version": 1,
            "scope": {k: v for k, v in scope.items() if k != "operation_id"},
            "binding": copy.deepcopy(self.selected),
            "cloud_cluster_name": cloud_cluster_name,
            **{key: [] for key, _ in COLLECTIONS.values()},
        }

    async def inventory(self, scope, previous=None):
        scope = scope_value(scope)
        known = self._retention(previous, scope)
        value = await self._request(
            "POST", "/inventory", json={**scope, **known, "binding": self.selected}
        )
        require(
            set(value)
            == {
                "provider",
                "account_id",
                "region",
                "operation_id",
                "cluster_name",
                "cloud_cluster_name",
                "complete",
                "ownership_basis",
            }
            | set(COLLECTIONS)
            | {"absent_" + key for key, _ in COLLECTIONS.values()}
        )
        require(
            value["provider"] == "aws"
            and value["account_id"] == self.selected["account_id"]
            and value["region"] == self.selected["region"]
        )
        require(
            value["operation_id"] == scope["operation_id"]
            and value["cluster_name"] == scope["cluster_name"]
        )
        require(
            value["complete"] is True
            and value["ownership_basis"] == "exact-allocation-ec2-tags"
        )
        cloud_name(value["cloud_cluster_name"], scope["cluster_name"])
        if "cloud_cluster_name" in known:
            require(value["cloud_cluster_name"] == known["cloud_cluster_name"])
        retained = self.inventory_seed(scope, value["cloud_cluster_name"])
        current = {}
        for collection, (key, pattern) in COLLECTIONS.items():
            rows = value[collection]
            require(isinstance(rows, list) and len(rows) <= 64)
            current[key] = exact_ids([row["id"] for row in rows], pattern)
            for row in rows:
                if collection != "instances":
                    require(set(row) == {"id", "name", "parent_id", "region", "state"})
                    require(row["name"] == value["cloud_cluster_name"])
                require(
                    row["parent_id"] == self.selected["account_id"]
                    and row["region"] == self.selected["region"]
                )
                require(
                    isinstance(row["state"], str)
                    and re.fullmatch(r"[A-Z_-]+", row["state"])
                )
            require(
                exact_ids(value["absent_" + key], pattern)
                == set(known[key]) - current[key]
            )
            retained[key] = sorted(set(known[key]) | current[key])
        for row in value["instances"]:
            require(
                set(row) - {"gpu_model", "gpu_count"}
                == {
                    "id",
                    "name",
                    "parent_id",
                    "region",
                    "state",
                    "addresses",
                    "disk_ids",
                    "gpu_cluster_id",
                    "security_group_ids",
                }
            )
            # Old inventory is sufficient for retained-resource cleanup. New
            # joins require both observed fields; never infer them from a ceiling.
            if "gpu_model" in row or "gpu_count" in row:
                require(
                    isinstance(row.get("gpu_model"), str)
                    and type(row.get("gpu_count")) is int
                    and 1 <= row["gpu_count"] <= self.selected["max_gpus_per_node"]
                    and any(
                        choice.rsplit(":", 1)[0] == row["gpu_model"]
                        and int(choice.rsplit(":", 1)[1]) <= row["gpu_count"]
                        for choice in self.selected["accelerators"]
                    )
                )
            require(row["name"] == value["cloud_cluster_name"])
            require(isinstance(row["addresses"], list) and len(row["addresses"]) <= 16)
            require(all(str(ipaddress.ip_address(v)) == v for v in row["addresses"]))
            require(
                exact_ids(row["disk_ids"], COLLECTIONS["disks"][1])
                <= current["disk_ids"]
            )
            require(row["gpu_cluster_id"] == "")
            require(
                row["security_group_ids"]
                == [self.selected["binding"]["security_group_id"]]
            )
        return {"observation": value, "retention": retained}
