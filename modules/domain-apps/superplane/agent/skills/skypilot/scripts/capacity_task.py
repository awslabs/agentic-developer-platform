"""Build a SkyPilot resource request; SkyPilot alone chooses the machine.

Standard library only. Writes public task JSON to stdout. Does not discover
credentials, query pricing, launch machines or configure an EKS cluster.
"""

import argparse
import json
import re
import shutil
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


class InvalidRequest(ValueError):
    pass


MODEL_FIELDS = {
    "parameters_b",
    "weight_bits",
    "kv_cache_gb_per_1024_tokens",
    "context_tokens",
    "concurrency",
    "runtime_overhead_gb",
    "gpu_memory_gb",
}


def validate_model_requirements(requirements):
    if not isinstance(requirements, dict) or set(requirements) != MODEL_FIELDS:
        raise InvalidRequest(
            "model requirements must include exactly: "
            + ", ".join(sorted(MODEL_FIELDS))
        )
    return requirements


def bounded(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise InvalidRequest(f"{label} must be between {minimum} and {maximum}")
    return value


def model_sizing(
    *,
    parameters_b,
    weight_bits,
    kv_cache_gb_per_1024_tokens,
    context_tokens,
    concurrency,
    runtime_overhead_gb,
    gpu_memory_gb,
):
    """Estimate minimum GPU count from explicit model and workload assumptions."""
    bounded(parameters_b, 1, 1000, "model parameters (billions)")
    bounded(weight_bits, 1, 32, "weight precision (bits)")
    bounded(kv_cache_gb_per_1024_tokens, 1, 1024, "KV cache GB per 1024 tokens")
    bounded(context_tokens, 1024, 1048576, "context tokens")
    bounded(concurrency, 1, 1024, "concurrency")
    bounded(runtime_overhead_gb, 1, 1024, "runtime overhead GB")
    if context_tokens % 1024:
        raise InvalidRequest("context tokens must be a multiple of 1024")
    if not isinstance(gpu_memory_gb, dict) or not gpu_memory_gb:
        raise InvalidRequest("GPU memory assumptions must name each acceptable GPU")
    for name, memory in gpu_memory_gb.items():
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_-]{0,63}", name
        ):
            raise InvalidRequest("GPU memory assumptions require GPU names")
        bounded(memory, 1, 2048, f"{name} GPU memory GB")
    weights_gb = (parameters_b * weight_bits + 7) // 8
    kv_cache_gb = kv_cache_gb_per_1024_tokens * (context_tokens // 1024) * concurrency
    required_gb = weights_gb + kv_cache_gb + runtime_overhead_gb
    return {
        "weights_gb": weights_gb,
        "kv_cache_gb": kv_cache_gb,
        "runtime_overhead_gb": runtime_overhead_gb,
        "required_gpu_memory_gb": required_gb,
        "minimum_gpu_count": {
            name: (required_gb + memory - 1) // memory
            for name, memory in gpu_memory_gb.items()
        },
    }


def operation_handoff(
    task,
    requirements,
    *,
    workspace,
    target,
    eks_region,
    budget_usd,
    deadline_utc,
    retention,
    workload_kind="serving",
):
    """Keep operation limits beside, not inside, a SkyPilot task."""
    if workload_kind not in {"serving", "batch"}:
        raise InvalidRequest("workload kind must be serving or batch")
    if workload_kind == "serving":
        validate_model_requirements(requirements)
    elif requirements is not None:
        raise InvalidRequest("batch handoff must not include model assumptions")
    if not all(
        isinstance(value, str) and value.strip() for value in (workspace, target)
    ):
        raise InvalidRequest("workspace and target are required for the operation")
    if not isinstance(eks_region, str) or not re.fullmatch(
        r"[a-z]{2}-[a-z]+-\d", eks_region
    ):
        raise InvalidRequest("workload EKS region is required")
    try:
        budget = Decimal(budget_usd)
    except (InvalidOperation, TypeError):
        raise InvalidRequest("budget USD must be a positive finite amount") from None
    if not budget.is_finite() or budget <= 0:
        raise InvalidRequest("budget USD must be a positive finite amount")
    try:
        datetime.strptime(deadline_utc, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        raise InvalidRequest(
            "deadline must be an ISO UTC timestamp ending in Z"
        ) from None
    if retention not in {"retain", "cleanup"}:
        raise InvalidRequest("retention must be retain or cleanup")
    resources = task["resources"]
    choices = resources.get("any_of", [resources])
    provider = choices[0].get("cloud") if choices else None
    aws = (
        provider == "aws"
        and type(resources["use_spot"]) is bool
        and all(
            choice.get("cloud") == "aws"
            and (
                "region" not in choice
                or re.fullmatch(r"[a-z]{2}-[a-z]+-\d", choice["region"])
            )
            for choice in choices
        )
    )
    nebius = (
        provider == "nebius"
        and type(resources["use_spot"]) is bool
        and all(
            choice.get("cloud") == "nebius"
            and re.fullmatch(r"[a-z]{2}-[a-z]+\d", choice.get("region", ""))
            for choice in choices
        )
        and len({choice["region"] for choice in choices}) == 1
    )
    if not (aws or nebius):
        raise InvalidRequest(
            "operation handoff requires an explicit AWS purchase mode, "
            "or one explicitly selected Nebius region"
        )
    regions = list(
        dict.fromkeys(choice["region"] for choice in choices if "region" in choice)
    )
    if regions and any("region" not in choice for choice in choices):
        raise InvalidRequest("Do not mix unrestricted and region-restricted choices")
    handoff = {
        "status": "planned-not-submitted",
        "task": task,
        "operation": {
            "workspace": workspace,
            "target": target,
            "eks_region": eks_region,
            "provider": provider,
            "spot": resources["use_spot"],
            "allowed_regions": regions,
            "budget_usd": str(budget),
            "deadline_utc": deadline_utc,
            "retention": retention,
            "join_path_by_region": {
                region: "native"
                if provider == "aws" and region == eks_region
                else "hybrid"
                for region in regions
            },
        },
    }
    if workload_kind == "serving":
        handoff.update(
            model_requirements=requirements, sizing=model_sizing(**requirements)
        )
    return handoff


def capacity_task(
    *,
    name,
    gpus,
    nodes,
    disk_gb,
    hold_seconds,
    clouds=(),
    region=None,
    cpus=None,
    memory_gb=None,
    spot=False,
    regions=(),
    model_requirements=None,
):
    """Return one task with a set of eligible placements, never a ranked offer.

    Cloud alternatives describe one allocation. Call separately for each cloud
    when the user needs simultaneous capacity from more than one provider.
    """
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
        raise InvalidRequest("name must be a lowercase SkyPilot cluster name")
    bounded(nodes, 1, 16, "nodes")
    bounded(disk_gb, 20, 2048, "disk GB")
    bounded(hold_seconds, 1, 86400, "hold seconds")
    if type(spot) is not bool:
        raise InvalidRequest("spot must be a boolean")
    if not isinstance(gpus, (tuple, list)) or not 1 <= len(gpus) <= 8:
        raise InvalidRequest("supply between one and eight acceptable GPU choices")
    accelerators = []
    for gpu in gpus:
        if not isinstance(gpu, str):
            raise InvalidRequest("GPU choices must use TYPE:COUNT")
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]{0,63}):([1-8])", gpu)
        if match is None:
            raise InvalidRequest("GPU choices must use TYPE:COUNT with count 1-8")
        choice = {match[1]: int(match[2])}
        if choice in accelerators:
            raise InvalidRequest("duplicate GPU choice")
        accelerators.append(choice)
    if (
        not isinstance(clouds, (tuple, list))
        or len(clouds) > 3
        or any(
            not isinstance(c, str) or c not in {"aws", "nebius", "lambda"}
            for c in clouds
        )
        or len(set(clouds)) != len(clouds)
    ):
        raise InvalidRequest("clouds must be distinct choices from aws, nebius, lambda")
    if region is not None and (
        len(clouds) != 1
        or not isinstance(region, str)
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", region)
    ):
        raise InvalidRequest("a region requires exactly one selected cloud")
    if not isinstance(regions, (tuple, list)):
        raise InvalidRequest("regions must be distinct AWS regions")
    if regions:
        if region is not None or tuple(clouds) != ("aws",) or not spot:
            raise InvalidRequest(
                "multiple regions require AWS Spot without a single region"
            )
        if (
            len(regions) > 8
            or any(
                not isinstance(candidate, str)
                or not re.fullmatch(r"[a-z]{2}-[a-z]+-\d", candidate)
                for candidate in regions
            )
            or len(set(regions)) != len(regions)
        ):
            raise InvalidRequest("regions must be distinct AWS regions")
    if model_requirements is not None:
        validate_model_requirements(model_requirements)
        aws_model = tuple(clouds) == ("aws",)
        nebius_model = (
            tuple(clouds) == ("nebius",)
            and isinstance(region, str)
            and re.fullmatch(r"[a-z]{2}-[a-z]+\d", region)
            and not regions
        )
        if not (aws_model or nebius_model):
            raise InvalidRequest(
                "model planning requires AWS with an explicit purchase mode, "
                "or one explicitly selected Nebius region"
            )
        sizing = model_sizing(**model_requirements)
        if set(sizing["minimum_gpu_count"]) != {
            next(iter(choice)) for choice in accelerators
        }:
            raise InvalidRequest("GPU memory assumptions must match every GPU choice")
        for choice in accelerators:
            gpu_name, count = next(iter(choice.items()))
            if count < sizing["minimum_gpu_count"][gpu_name]:
                raise InvalidRequest(
                    f"{gpu_name} needs at least {sizing['minimum_gpu_count'][gpu_name]} GPUs"
                )
    resources = {"disk_size": disk_gb, "use_spot": spot}
    if cpus is not None:
        resources["cpus"] = f"{bounded(cpus, 1, 1024, 'CPUs')}+"
    if memory_gb is not None:
        resources["memory"] = f"{bounded(memory_gb, 1, 16384, 'memory GB')}+"
    options = []
    for cloud in clouds or (None,):
        for candidate_region in regions or (region,):
            for accelerator in accelerators:
                option = {"accelerators": accelerator}
                if cloud is not None:
                    option["cloud"] = cloud
                if candidate_region is not None:
                    option["region"] = candidate_region
                options.append(option)
    if len(options) == 1:
        resources.update(options[0])
    else:
        resources["any_of"] = options
    return {
        "name": name,
        "num_nodes": nodes,
        "resources": resources,
        "run": f"sleep {hold_seconds}",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument(
        "--gpu",
        dest="gpus",
        action="append",
        required=True,
        help="Acceptable TYPE:COUNT per node; repeat for alternatives, not extra nodes",
    )
    parser.add_argument(
        "--nodes",
        type=int,
        required=True,
        help="Number of nodes; H100:1 with --nodes 2 requests two GPUs total",
    )
    parser.add_argument("--disk-gb", type=int, required=True)
    parser.add_argument("--hold-seconds", type=int, required=True)
    parser.add_argument("--cloud", dest="clouds", action="append", default=[])
    parser.add_argument("--region", action="append", dest="regions", default=[])
    parser.add_argument(
        "--model-requirements",
        type=argparse.FileType("r"),
        help="This workload's sizing JSON; gpu_memory_gb must match the --gpu names",
    )
    parser.add_argument(
        "--workload-kind", choices=("serving", "batch"), default="serving"
    )
    parser.add_argument("--handoff-output", type=Path)
    parser.add_argument("--workspace")
    parser.add_argument("--target")
    parser.add_argument("--eks-region")
    parser.add_argument("--budget-usd")
    parser.add_argument("--deadline-utc")
    parser.add_argument("--retention", choices=("retain", "cleanup"))
    parser.add_argument("--require-runtime", action="store_true")
    parser.add_argument("--cpus", type=int)
    parser.add_argument("--memory-gb", type=int)
    parser.add_argument("--spot", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.workload_kind == "batch" and args.model_requirements is not None:
            raise InvalidRequest("batch handoff must not include model assumptions")
        model_requirements = (
            validate_model_requirements(json.load(args.model_requirements))
            if args.model_requirements
            else None
        )
        task = capacity_task(
            name=args.name,
            gpus=args.gpus,
            nodes=args.nodes,
            disk_gb=args.disk_gb,
            hold_seconds=args.hold_seconds,
            clouds=args.clouds,
            region=args.regions[0] if len(args.regions) == 1 else None,
            regions=args.regions if len(args.regions) > 1 else (),
            cpus=args.cpus,
            memory_gb=args.memory_gb,
            spot=args.spot,
            model_requirements=model_requirements,
        )
        if args.require_runtime:
            if not shutil.which("sky"):
                raise InvalidRequest(
                    "SkyPilot CLI unavailable; keep the plan, do not launch or fall back"
                )
            if not shutil.which("adp"):
                raise InvalidRequest(
                    "ADP CLI unavailable; no authorized Superplane operation route"
                )
        operation_fields = (
            args.handoff_output,
            args.workspace,
            args.target,
            args.eks_region,
            args.budget_usd,
            args.deadline_utc,
            args.retention,
        )
        if any(field is not None for field in operation_fields):
            if any(field is None for field in operation_fields):
                raise InvalidRequest(
                    "handoff requires output, workspace, target, EKS region, budget, deadline and retention"
                )
            if args.workload_kind == "serving" and model_requirements is None:
                raise InvalidRequest("serving handoff requires model assumptions")
            handoff = operation_handoff(
                task,
                model_requirements,
                workspace=args.workspace,
                target=args.target,
                eks_region=args.eks_region,
                budget_usd=args.budget_usd,
                deadline_utc=args.deadline_utc,
                retention=args.retention,
                workload_kind=args.workload_kind,
            )
            args.handoff_output.write_text(json.dumps(handoff, indent=2) + "\n")
    except (InvalidRequest, ValueError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(task, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
