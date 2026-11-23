"""Exercise actual Kubernetes AND/OR label selection for the maintained plugin."""

from pathlib import Path

import pytest
import yaml

MANIFEST = Path(__file__).parent / "k8s/registered-gpu-device-plugin.yaml"


def selected(labels):
    pod = yaml.safe_load(MANIFEST.read_text())["spec"]["template"]["spec"]
    if any(labels.get(k) != v for k, v in pod["nodeSelector"].items()):
        return False
    terms = pod["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"]
    return any(
        all(
            expression["key"] in labels
            if expression["operator"] == "Exists"
            else labels.get(expression["key"]) in expression["values"]
            for expression in term["matchExpressions"]
        )
        for term in terms
    )


@pytest.mark.parametrize(
    "extra,expected",
    [
        (
            {
                "node.kubernetes.io/instance-type": "g4dn.xlarge",
                "superplane.ai/capacity": "owned",
            },
            True,
        ),
        (
            {
                "eks.amazonaws.com/compute-type": "hybrid",
                "superplane.ai/capacity": "owned",
            },
            True,
        ),
        ({"node.kubernetes.io/instance-type": "g4dn.xlarge"}, False),
        ({"eks.amazonaws.com/compute-type": "hybrid"}, False),
        ({"node.kubernetes.io/instance-type": "ml.p5.48xlarge"}, False),
        (
            {
                "node.kubernetes.io/instance-type": "ml.p5.48xlarge",
                "superplane.ai/capacity": "owned",
            },
            False,
        ),
        (
            {
                "node.kubernetes.io/instance-type": "p4d.24xlarge",
                "superplane.ai/capacity": "owned",
            },
            False,
        ),
        (
            {
                "eks.amazonaws.com/compute-type": "hybrid",
                "superplane.ai/capacity": "owned",
                "kubernetes.io/arch": "arm64",
            },
            False,
        ),
        (
            {
                "eks.amazonaws.com/compute-type": "hybrid",
                "superplane.ai/capacity": "owned",
                "kubernetes.io/os": "windows",
            },
            False,
        ),
    ],
)
def test_native_and_hybrid_require_owned_capacity_on_linux_amd64(extra, expected):
    assert (
        selected({"kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64", **extra})
        is expected
    )


def test_hybrid_toleration_is_exact_and_image_remains_pinned():
    pod = yaml.safe_load(MANIFEST.read_text())["spec"]["template"]["spec"]
    assert {
        "key": "eks.amazonaws.com/compute-type",
        "operator": "Equal",
        "value": "hybrid",
        "effect": "NoSchedule",
    } in pod["tolerations"]
    assert all(t.get("key") for t in pod["tolerations"])
    assert pod["containers"][0]["image"].endswith(
        "@sha256:720a6524aaf3f1ad74b4a7e9ef40e8318a8b86de49ef2fb11b7a0cdc6f7b8112"
    )
