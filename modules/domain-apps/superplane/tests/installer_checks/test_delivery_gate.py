"""Bound independent Gateway/CLI/worker deliveries before domain promotion."""

import hashlib
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from installation.config import Refusal
from releases import delivery_gate

ROOT = Path(__file__).resolve().parents[5]
WORKFLOW = ROOT / ".github/workflows/superplane-k8s-deploy.yml"
ACCOUNT = "111111111111"
REGION = "us-east-1"


@pytest.fixture
def delivered(tmp_path, monkeypatch):
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    monkeypatch.chdir(repository)
    manifest = repository / "modules/gateway/cli/command-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"cli":"reviewed"}\n')
    package = repository / delivery_gate.MODULE.relative_to(ROOT) / "agent"
    package.parent.mkdir(parents=True, exist_ok=True)
    import shutil

    shutil.copytree(delivery_gate.MODULE / "agent", package)

    def commit():
        subprocess.run(["git", "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    prior = commit()
    changed = repository / "modules/domain-apps/superplane/migrations/upgrade.py"
    changed.parent.mkdir(parents=True)
    changed.write_text("migration fixture\n")
    source = commit()
    gateway_digest = "sha256:" + "a" * 64
    worker_digest = "sha256:" + "b" * 64
    worker_image = (
        f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-agent-runtime@{worker_digest}"
    )
    gateway = {
        "component": "gateway-backend",
        "source_revision": prior,
        "account_id": ACCOUNT,
        "region": REGION,
        "image_digest": gateway_digest,
        "cli_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
    }
    worker = {"revision": prior, "image": worker_image}
    observed = {
        "gateway_image": f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-gateway@{gateway_digest}",
        "worker_image": worker_image,
        "worker_registry_digest": worker_digest,
        "gateway_worker_trust": [worker_digest],
        "worker_package": {
            "image": worker_image,
            **delivery_gate.expected_package(
                lambda path: (repository / path).read_bytes()
            ),
            "helper_verified": True,
        },
    }
    return {"source_revision": source}, gateway, worker, observed, prior, commit


def check(data, selected=None):
    lock, gateway, worker, observed, _, _ = data
    return delivery_gate.validate(
        lock,
        selected or ["domain"],
        gateway,
        worker,
        observed,
        account=ACCOUNT,
        region=REGION,
    )


def test_retained_gateway_cli_and_worker_are_compatible(delivered):
    receipt = check(delivered)
    assert receipt["source_revision"] == delivered[0]["source_revision"]
    assert receipt["worker_source_revision"] == delivered[4]
    assert receipt["gateway_source_revision"] == delivered[4]


@pytest.mark.parametrize(
    "failure", ["core-only", "wrong-image", "changed-asset", "missing-helper"]
)
def test_delivery_requires_digest_bound_installed_package(delivered, failure):
    package = delivered[3]["worker_package"]
    if failure == "core-only":
        delivered[3].pop("worker_package")
    elif failure == "wrong-image":
        package["image"] = "wrong-image"
    elif failure == "changed-asset":
        package["assets"]["skills/skypilot/SKILL.md"] = "a" * 64
    else:
        package["helper_verified"] = False
    with pytest.raises(Refusal, match="installed Superplane package"):
        check(delivered)


def test_exact_gateway_cli_and_worker_can_complete_together(delivered):
    selected_source = delivered[0]["source_revision"]
    delivered[1]["source_revision"] = selected_source
    delivered[2]["revision"] = selected_source
    receipt = check(delivered, ["gateway", "cli", "worker", "domain"])
    assert receipt["gateway_source_revision"] == selected_source
    assert receipt["worker_source_revision"] == selected_source


@pytest.mark.parametrize(
    ("component", "message"),
    [
        ("gateway", "Selected Gateway"),
        ("cli", "Selected Gateway"),
        ("worker", "Selected worker"),
    ],
)
def test_selected_delivery_requires_exact_revision(delivered, component, message):
    with pytest.raises(Refusal, match=message):
        check(delivered, [component, "domain"])


@pytest.mark.parametrize(
    ("path", "message"),
    [
        (
            "modules/domain-apps/superplane/agent/skills/skypilot/SKILL.md",
            "incompatible inputs",
        ),
        ("modules/agent-factory/codex-harness/src/agent.ts", "incompatible inputs"),
        ("contracts/agent-request.json", "incompatible inputs"),
        ("modules/gateway/src/domain_proxy/superplane.py", "incompatible inputs"),
        ("modules/gateway/cli/adp-superplane.py", "incompatible inputs"),
    ],
)
def test_reused_delivery_refuses_changed_dependency(delivered, path, message):
    source = Path(path)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("changed\n")
    delivered[0]["source_revision"] = delivered[-1]()
    with pytest.raises(Refusal, match=message):
        check(delivered)


def test_changed_domain_skill_requires_exact_new_worker_delivery(delivered):
    skill = Path("modules/domain-apps/superplane/agent/skills/skypilot/SKILL.md")
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text("changed skill fixture\n")
    source = delivered[-1]()
    delivered[0]["source_revision"] = source

    with pytest.raises(Refusal, match="incompatible inputs"):
        check(delivered)

    delivered[2]["revision"] = source
    digest = "sha256:" + "c" * 64
    image = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-agent-runtime@{digest}"
    delivered[2]["image"] = image
    delivered[3].update(
        worker_image=image,
        worker_registry_digest=digest,
        gateway_worker_trust=[digest],
        worker_package={
            "image": image,
            **delivery_gate.expected_package(lambda path: Path(path).read_bytes()),
            "helper_verified": True,
        },
    )
    receipt = check(delivered, ["worker", "domain"])
    assert receipt["worker_source_revision"] == source
    assert receipt["worker_image"] == image


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gateway_image", "other@sha256:" + "a" * 64),
        ("worker_image", "other@sha256:" + "b" * 64),
        ("worker_registry_digest", "sha256:" + "c" * 64),
        ("gateway_worker_trust", []),
    ],
)
def test_live_delivery_must_match_receipt(delivered, field, value):
    delivered[3][field] = value
    with pytest.raises(Refusal, match="differ"):
        check(delivered)


