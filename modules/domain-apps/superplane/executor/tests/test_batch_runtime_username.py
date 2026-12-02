"""Numeric workload UIDs resolve cache usernames before imports; failures are visible."""

import importlib.util
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from superplane_executor.workspace import Workspace

BASELINE = Path(__file__).resolve().parents[1] / "workload_baselines/nebius.py"
spec = importlib.util.spec_from_file_location("runtime_baseline", BASELINE)
nebius = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nebius)


def container_for(case):
    plan = SimpleNamespace(
        data={"version": 5, "workload": {**nebius.workload(case), "name": "test"}},
        cluster_name="owned",
    )
    operation = SimpleNamespace(
        request=SimpleNamespace(parameters={}),
        max_runtime_seconds=2700,
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                runtime_deadline=datetime.now(UTC) + timedelta(seconds=2700)
            )
        ),
    )
    job = Workspace.objects(None, operation, {"namespace": "owned"}, plan)[0]
    return job["spec"]["template"]["spec"]["containers"][0]


def runtime_env(container):
    env = dict(os.environ)
    for key in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        env.pop(key, None)
    env.update({item["name"]: item["value"] for item in container.get("env", [])})
    return env


# Reproduce the precise failing passwd lookup without needing root in CI.
MISSING_PASSWD = """import getpass,pwd

def missing_uid(uid):
    raise KeyError("getpwuid(): uid not found: 65532")
pwd.getpwuid = missing_uid
"""


@pytest.mark.parametrize("case", ["gpu", "qwen", "nccl"])
async def test_username_available_before_batch_imports(case):
    container = container_for(case)
    assert container["securityContext"]["runAsUser"] == 65532
    assert container["securityContext"]["runAsNonRoot"] is True
    code = MISSING_PASSWD + "assert getpass.getuser() == 'superplane'\n"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=runtime_env(container),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    original_env = runtime_env({})
    original = subprocess.run(
        [sys.executable, "-c", code],
        env=original_env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert original.returncode != 0
    assert "uid not found: 65532" in original.stderr


@pytest.mark.parametrize("fails", [False, True])
def test_qwen_shell_success_and_bounded_failure_diagnostic(tmp_path, fails):
    module = tmp_path / "vllm/entrypoints/openai"
    module.mkdir(parents=True)
    marker = tmp_path / "verified"
    log = tmp_path / "vllm.log"
    if fails:
        code = (
            "import sys;print('x'*20000);print('captured startup failure');sys.exit(9)"
        )
    else:
        code = MISSING_PASSWD + (
            "assert getpass.getuser() == 'superplane'\n"
            f"open({str(marker)!r},'w').write('verified')\n"
            "import time;time.sleep(30)\n"
        )
    (module / "api_server.py").write_text(code)
    container = container_for("qwen")
    env = runtime_env(container)
    env["PYTHONPATH"] = str(tmp_path)
    script = (
        container["args"][0]
        .replace("/tmp/vllm.log", str(log))
        .replace("/tmp/adp-model-verification.ok", str(marker))
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=12,
    )
    if fails:
        assert result.returncode == 1
        assert "ADP_QWEN_SERVER_EXITED\n" in result.stderr
        assert result.stderr.endswith("captured startup failure\n")
        assert len(result.stderr.encode()) <= 16384 + len("ADP_QWEN_SERVER_EXITED\n")
        assert not marker.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert marker.read_text() == "verified"
        assert result.stderr == ""
