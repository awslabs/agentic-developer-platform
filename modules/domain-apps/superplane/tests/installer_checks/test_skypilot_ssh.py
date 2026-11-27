"""Native SkyPilot bootstrap reaches nodes without opening sibling workloads."""

import pytest

from installation.config import Refusal, validate
from installation.manifests import render


def ssh_rules(doc):
    return [
        rule
        for rule in doc["spec"].get("egress", [])
        if {"port": 22, "protocol": "TCP"} in rule.get("ports", [])
    ]


@pytest.mark.parametrize("cidr", ["0.0.0.0/0", "10.42.0.0/16", "203.0.113.7/32"])
def test_ssh_is_explicit_and_only_for_skypilot(environment, release, cidr):
    environment["skypilot_ssh_cidrs"] = [cidr]
    validate(environment, release)
    policies = [
        doc for doc in render(environment, release) if doc["kind"] == "NetworkPolicy"
    ]
    sky = next(doc for doc in policies if doc["metadata"]["name"] == "skypilot-api")
    assert sky["spec"]["podSelector"] == {
        "matchLabels": {"app.kubernetes.io/name": "skypilot-api"}
    }
    (rule,) = ssh_rules(sky)
    assert rule["ports"] == [{"port": 22, "protocol": "TCP"}]
    block = rule["to"][0]["ipBlock"]
    assert block["cidr"] == cidr
    if cidr == "0.0.0.0/0":
        assert set(block["except"]) == {
            "169.254.0.0/16",
            "127.0.0.0/8",
            "0.0.0.0/8",
            "224.0.0.0/4",
            "240.0.0.0/4",
        }
    else:
        assert "except" not in block
    assert all(not ssh_rules(doc) for doc in policies if doc is not sky)


def test_ssh_is_disabled_by_default(environment, release):
    assert all(
        not ssh_rules(doc)
        for doc in render(environment, release)
        if doc["kind"] == "NetworkPolicy"
    )


@pytest.mark.parametrize(
    "values",
    [
        None,
        "0.0.0.0/0",
        [None],
        [123],
        ["::/0"],
        ["10.42.0.1/16"],
        ["169.254.169.254/32"],
        ["127.0.0.1/32"],
        ["224.0.0.0/4"],
    ],
)
def test_invalid_or_prohibited_ssh_destinations_fail_closed(
    environment, release, values
):
    environment["skypilot_ssh_cidrs"] = values
    with pytest.raises(Refusal, match="skypilot_ssh_cidrs"):
        validate(environment, release)
    with pytest.raises(Refusal, match="skypilot_ssh_cidrs"):
        render(environment, release)
