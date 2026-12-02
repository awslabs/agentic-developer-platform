"""A sibling profile must have its own fresh, bound readiness proof."""

import hashlib
import json
from datetime import UTC, datetime

import pytest
from superplane_executor import registered_profile_probe as module


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.mark.parametrize("reuse_first_proof", [False, True])
async def test_each_regional_profile_is_inspected_independently(
    monkeypatch, reuse_first_proof
):
    profiles = {
        "aws-east": {"region": "us-east-2"},
        "aws-west": {"region": "us-west-1"},
    }
    binding = {"cluster": "existing"}

    def probe(path, org, adp, selected, checks, *, required_checks, profile_id=None):
        ids = [profile_id] if profile_id else sorted(profiles)
        ready = all(checks.get(name) is True for name in required_checks)
        return {
            "available": ready,
            "profiles": ids,
            "missing": [] if ready else list(required_checks),
        }

    monkeypatch.setattr(module, "probe_registered_profiles", probe)
    monkeypatch.setattr(
        module, "installed_profile", lambda path, org, adp, key, selected: profiles[key]
    )
    calls = []

    async def inspect(selected, key, profile):
        calls.append(key)
        proof_key = "aws-east" if reuse_first_proof else key
        return {
            "version": 1,
            "binding_digest": digest(selected),
            "profile_digest": digest(profiles[proof_key]),
            "profile_id": proof_key,
            "operation_id": "original",
            "checked_at": datetime.now(UTC).isoformat(),
            "checks": {"network": True},
        }

    result = await module.probe_installed_adapter(
        "fixture",
        "org",
        "adp",
        binding,
        inspect,
        operation_id="original",
        required_checks=("network",),
    )
    assert sorted(calls) == sorted(profiles)
    assert result == {
        "available": True,
        "profiles": ["aws-east"] if reuse_first_proof else sorted(profiles),
        "missing": [],
    }
    calls.clear()
    result = await module.probe_installed_adapter(
        "fixture",
        "org",
        "adp",
        binding,
        inspect,
        operation_id="original",
        required_checks=("network",),
        profile_id="aws-east",
    )
    assert calls == ["aws-east"] and result["profiles"] == ["aws-east"]
