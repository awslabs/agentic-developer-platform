#!/usr/bin/env python3
"""Render an explicit Nebius profile from an existing registered EKS binding.

This command only prints installation policy. It grants no authority, writes no
cluster configuration, retrieves no credentials and submits no provider request.
"""

import argparse
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

from superplane_contracts.registered_profiles import valid_profile
from superplane_executor.deployment_plan import NEBIUS_PROFILE_FIELDS, BATCH_FIELDS
from superplane_executor.nebius_hybrid_plan import validate as validate_hybrid


def build_profile(
    base,
    compute_connection,
    hybrid,
    workload,
    *,
    region,
    node_count,
    cpus,
    memory_gb,
    disk_size,
    max_runtime_seconds,
    max_cost_micros,
    spot,
    batch_parallelism=None,
):
    profile = deepcopy(base)
    original = profile["plan"]
    compute = {"provider": "nebius", **compute_connection}
    workload = {"kind": "batch", "port": None, "auth_secret": None, **workload}
    if set(workload) != BATCH_FIELDS | {"kind", "port", "auth_secret"}:
        raise ValueError("Use an explicit reviewed batch workload")
    if (
        workload["kind"] != "batch"
        or workload["port"] is not None
        or workload["auth_secret"] is not None
    ):
        raise ValueError("Nebius acceptance uses the registered batch lifecycle")
    inherited = {
        "cluster_id",
        "cluster_arn",
        "endpoint",
        "namespace",
        "provider_account_id",
        "service_cidr",
        "certificate_authority",
        "credential_reference",
    }
    plan = {key: original[key] for key in inherited}
    plan.update(
        provider="nebius",
        bootstrap_mode="skypilot-hybrid",
        region=region,
        compute_connection=compute,
        hybrid=deepcopy(hybrid),
        spot=spot,
        node_count=node_count,
        physical_gpus=1,
        max_gpus_per_node=1,
        accelerators=["H100:1"],
        cpus=cpus,
        memory_gb=memory_gb,
        disk_size=disk_size,
        max_runtime_seconds=max_runtime_seconds,
        max_cost_micros=max_cost_micros,
        model_options={},
        serving_auth_contract=None,
        workload=workload,
    )
    if batch_parallelism is not None:
        if (
            type(batch_parallelism) is not int
            or not 1 <= batch_parallelism <= node_count
            or batch_parallelism * workload["gpu_count"] > node_count
        ):
            raise ValueError("Parallel workload exceeds the approved physical GPUs")
        plan["batch_parallelism"] = batch_parallelism
    validate_hybrid(plan["hybrid"], node_count, plan["cluster_arn"])
    if not NEBIUS_PROFILE_FIELDS <= plan.keys():
        raise ValueError("Original registered execution binding is incomplete")
    profile["plan"] = plan
    if not valid_profile(profile):
        raise ValueError("Rendered installed profile is invalid")
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("base-profile", "compute-connection", "hybrid", "workload"):
        parser.add_argument("--" + field + "-json", required=True, type=Path)
    parser.add_argument("--region", required=True)
    parser.add_argument("--nodes", required=True, type=int)
    parser.add_argument("--cpus", type=int, default=16)
    parser.add_argument("--memory-gb", type=int, default=200)
    parser.add_argument("--disk-gb", type=int, default=200)
    parser.add_argument("--spot", action=argparse.BooleanOptionalAction, required=True)
    parser.add_argument("--max-runtime-seconds", required=True, type=int)
    parser.add_argument("--max-cost-usd", required=True)
    parser.add_argument("--batch-parallelism", type=int)
    args = parser.parse_args()

    def read(path):
        if path.stat().st_size > 262144:
            raise ValueError("Configuration input exceeds bound")
        return json.loads(path.read_text())

    cost = Decimal(args.max_cost_usd) * 1000000
    if not cost.is_finite() or cost <= 0 or cost != cost.to_integral_value():
        raise ValueError("Set a positive finite exact budget")
    result = build_profile(
        read(args.base_profile_json),
        read(args.compute_connection_json),
        read(args.hybrid_json),
        read(args.workload_json),
        region=args.region,
        node_count=args.nodes,
        cpus=args.cpus,
        memory_gb=args.memory_gb,
        disk_size=args.disk_gb,
        spot=args.spot,
        max_runtime_seconds=args.max_runtime_seconds,
        max_cost_micros=int(cost),
        batch_parallelism=args.batch_parallelism,
    )
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
