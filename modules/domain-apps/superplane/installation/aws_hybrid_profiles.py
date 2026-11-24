#!/usr/bin/env python3
"""Render regional AWS hybrid profiles from existing workload and cluster inputs.

No credential retrieval, installation or provisioning takes place. Hardware,
workload, budget and deadline bounds come from the supplied reviewed base profile.
"""

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re

from superplane_contracts.registered_profiles import valid_profile
from superplane_executor.nebius_hybrid_plan import validate as validate_hybrid


def build_profiles(base, hybrid, bindings, *, prefix, selections=None):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", prefix):
        raise ValueError(
            "Use a profile prefix of at most 41 letters, digits or hyphens"
        )
    if not isinstance(bindings, dict) or not 1 <= len(bindings) <= 8:
        raise ValueError("Supply one to eight installed regional bindings")
    selections = selections or {}
    if not isinstance(selections, dict) or set(selections) - set(bindings):
        raise ValueError("Image/type selections must name installed regions")
    target = base.get("binding", base.get("selector", {}))
    account = target.get("aws_account_id")
    if not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account):
        raise ValueError("Base profile must select the existing AWS cluster account")
    original = base["plan"]
    inherited = {
        "cluster_id",
        "cluster_arn",
        "endpoint",
        "namespace",
        "provider_account_id",
        "service_cidr",
        "certificate_authority",
        "credential_reference",
        "workload",
        "model_options",
        "serving_auth_contract",
        "node_count",
        "physical_gpus",
        "max_gpus_per_node",
        "accelerators",
        "cpus",
        "memory_gb",
        "disk_size",
        "max_runtime_seconds",
        "max_cost_micros",
    }
    if not inherited <= original.keys() or original["provider_account_id"] != account:
        raise ValueError(
            "Base profile requires complete cluster, GPU, workload and cost bounds"
        )
    validate_hybrid(hybrid, original["node_count"], original["cluster_arn"])
    result = {}
    for region, binding in sorted(bindings.items()):
        if (
            not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region)
            or not isinstance(binding, dict)
            or binding.get("region") != region
            or set(binding)
            != {
                "region",
                "image_ids",
                "instance_types",
                "vpc_name",
                "vpc_id",
                "security_group",
                "security_group_id",
                "subnet_ids",
                "instance_profile",
            }
        ):
            raise ValueError(
                "Use aws_hybrid_region_bindings from the maintained Terraform root"
            )
        choice = selections.get(region, {})
        if not isinstance(choice, dict) or set(choice) - {"image_id", "instance_type"}:
            raise ValueError("Select only a pinned image_id and instance_type")
        selected = {}
        for singular, plural in (
            ("image_id", "image_ids"),
            ("instance_type", "instance_types"),
        ):
            values = binding[plural]
            if (
                not isinstance(values, list)
                or not values
                or len(set(values)) != len(values)
            ):
                raise ValueError(
                    "Regional image/type lists must be nonempty and distinct"
                )
            value = choice.get(singular, values[0] if len(values) == 1 else None)
            if value not in values:
                raise ValueError(f"Select an installed {singular} for {region}")
            selected[singular] = value
        regional = {
            key: deepcopy(binding[key])
            for key in (
                "region",
                "vpc_name",
                "vpc_id",
                "security_group",
                "security_group_id",
                "subnet_ids",
                "instance_profile",
            )
        }
        regional["image_id"] = selected["image_id"]
        if not isinstance(regional["subnet_ids"], list) or not regional["subnet_ids"]:
            raise ValueError("A candidate region needs installed subnets")
        plan = {key: deepcopy(original[key]) for key in inherited}
        plan.update(
            provider="aws",
            spot=True,
            bootstrap_mode="skypilot-hybrid",
            regions=[regional],
            hybrid=deepcopy(hybrid),
            provider_probe=[
                {
                    "region": region,
                    "image_id": selected["image_id"],
                    "instance_type": selected["instance_type"],
                    "subnet_id": regional["subnet_ids"][0],
                    "security_group_ids": [regional["security_group_id"]],
                    "instance_profile_arn": f"arn:aws:iam::{account}:instance-profile/{regional['instance_profile']}",
                }
            ],
        )
        profile = {key: deepcopy(value) for key, value in base.items() if key != "plan"}
        profile["plan"] = plan
        if not valid_profile(profile):
            raise ValueError(f"Rendered AWS hybrid profile is invalid for {region}")
        result[f"{prefix}-{region}"] = profile
    return result


