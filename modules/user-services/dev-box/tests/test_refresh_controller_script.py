"""refresh-controller.sh converges the live controller with the checkout, or does nothing.

Three paths matter and are proven here with a fake ``kubectl`` on PATH (no cluster):
the no-op when Dev Box is not deployed, the exact sequence when it is, and the
refusal of a floating image tag. Seen on dev 2026-10-18: #8208 merged, the gateway
rolled twice, and the controller kept the old code and image for six hours because
nothing called this path.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refresh-controller.sh"
GATEWAY_IMAGE = (
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "a" * 64
)
RELEASED_IMAGE = (
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "b" * 64
)

FAKE_KUBECTL = """#!/usr/bin/env bash
# Records every invocation; answers the reads the script performs.
echo "$*" >> "$FAKE_KUBECTL_LOG"
case "$*" in
  *"get deploy/dev-box-controller"*) [ "$FAKE_CONTROLLER_PRESENT" = "1" ] && exit 0 || exit 1 ;;
  *"get deploy bedrockgateway"*) printf '%s' "$FAKE_GATEWAY_IMAGE" ;;
  *"get deploy/dev-box-controller -o jsonpath"*) printf '%s' "$FAKE_GATEWAY_IMAGE" ;;
  *"create configmap"*) printf 'apiVersion: v1\\nkind: ConfigMap\\n' ;;
  *"apply -f -"*) cat >/dev/null ;;
  *"patch deploy/dev-box-controller"*) ;;
  *"rollout status"*) [ "$FAKE_ROLLOUT_OK" = "1" ] && exit 0 || exit 1 ;;
  *"logs deploy/dev-box-controller"*) echo "controller log line" ;;
esac
exit 0
"""


@pytest.fixture
def fake_kubectl(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(kubectl.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "kubectl.log"
    log.write_text("")

    def run(*args, present=True, rollout_ok=True, gateway_image=GATEWAY_IMAGE):
        env = {
            **os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "FAKE_KUBECTL_LOG": str(log),
            "FAKE_CONTROLLER_PRESENT": "1" if present else "0",
            "FAKE_ROLLOUT_OK": "1" if rollout_ok else "0",
            "FAKE_GATEWAY_IMAGE": gateway_image,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True
        )
        return result, log.read_text().splitlines()

    return run


def test_no_controller_is_a_clean_no_op(fake_kubectl):
    result, calls = fake_kubectl(present=False)
    assert result.returncode == 0, result.stderr
    assert "nothing to refresh" in result.stdout
    assert all("get deploy/dev-box-controller" in c for c in calls), calls


def test_refresh_applies_code_then_patches_image_and_revision_then_waits(fake_kubectl):
    result, calls = fake_kubectl(
        "--image", RELEASED_IMAGE, "--source-revision", "f" * 40
    )
    assert result.returncode == 0, result.stderr
    kinds = [c.split()[2] if c.startswith("-n") else c.split()[0] for c in calls]
    assert (
        "create" in kinds
        and "apply" in kinds
        and "patch" in kinds
        and "rollout" in kinds
    )
    assert kinds.index("apply") < kinds.index("patch") < kinds.index("rollout"), kinds
    patch = next(c for c in calls if " patch " in c)
    body = json.loads(patch.split(" -p ", 1)[1])
    containers = body["spec"]["template"]["spec"]["containers"]
    assert containers == [{"name": "dev-box-controller", "image": RELEASED_IMAGE}]
    assert (
        body["spec"]["template"]["metadata"]["annotations"][
            "adp.aws-e.io/source-revision"
        ]
        == "f" * 40
    )
    assert RELEASED_IMAGE in result.stdout


def test_image_defaults_to_the_gateway_image_the_environment_runs(fake_kubectl):
    result, calls = fake_kubectl("--source-revision", "1" * 40)
    assert result.returncode == 0, result.stderr
    patch = next(c for c in calls if " patch " in c)
    assert GATEWAY_IMAGE in patch


def test_floating_tag_is_refused_before_any_write(fake_kubectl):
    result, calls = fake_kubectl(
        "--image", "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gateway:latest"
    )
    assert result.returncode == 2
    assert "pinned by digest" in result.stderr
    assert not any(" patch " in c or " apply " in c for c in calls), calls


def test_failed_rollout_prints_logs_and_fails(fake_kubectl):
    result, calls = fake_kubectl("--image", RELEASED_IMAGE, rollout_ok=False)
    assert result.returncode == 1
    assert any("logs deploy/dev-box-controller" in c for c in calls)
    assert "did not become ready" in result.stderr


def test_dry_run_reads_but_never_writes(fake_kubectl):
    result, calls = fake_kubectl("--dry-run", "--image", RELEASED_IMAGE)
    assert result.returncode == 0, result.stderr
    assert "dry-run" in result.stdout
    assert not any(
        " patch " in c or " apply " in c or " rollout " in c for c in calls
    ), calls
