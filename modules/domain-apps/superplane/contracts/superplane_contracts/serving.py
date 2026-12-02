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
RUNTIMES = {
    "vllm": "/opt/adp-serving/serve.py",
    "strands-decider": "/opt/adp-serving/strands.py",
}


def validate_options(options, runtime):
    if (
        set(options) != MODEL_FIELDS
        or options["serving_framework"] != runtime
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


def vllm_args(options, port):
    """Build argv rather than interpolating user input into a shell command."""
    validate_options(options, "vllm")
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


def strands_args(options, port, *, max_concurrency=None):
    """Strands v2 uses its decision engine on one device per replica."""
    validate_options(options, "strands-decider")
    if (
        options["precision"] not in {"fp16", "bf16"}
        or options["gpu_per_replica"] != 1
        or options["tensor_parallel_size"] != 1
    ):
        raise ValueError("Strands Decider requires fp16/bf16 and one GPU per replica")
    args = [
        "--model",
        options["model_name"],
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
        "--dtype",
        {"fp16": "float16", "bf16": "bfloat16"}[options["precision"]],
    ]
    if options["max_model_len"] is not None:
        args += ["--max-length", str(options["max_model_len"])]
    if max_concurrency is not None:
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("Strands max_concurrency must be a positive integer")
        args += ["--max-concurrency", str(max_concurrency)]
    return args


def render_serving_workload(plan, options):
    """Render installed runtime options before validating an execution workload."""
    runtime = plan["serving_runtime"]
    if runtime not in RUNTIMES or plan["workload"]["kind"] != "serving":
        raise ValueError("unsupported installed serving runtime")
    workload = deepcopy(plan["workload"])
    renderer = vllm_args if runtime == "vllm" else strands_args
    runtime_options = {}
    if "max_concurrency" in workload:
        concurrency = workload.pop("max_concurrency")
        if runtime != "strands-decider":
            raise ValueError("installed max_concurrency requires Strands Decider")
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("Strands max_concurrency must be a positive integer")
        runtime_options["max_concurrency"] = concurrency
    workload.update(
        command=["python3", RUNTIMES[runtime]],
        args=renderer(options, workload["port"], **runtime_options),
        gpu_count=options["gpu_per_replica"],
    )
    return workload


def resolve_serving_profile(profile, handoff, options):
    """Opt-in runtime templates take model/counts from each reviewed request.

    An installed node roster is available network capacity, not a scenario list.
    Existing exact profiles retain their previous interpretation.
    """
    installed = profile["plan"]
    selected = handoff.get("operation", {}).get("hybrid_node_slots")
    if selected is not None and (
        "serving_runtime" not in installed or "hybrid" not in installed
    ):
        raise ValueError("explicit hybrid slots require a configurable hybrid runtime")
    if "serving_runtime" not in installed:
        return profile
    if (
        installed["serving_runtime"] not in RUNTIMES
        or installed["workload"]["kind"] != "serving"
    ):
        raise ValueError("unsupported installed serving runtime")
    resolved = deepcopy(profile)
    plan = resolved["plan"]
    count = handoff["task"]["num_nodes"]
    if type(count) is not int or not 1 <= count <= installed["node_count"]:
        raise ValueError("requested nodes exceed installed network capacity")
    workload = render_serving_workload(installed, options)
    # An installed catalogue is the permitted envelope. Size against the choices
    # this request actually offers SkyPilot, retaining every selected fallback.
    # A one-GPU catalogue entry must not prohibit selecting a four-GPU instance.
    resources = handoff["task"].get("resources")
    if resources is not None and "accelerators" in plan:
        choices = resources.get("any_of", [resources])
        if not isinstance(choices, list) or not choices:
            raise ValueError("serving capacity choices are missing")
        requested = set()
        for choice in choices:
            accelerators = choice.get("accelerators")
            if not isinstance(accelerators, dict) or len(accelerators) != 1:
                raise ValueError("serving capacity requires an explicit accelerator")
            for gpu, quantity in accelerators.items():
                if type(quantity) is not int or quantity < 1:
                    raise ValueError("invalid serving accelerator count")
                requested.add(f"{gpu}:{quantity}")
        if not requested <= set(plan["accelerators"]):
            raise ValueError("serving accelerator choice is not installed")
        plan["accelerators"] = [
            choice for choice in plan["accelerators"] if choice in requested
        ]
    per_node = min(
        [plan["max_gpus_per_node"]]
        + [int(choice.rsplit(":", 1)[1]) for choice in plan.get("accelerators", [])]
    )
    slots = count * (per_node // options["gpu_per_replica"])
    if options["replicas"] > slots:
        raise ValueError("requested replicas do not fit selected nodes")
    plan["node_count"] = count
    if "hybrid" in plan:
        roster = plan["hybrid"]["nodes"]
        if selected is not None:
            if (
                not isinstance(selected, list)
                or len(selected) != count
                or any(
                    not isinstance(slot, dict) or slot not in roster
                    for slot in selected
                )
                or any(
                    len({slot[key] for slot in selected}) != count
                    for key in ("gateway_vpc_ip", "node_tunnel_ip")
                )
            ):
                raise ValueError(
                    "selected hybrid slots must be a unique installed subset"
                )
            plan["hybrid"]["nodes"] = deepcopy(selected)
        else:
            plan["hybrid"]["nodes"] = roster[:count]
    plan["model_options"] = deepcopy(options)
    plan["workload"] = workload
    return resolved
