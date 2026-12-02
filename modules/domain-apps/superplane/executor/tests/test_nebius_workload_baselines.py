import copy
import json

import pytest

import importlib.util
from pathlib import Path


def fixture_module(name):
    path = Path(__file__).resolve().parents[1] / "workload_baselines" / (name + ".py")
    spec = importlib.util.spec_from_file_location("baseline_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nebius, qwen_probe = fixture_module("nebius"), fixture_module("qwen_probe")


def observations():
    job = {"metadata": {"uid": "job-original"}, "status": {"succeeded": 2}}
    nodes = {}
    pods = []
    expected = {}
    for rank in (0, 1):
        name = f"owned-{rank}"
        uid = f"node-{rank}"
        expected[name] = uid
        nodes[name] = {
            "metadata": {"name": name, "uid": uid},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {"nvidia.com/gpu": "1"},
            },
        }
        pods.append(
            {
                "metadata": {
                    "name": f"pod-{rank}",
                    "uid": f"pod-uid-{rank}",
                    "annotations": {
                        "batch.kubernetes.io/job-completion-index": str(rank)
                    },
                    "ownerReferences": [
                        {"kind": "Job", "uid": "job-original", "controller": True}
                    ],
                },
                "spec": {"nodeName": name},
                "status": {"phase": "Running", "podIP": f"10.1.0.{rank + 2}"},
            }
        )
    return job, pods, nodes, expected


def nccl_logs():
    return {
        f"pod-uid-{rank}": "ADP_NCCL_RESULT "
        + json.dumps(
            {
                "rank": rank,
                "world": 2,
                "backend": "nccl",
                "sum": 1048576.0,
                "passed": True,
            }
        )
        for rank in (0, 1)
    }


def test_pins_and_finite_runners_are_explicit():
    for case in ("gpu", "qwen", "nccl"):
        spec = nebius.workload(case)
        assert "@sha256:" in spec["image"] and "latest" not in spec["image"]
        assert (
            spec["gpu_count"] == 1 and spec["kind"] == "batch" and spec["port"] is None
        )
        if case != "qwen":
            compile(spec["args"][0], "<workload>", "exec")
    assert nebius.MODEL_REVISION in nebius.QWEN_CODE
    assert "--enable-auto-tool-choice" in nebius.QWEN_CODE
    assert nebius.workload("qwen")["memory"] == "128Gi"
    assert nebius.recommendations("nccl")["batch_parallelism"] == 2
    assert nebius.recommendations("nccl")["node_count"] == 2
    assert len(nebius.qwen_probe_command()[2]) < 3000


def test_rendezvous_binds_controller_indexes_and_current_owned_node_uids():
    job, pods, nodes, expected = observations()
    value = nebius.rendezvous(job, list(reversed(pods)), nodes, expected)
    assert value["pod_ips"] == ["10.1.0.2", "10.1.0.3"]
    assert value["node_uids"] == ["node-0", "node-1"]
    assert json.loads(nebius.rendezvous_command(value)[-1]) == value


@pytest.mark.parametrize(
    "failure",
    [
        "wrong-job",
        "same-node",
        "replaced-node",
        "missing-index",
        "duplicate-index",
        "not-running",
        "node-not-ready",
        "wrong-gpus",
    ],
)
def test_rendezvous_rejects_false_two_node_proof(failure):
    job, pods, nodes, expected = observations()
    if failure == "wrong-job":
        pods[1]["metadata"]["ownerReferences"][0]["uid"] = "another-job"
    if failure == "same-node":
        pods[1]["spec"]["nodeName"] = "owned-0"
    if failure == "replaced-node":
        nodes["owned-1"]["metadata"]["uid"] = "replacement-node"
    if failure == "missing-index":
        pods[0]["metadata"]["annotations"] = {}
    if failure == "duplicate-index":
        pods[1]["metadata"]["annotations"][
            "batch.kubernetes.io/job-completion-index"
        ] = "0"
    if failure == "not-running":
        pods[1]["status"]["phase"] = "Pending"
    if failure == "node-not-ready":
        nodes["owned-1"]["status"]["conditions"][0]["status"] = "False"
    if failure == "wrong-gpus":
        nodes["owned-1"]["status"]["allocatable"]["nvidia.com/gpu"] = "8"
    with pytest.raises(ValueError):
        nebius.rendezvous(job, pods, nodes, expected)


