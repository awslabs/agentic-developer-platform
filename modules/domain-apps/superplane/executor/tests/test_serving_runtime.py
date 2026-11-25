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
