"""Resolve serving requests against installed runtime and capacity, without I/O."""

from copy import deepcopy
import re

MODEL_FIELDS = {
    "model_name",
    "precision",
    "serving_framework",
    "replicas",
    "gpu_per_replica",
    "tensor_parallel_size",
    "max_model_len",
}


def vllm_args(options, port):
    """Build argv rather than interpolating user input into a shell command."""
    if (
        set(options) != MODEL_FIELDS
        or options["serving_framework"] != "vllm"
        or not isinstance(options["model_name"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,499}", options["model_name"])
        or options["precision"] not in {"fp16", "bf16", "fp8", "awq", "int8"}
        or any(
            type(options[k]) is not int or options[k] < 1
            for k in ("replicas", "gpu_per_replica", "tensor_parallel_size")
        )
        or options["tensor_parallel_size"] > options["gpu_per_replica"]
        or (
            options["max_model_len"] is not None
            and (
                type(options["max_model_len"]) is not int
                or options["max_model_len"] < 1
            )
        )
    ):
        raise ValueError("invalid serving model or sizing options")
    args = [
        "--model",
        options["model_name"],
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
        "--tensor-parallel-size",
        str(options["tensor_parallel_size"]),
    ]
    precision = options["precision"]
    if precision in {"fp16", "bf16"}:
        args += ["--dtype", {"fp16": "float16", "bf16": "bfloat16"}[precision]]
    else:
        args += [
            "--quantization",
            {"int8": "compressed-tensors"}.get(precision, precision),
        ]
    if options["max_model_len"] is not None:
        args += ["--max-model-len", str(options["max_model_len"])]
    return args


def resolve_serving_profile(profile, handoff, options):
    """Opt-in runtime templates take model/counts from each reviewed request.

    An installed node roster is available network capacity, not a scenario list.
    Existing exact profiles retain their previous interpretation.
    """
    installed = profile["plan"]
    if "serving_runtime" not in installed:
        return profile
    if (
        installed["serving_runtime"] != "vllm"
        or installed["workload"]["kind"] != "serving"
    ):
        raise ValueError("unsupported installed serving runtime")
    resolved = deepcopy(profile)
    plan = resolved["plan"]
    count = handoff["task"]["num_nodes"]
    if type(count) is not int or not 1 <= count <= installed["node_count"]:
        raise ValueError("requested nodes exceed installed network capacity")
    args = vllm_args(options, plan["workload"]["port"])
    per_node = min(
        [plan["max_gpus_per_node"]]
        + [int(choice.rsplit(":", 1)[1]) for choice in plan.get("accelerators", [])]
    )
    slots = count * (per_node // options["gpu_per_replica"])
    if options["replicas"] > slots:
        raise ValueError("requested replicas do not fit selected nodes")
    plan["node_count"] = count
    if "hybrid" in plan:
        plan["hybrid"]["nodes"] = plan["hybrid"]["nodes"][:count]
    plan["model_options"] = deepcopy(options)
    plan["workload"].update(
        command=["python3", "/opt/adp-serving/serve.py"],
        args=args,
        gpu_count=options["gpu_per_replica"],
    )
    return resolved
