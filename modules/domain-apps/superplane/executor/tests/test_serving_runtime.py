"""Serving runtime authenticates HTTP and preserves streaming responses."""

import importlib.util
from pathlib import Path

import httpx
import pytest
from superplane_contracts.serving import resolve_serving_profile, vllm_args

SOURCE = Path(__file__).resolve().parents[2] / "images/serving/adp_auth.py"
spec = importlib.util.spec_from_file_location("adp_serving_test_auth", SOURCE)
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)


@pytest.mark.parametrize("path", ["/healthz", "/v1/models", "/v1/chat/completions"])
async def test_token_is_required_for_every_serving_route(tmp_path, monkeypatch, path):
    secret = tmp_path / "token"
    secret.write_text("x" * 48)
    monkeypatch.setenv("SUPERPLANE_AUTH_TOKEN_FILE", str(secret))
    calls = []

    async def upstream(scope, receive, send):
        calls.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        await send({"type": "http.response.body", "body": b"second"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth.TokenAuthentication(upstream)),
        base_url="http://test",
    ) as client:
        assert (await client.get(path)).status_code == 401
        assert (
            await client.get(path, headers={"X-Superplane-Token": "wrong"})
        ).status_code == 401
        assert not calls
        response = await client.get(path, headers={"X-Superplane-Token": "x" * 48})
        assert response.status_code == 200 and response.content == b"firstsecond"
    assert calls[0]["path"] == ("/health" if path == "/healthz" else path)
    assert b"x-superplane-token" not in dict(calls[0]["headers"])


def test_runtime_never_interpolates_model_into_shell():
    options = dict(
        model_name="org/model",
        precision="bf16",
        serving_framework="vllm",
        replicas=4,
        gpu_per_replica=1,
        tensor_parallel_size=1,
        max_model_len=8192,
    )
    assert vllm_args(options, 8000)[1] == "org/model"
    for model in [
        "--middleware",
        "$(id)",
        "org/model;id",
        "org/model\n--trust-remote-code",
    ]:
        with pytest.raises(ValueError):
            vllm_args(options | {"model_name": model}, 8000)


def test_legacy_profiles_are_not_reinterpreted():
    profile = {"plan": {"model_options": {"legacy": True}}}
    assert resolve_serving_profile(profile, {}, {}) is profile


@pytest.mark.parametrize("nodes,replicas,gpus", [(5, 1, 1), (4, 5, 1), (4, 1, 2)])
def test_template_counts_cannot_exceed_connected_capacity(nodes, replicas, gpus):
    options = dict(
        model_name="org/model",
        precision="bf16",
        serving_framework="vllm",
        replicas=replicas,
        gpu_per_replica=gpus,
        tensor_parallel_size=1,
        max_model_len=8192,
    )
    profile = {
        "plan": {
            "serving_runtime": "vllm",
            "workload": {"kind": "serving", "port": 8000},
            "node_count": 4,
            "max_gpus_per_node": 1,
        }
    }
    with pytest.raises(ValueError):
        resolve_serving_profile(profile, {"task": {"num_nodes": nodes}}, options)


def test_mixed_families_fit_even_the_smallest_allowed_choice():
    options = dict(
        model_name="org/model",
        precision="bf16",
        serving_framework="vllm",
        replicas=4,
        gpu_per_replica=1,
        tensor_parallel_size=1,
        max_model_len=None,
    )
    profile = {
        "plan": {
            "serving_runtime": "vllm",
            "workload": {"kind": "serving", "port": 8000},
            "node_count": 4,
            "max_gpus_per_node": 8,
            "accelerators": ["H100:1", "H200:8"],
        }
    }
    handoff = {"task": {"num_nodes": 4}}
    assert resolve_serving_profile(profile, handoff, options)["plan"]["node_count"] == 4
    with pytest.raises(ValueError, match="do not fit"):
        resolve_serving_profile(profile, handoff, options | {"replicas": 5})


def test_children_can_bind_disjoint_installed_hybrid_slots_without_mutating_profile():
    options = dict(
        model_name="org/model",
        precision="bf16",
        serving_framework="vllm",
        replicas=1,
        gpu_per_replica=1,
        tensor_parallel_size=1,
        max_model_len=None,
    )
    slots = [
        {"gateway_vpc_ip": f"192.0.2.{i}", "node_tunnel_ip": f"10.100.0.{i}"}
        for i in (2, 3, 4)
    ]
    profile = {
        "plan": {
            "serving_runtime": "vllm",
            "workload": {"kind": "serving", "port": 8000},
            "node_count": 3,
            "max_gpus_per_node": 1,
            "hybrid": {"nodes": slots},
        }
    }
    handoff = {"task": {"num_nodes": 1}, "operation": {"hybrid_node_slots": [slots[2]]}}
    resolved = resolve_serving_profile(profile, handoff, options)
    assert resolved["plan"]["hybrid"]["nodes"] == [slots[2]]
    assert profile["plan"]["hybrid"]["nodes"] == slots
    for selected in (
        [],
        [slots[0], slots[0]],
        [{"gateway_vpc_ip": "192.0.2.99", "node_tunnel_ip": "10.100.0.99"}],
    ):
        with pytest.raises(ValueError):
            resolve_serving_profile(
                profile,
                {**handoff, "operation": {"hybrid_node_slots": selected}},
                options,
            )


def test_explicit_slots_are_not_silently_ignored_by_legacy_profiles():
    with pytest.raises(ValueError, match="configurable hybrid"):
        resolve_serving_profile(
            {"plan": {}}, {"operation": {"hybrid_node_slots": []}}, {}
        )