def build_native_profile(base, hybrid, *, prefix, spot=True):
    """Keep existing connection/workload policy and delegate AWS placement to Sky."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", prefix):
        raise ValueError("Use a bounded profile prefix")
    if type(spot) is not bool:
        raise ValueError("Native purchase mode must be a boolean")
    profile = deepcopy(base)
    plan = profile["plan"]
    target = profile.get("binding", profile.get("selector", {}))
    if target.get("aws_account_id") != plan.get("provider_account_id"):
        raise ValueError("Native placement must retain the registered AWS account")
    names = {binding["instance_profile"] for binding in plan.get("regions", [])}
    if "instance_profile" in plan:
        names.add(plan["instance_profile"])
    if "aws_native_placement" in plan:
        names.add(plan["aws_native_placement"]["instance_profile"])
    if len(names) != 1:
        raise ValueError(
            "Native placement needs one existing shared EC2 instance profile"
        )
    for key in (
        "regions",
        "region",
        "image_id",
        "instance_type",
        "instance_profile",
        "vpc_name",
        "vpc_id",
        "subnet_ids",
        "security_group",
        "security_group_id",
        "provider_probe",
        "network",
        "node_bootstrap",
    ):
        plan.pop(key, None)
    plan.update(
        provider="aws",
        spot=spot,
        bootstrap_mode="skypilot-hybrid",
        aws_native_placement={
            "version": 1,
            "instance_profile": names.pop(),
            **({"spot": False} if not spot else {}),
        },
        hybrid=deepcopy(hybrid),
    )
    validate_hybrid(hybrid, plan["node_count"], plan["cluster_arn"])
    if not valid_profile(profile):
        raise ValueError("Native AWS profile is invalid")
    return {f"{prefix}-native": profile}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("base-profile", "hybrid"):
        parser.add_argument(f"--{name}-json", required=True, type=Path)
    parser.add_argument("--terraform-outputs-json", type=Path)
    parser.add_argument(
        "--native",
        action="store_true",
        help="Delegate region, AMI and networking selection to native SkyPilot",
    )
    parser.add_argument("--selections-json", type=Path)
    parser.add_argument(
        "--on-demand",
        action="store_true",
        help="Create a separately approved native On-Demand profile",
    )
    parser.add_argument("--prefix", required=True)
    args = parser.parse_args()

    def read(path):
        if path.stat().st_size > 262144:
            raise ValueError("Configuration input exceeds bound")
        return json.loads(path.read_text())

    if args.native:
        if args.selections_json or args.terraform_outputs_json:
            parser.error(
                "Native placement does not accept regional image/network selections"
            )
        print(
            json.dumps(
                build_native_profile(
                    read(args.base_profile_json),
                    read(args.hybrid_json),
                    prefix=args.prefix,
                    spot=not args.on_demand,
                ),
                sort_keys=True,
                indent=2,
            )
        )
        return
    if args.on_demand:
        parser.error("On-Demand is supported only with --native")
    if args.terraform_outputs_json is None:
        parser.error("Regional profiles require --terraform-outputs-json")
    outputs = read(args.terraform_outputs_json)
    profiles = build_profiles(
        read(args.base_profile_json),
        read(args.hybrid_json),
        outputs["aws_hybrid_region_bindings"]["value"],
        prefix=args.prefix,
        selections=read(args.selections_json) if args.selections_json else None,
    )
    print(json.dumps(profiles, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
