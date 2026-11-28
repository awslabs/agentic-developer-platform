"""Prepare additive serving profiles from installed capacity and runtime inputs.

This source-only command prints a candidate environment. It does not install
policy, read credentials, provision resources or change an existing profile.
"""

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re

from superplane_contracts.registered_profiles import valid_profile
from superplane_executor.nebius_hybrid_plan import validate as validate_hybrid

from .controller_profiles import policy


def extend(environment, recipes):
    result = deepcopy(environment)
    profiles = result["controller_profiles"]["tenants"][result["org_id"]][
        "registered_profiles"
    ]
    original = deepcopy(profiles)
    for name, recipe in recipes.items():
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name) or name in profiles:
            raise ValueError("Each added profile needs a new valid identity")
        if set(recipe) - {
            "capacity_profile",
            "runtime_profile",
            "accelerators",
            "spot",
        }:
            raise ValueError("Unsupported serving profile recipe field")
        source = original[recipe["capacity_profile"]]
        runtime = original[recipe["runtime_profile"]]
        profile = deepcopy(source)
        plan, serving = profile["plan"], runtime["plan"]
        if (
            not valid_profile(source)
            or not valid_profile(runtime)
            or serving.get("serving_runtime") not in {"vllm", "strands-decider"}
            or serving["workload"]["kind"] != "serving"
        ):
            raise ValueError(
                "Use valid installed capacity and reusable serving profiles"
            )
        identity = (
            "cluster_id",
            "cluster_arn",
            "endpoint",
            "namespace",
            "provider_account_id",
            "credential_reference",
        )
        if any(plan[key] != serving[key] for key in identity) or {
            k: v for k, v in source.items() if k != "plan"
        } != {k: v for k, v in runtime.items() if k != "plan"}:
            raise ValueError(
                "Capacity and runtime must retain the same registered destination"
            )
        for key in (
            "workload",
            "model_options",
            "serving_runtime",
            "serving_auth_contract",
            "node_count",
            "max_cost_micros",
            "max_runtime_seconds",
        ):
            plan[key] = deepcopy(serving[key])
        for key in ("cpus", "memory_gb", "disk_size"):
            plan[key] = max(plan[key], serving[key])
        plan.pop("batch_parallelism", None)
        if "hybrid" in plan:
            # Reuse the installed interface/address roster, preserving the source
            # provider's bootstrap versions (for example Jammy versus Noble).
            for key in (
                "gateway",
                "role_arn",
                "role_id",
                "trust_sha256",
                "eks_remote_node_cidrs",
            ):
                if plan["hybrid"][key] != serving["hybrid"][key]:
                    raise ValueError(
                        "Runtime roster must use the same gateway and hybrid identity"
                    )
            plan["hybrid"]["nodes"] = deepcopy(serving["hybrid"]["nodes"])
            validate_hybrid(plan["hybrid"], plan["node_count"], plan["cluster_arn"])
        if "accelerators" in recipe:
            accelerators = recipe["accelerators"]
            if (
                plan["provider"] != "aws"
                or not isinstance(accelerators, list)
                or not accelerators
                or any(
                    not isinstance(a, str)
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*:[1-8]", a)
                    for a in accelerators
                )
            ):
                raise ValueError("Supply explicit eligible AWS accelerator choices")
            plan["accelerators"] = list(dict.fromkeys(accelerators))
            plan["physical_gpus"] = plan["max_gpus_per_node"] = max(
                int(a.rsplit(":", 1)[1]) for a in accelerators
            )
        if "spot" in recipe:
            if type(recipe["spot"]) is not bool:
                raise ValueError("Purchase mode must be explicit")
            plan["spot"] = recipe["spot"]
            if "aws_native_placement" in plan:
                plan["aws_native_placement"]["spot"] = recipe["spot"]
        if not valid_profile(profile):
            raise ValueError(f"Serving profile contract refused {name}")
        profiles[name] = profile
    policy(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", type=Path, required=True)
    parser.add_argument("--recipes", type=Path, required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            extend(
                json.loads(args.environment.read_text()),
                json.loads(args.recipes.read_text()),
            ),
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