def test_requested_gpu_subset_controls_sizing_without_widening_installed_choices():
    options = dict(
        model_name="org/model",
        precision="bf16",
        serving_framework="vllm",
        replicas=1,
        gpu_per_replica=4,
        tensor_parallel_size=4,
        max_model_len=8192,
    )
    profile = {
        "plan": {
            "serving_runtime": "vllm",
            "workload": {"kind": "serving", "port": 8000},
            "node_count": 4,
            "max_gpus_per_node": 8,
            "accelerators": ["L4:1", "L4:4", "A10G:4", "H100:8"],
        }
    }
    handoff = {
        "task": {
            "num_nodes": 1,
            "resources": {
                "any_of": [
                    {"accelerators": {"L4": 4}},
                    {"accelerators": {"A10G": 4}},
                ]
            },
        }
    }
    resolved = resolve_serving_profile(profile, handoff, options)
    assert resolved["plan"]["accelerators"] == ["L4:4", "A10G:4"]
    assert resolved["plan"]["workload"]["gpu_count"] == 4
    assert profile["plan"]["accelerators"] == ["L4:1", "L4:4", "A10G:4", "H100:8"]
    handoff["task"]["resources"]["any_of"].append({"accelerators": {"L4": 1}})
    with pytest.raises(ValueError, match="do not fit"):
        resolve_serving_profile(profile, handoff, options)
    handoff["task"]["resources"] = {"accelerators": {"A100": 4}}
    with pytest.raises(ValueError, match="not installed"):
        resolve_serving_profile(profile, handoff, options)


@pytest.mark.parametrize("path", ["/v1/systemone", "/invocations", "/ping"])
async def test_decision_routes_use_workspace_authentication(
    tmp_path, monkeypatch, path
):
    await test_token_is_required_for_every_serving_route(tmp_path, monkeypatch, path)


def strands_options():
    return dict(
        model_name="org/decision-model",
        precision="bf16",
        serving_framework="strands-decider",
        replicas=2,
        gpu_per_replica=1,
        tensor_parallel_size=1,
        max_model_len=2048,
    )


@pytest.mark.parametrize("concurrency", [None, 8])
def test_strands_runtime_resolves_model_and_sizing_without_changing_capacity(
    concurrency,
):
    profile = {
        "plan": {
            "serving_runtime": "strands-decider",
            "node_count": 4,
            "max_gpus_per_node": 1,
            "workload": {
                "kind": "serving",
                "port": 8000,
                "image": "example@sha256:" + "a" * 64,
            },
        }
    }
    if concurrency is not None:
        profile["plan"]["workload"]["max_concurrency"] = concurrency
    resolved = resolve_serving_profile(
        profile, {"task": {"num_nodes": 2}}, strands_options()
    )
    workload = resolved["plan"]["workload"]
    assert workload["command"] == ["python3", "/opt/adp-serving/strands.py"]
    assert workload["args"] == [
        "--model",
        "org/decision-model",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--dtype",
        "bfloat16",
        "--max-length",
        "2048",
    ] + ([] if concurrency is None else ["--max-concurrency", str(concurrency)])
    assert "max_concurrency" not in workload
    assert profile["plan"]["workload"].get("max_concurrency") == concurrency
    assert resolved["plan"]["model_options"] == strands_options()
    assert workload["image"] == profile["plan"]["workload"]["image"]
    assert profile["plan"]["node_count"] == 4
    assert resolved["plan"]["node_count"] == 2


@pytest.mark.parametrize("value", [None, True, 0, -1, 1.5, "8"])
def test_installed_strands_concurrency_must_be_positive_integer(value):
    profile = {
        "plan": {
            "serving_runtime": "strands-decider",
            "node_count": 1,
            "workload": {"kind": "serving", "port": 8000, "max_concurrency": value},
        }
    }
    with pytest.raises(ValueError, match="positive integer"):
        resolve_serving_profile(profile, {"task": {"num_nodes": 1}}, strands_options())


def test_vllm_cannot_silently_ignore_installed_concurrency():
    profile = {
        "plan": {
            "serving_runtime": "vllm",
            "node_count": 1,
            "workload": {"kind": "serving", "port": 8000, "max_concurrency": 8},
        }
    }
    with pytest.raises(ValueError, match="requires Strands Decider"):
        resolve_serving_profile(profile, {"task": {"num_nodes": 1}}, {})


@pytest.mark.parametrize(
    "change",
    [
        {"serving_framework": "vllm"},
        {"precision": "fp8"},
        {"gpu_per_replica": 2},
        {"tensor_parallel_size": 2},
        {"model_name": "$(id)"},
    ],
)
def test_strands_rejects_unsupported_options(change):
    from superplane_contracts.serving import strands_args

    with pytest.raises(ValueError):
        strands_args(strands_options() | change, 8000)


def test_decision_pod_uses_authenticated_readiness_probe():
    from types import SimpleNamespace
    from superplane_executor.workspace import Workspace
    from test_workload_boundaries import serving_plan

    plan = serving_plan()
    plan.data["workload"]["command"] = ["python3", "/opt/adp-serving/strands.py"]
    operation = SimpleNamespace(request=SimpleNamespace(parameters={}))
    objects = Workspace.objects(None, operation, {"namespace": "tenant"}, plan)
    pod = objects[0]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert container["readinessProbe"]["exec"]["command"] == [
        "python3",
        "/opt/adp-serving/probe.py",
        "8080",
    ]
    assert container["env"][0]["name"] == "SUPERPLANE_AUTH_TOKEN_FILE"