def test_wrong_cli_manifest_or_source_refused(delivered):
    delivered[1]["cli_manifest_sha256"] = "0" * 64
    with pytest.raises(Refusal, match="CLI manifest differs"):
        check(delivered)
    delivered[1]["cli_manifest_sha256"] = hashlib.sha256(
        b'{"cli":"reviewed"}\n'
    ).hexdigest()
    delivered[2]["revision"] = "f" * 40
    with pytest.raises(Refusal, match="does not precede"):
        check(delivered)


def test_delivery_probe_reads_protected_pins_and_live_images_only(
    delivered, monkeypatch
):
    payloads = {
        (
            "aws",
            "ssm",
            "get-parameter",
            "/adp/dev/webhook-ingress/deployed-worker-image",
        ): {"Parameter": {"Value": json.dumps(delivered[2])}},
        (
            "aws",
            "ssm",
            "get-parameter",
            "/adp/dev/gateway/agent-authority-worker-images",
        ): {"Parameter": {"Value": delivered[3]["worker_registry_digest"]}},
        ("kubectl", "get", "deployment", "bedrockgateway"): {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "bedrockgateway",
                                "image": delivered[3]["gateway_image"],
                            }
                        ]
                    }
                }
            }
        },
        ("kubectl", "get", "scaledjob", "agent-scaledjob"): {
            "spec": {
                "jobTargetRef": {
                    "template": {
                        "spec": {
                            "containers": [{"image": delivered[3]["worker_image"]}]
                        }
                    }
                }
            }
        },
        ("aws", "ecr", "describe-images", "adp-agent-runtime"): {
            "imageDetails": [
                {
                    "registryId": ACCOUNT,
                    "repositoryName": "adp-agent-runtime",
                    "imageTags": [delivered[4]],
                    "imageDigest": delivered[3]["worker_registry_digest"],
                }
            ]
        },
    }
    calls = []

    def read(*args):
        calls.append(args)
        if "--name" in args:
            key = (*args[:3], args[args.index("--name") + 1])
        elif "--repository-name" in args:
            key = (*args[:3], args[args.index("--repository-name") + 1])
        else:
            key = args[:4]
        return payloads[key]

    monkeypatch.setattr(delivery_gate, "json_command", read)

    def package(account, region, revision, image):
        assert (account, region, revision, image) == (
            ACCOUNT,
            REGION,
            delivered[4],
            delivered[3]["worker_image"],
        )
        return delivered[3]["worker_package"]

    monkeypatch.setattr(delivery_gate, "observe_package", package)
    worker, observed = delivery_gate.observe(ACCOUNT, REGION)
    assert worker == delivered[2]
    assert observed == delivered[3]
    assert all(args[1] in {"get", "ssm", "ecr"} for args in calls)