def test_nccl_oracle_requires_both_actual_succeeded_ranks():
    job, pods, nodes, expected = observations()
    for pod in pods:
        pod["status"]["phase"] = "Succeeded"
    results = nebius.verify_nccl(job, pods, nodes, expected, nccl_logs())
    assert [r["rank"] for r in results] == [0, 1]
    assert [r["node_uid"] for r in results] == ["node-0", "node-1"]
    logs = nccl_logs()
    logs["pod-uid-1"] = logs["pod-uid-0"]
    with pytest.raises(ValueError):
        nebius.verify_nccl(job, pods, nodes, expected, logs)
    pods[1]["status"]["phase"] = "Running"
    with pytest.raises(ValueError):
        nebius.verify_nccl(job, pods, nodes, expected, nccl_logs())


def test_gpu_oracle_rejects_echoed_pass_without_computation():
    with pytest.raises(ValueError):
        nebius.verify_gpu("GPU PASSED")
    with pytest.raises(ValueError):
        nebius.verify_gpu(
            "ADP_GPU_RESULT "
            + json.dumps({"gpus": 1, "device": "H100", "sum": 0, "passed": True})
        )
    assert nebius.verify_gpu(
        "ADP_GPU_RESULT "
        + json.dumps(
            {"gpus": 1, "device": "NVIDIA H100 80GB", "sum": 4096.0, "passed": True}
        )
    )["passed"]


def qwen_responses():
    return [
        {"object": "list", "data": [{"id": qwen_probe.MODEL}]},
        {
            "model": qwen_probe.MODEL,
            "usage": {"completion_tokens": 20},
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "def longest_palindrome(s): return s",
                    }
                }
            ],
        },
        {
            "model": qwen_probe.MODEL,
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "calculator",
                                    "arguments": '{"expression":"sqrt(144)"}',
                                },
                            }
                        ]
                    },
                }
            ],
        },
    ]


def test_qwen_marks_completion_only_after_all_real_response_oracles(
    monkeypatch, tmp_path, capsys
):
    responses = iter(qwen_responses())
    marker = tmp_path / "done"
    monkeypatch.setattr(qwen_probe, "MARKER", marker)
    monkeypatch.setattr(qwen_probe, "request", lambda *args: next(responses))
    assert qwen_probe.main() == 0
    assert json.loads(marker.read_text())["cases"] == ["models", "chat", "tool_call"]
    assert "ADP_QWEN_RESULT " in capsys.readouterr().out


@pytest.mark.parametrize(
    "failure", ["wrong-model", "empty-chat", "no-tool", "wrong-expression"]
)
def test_qwen_failed_probe_never_marks_job_success(monkeypatch, tmp_path, failure):
    responses = copy.deepcopy(qwen_responses())
    if failure == "wrong-model":
        responses[0]["data"][0]["id"] = "unapproved-model"
    if failure == "empty-chat":
        responses[1]["choices"][0]["message"]["content"] = ""
    if failure == "no-tool":
        responses[2]["choices"][0]["finish_reason"] = "stop"
    if failure == "wrong-expression":
        responses[2]["choices"][0]["message"]["tool_calls"][0]["function"][
            "arguments"
        ] = '{"expression":"sqrt(121)"}'
    values = iter(responses)
    marker = tmp_path / "done"
    monkeypatch.setattr(qwen_probe, "MARKER", marker)
    monkeypatch.setattr(qwen_probe, "request", lambda *args: next(values))
    with pytest.raises(ValueError):
        qwen_probe.main()
    assert not marker.exists()


def test_original_agent_receives_exact_pinned_workload_helpers():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "agent/package-manifest.json").read_text())
    for name in ("nebius.py", "qwen_probe.py"):
        asset = "skills/skypilot/scripts/workload_baselines/" + name
        assert asset in manifest["assets"]
        assert (root / "agent" / asset).read_bytes() == (
            root / "executor/workload_baselines" / name
        ).read_bytes()