def test_signed_gateway_run_lookup_rejects_unselected_or_missing_receipts(delivered):
    source = delivered[0]["source_revision"]
    prior = delivered[4]

    class SignedStore:
        def __init__(self):
            self.inputs = []

        def read(self, **kwargs):
            self.inputs.append(kwargs)
            return (
                json.dumps(delivered[1]).encode(),
                "hash",
                "s3://private/receipt?versionId=1",
            )

    runs = [
        {"head_sha": prior, "id": 17, "run_attempt": 1},
        {"head_sha": source, "id": 18, "run_attempt": 2},
    ]
    delivered[1]["source_revision"] = source
    store = SignedStore()
    receipt, reference = delivery_gate.receipt_from_gateway(
        store,
        runs,
        account=ACCOUNT,
        region=REGION,
        repository="example/repository",
        repository_id=42,
        source=source,
        selected=["gateway"],
    )
    assert receipt == delivered[1]
    assert reference.endswith("versionId=1")
    assert store.inputs[0]["run_id"] == 18
    assert store.inputs[0]["workflow_path"] == ".github/workflows/gateway-deploy.yml"
    delivered[1]["source_revision"] = prior
    with pytest.raises(Refusal, match="different source"):
        delivery_gate.receipt_from_gateway(
            store,
            runs,
            account=ACCOUNT,
            region=REGION,
            repository="example/repository",
            repository_id=42,
            source=source,
            selected=["gateway"],
        )
    with pytest.raises(Refusal, match="No compatible signed Gateway"):
        delivery_gate.receipt_from_gateway(
            store,
            [],
            account=ACCOUNT,
            region=REGION,
            repository="example/repository",
            repository_id=42,
            source=source,
            selected=["gateway"],
        )


def test_workflow_requires_delivery_gate_before_future_rollout():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    gate = workflow["jobs"]["delivery-gate"]
    assert "verify-release-artifact" in gate["needs"]
    assert "needs.verify-release-artifact.result == 'success'" in gate["if"]
    assert "github.ref == 'refs/heads/main'" in gate["if"]
    assert gate["permissions"]["actions"] == "read"
    assert gate["environment"] == "adp-skypilot-deploy-dev"
    assert "DOCKER_CONFIG" not in gate["env"]
    delivery = next(
        step
        for step in gate["steps"]
        if step.get("name") == "Read protected target and exact delivery receipts"
    )
    assert (
        delivery["env"]["DOCKER_CONFIG"]
        == "${{ runner.temp }}/superplane-package-docker"
    )
    artifact = next(
        step
        for step in gate["steps"]
        if step.get("uses") == "actions/download-artifact@v4"
    )
    assert (
        artifact["with"]["artifact-ids"]
        == "${{ needs.release-artifact.outputs.artifact_id }}"
    )
    assert (
        "github.event_name == 'workflow_dispatch'" in workflow["jobs"]["deploy"]["if"]
    )
