"""The clone must opt out explicitly without changing its ordinary source."""
import copy
import importlib.util
from pathlib import Path

import pytest
import render_fixture
from conftest import live_deployment


@pytest.mark.parametrize("inherited", [True, False])
def test_fixture_disables_inherited_or_default_injection_only_on_clone(inherited):
    live = live_deployment()
    live["spec"]["template"]["spec"]["securityContext"] = {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    live["spec"]["template"]["spec"]["containers"][0]["securityContext"] = {
        "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
    keys = {prefix + language: "false"
            for prefix in ("cloudwatch.aws.amazon.com/auto-annotate-", "instrumentation.opentelemetry.io/inject-")
            for language in ("java", "nodejs", "python", "dotnet")}
    annotations = {"kept.example/annotation": "same"}
    if inherited:
        annotations.update({k: "true" for k in keys})
    live["spec"]["template"]["metadata"]["annotations"] = annotations
    original = copy.deepcopy(live)
    fixture, _, report = render_fixture.render_gateway(
        live, run_id="fixture-run", nonce="abc123", name="fixture", namespace="adp-gateway",
        image="gateway@sha256:" + "a" * 64, queue_url="https://sqs.us-east-1.amazonaws.com/123456789012/fixture.fifo")
    assert live == original
    for metadata in (fixture["metadata"], fixture["spec"]["template"]["metadata"]):
        assert all(metadata["annotations"][k] == v for k, v in keys.items())
    assert fixture["spec"]["template"]["metadata"]["annotations"]["kept.example/annotation"] == "same"
    source = original["spec"]["template"]["spec"]["containers"][0]
    rendered = fixture["spec"]["template"]["spec"]["containers"][0]
    source_refs = {e["name"]: e["valueFrom"] for e in source["env"] if "valueFrom" in e}
    assert {e["name"]: e["valueFrom"] for e in rendered["env"] if "valueFrom" in e} == source_refs
    assert fixture["spec"]["template"]["spec"]["securityContext"] == original["spec"]["template"]["spec"]["securityContext"]
    for key in ("envFrom", "readinessProbe", "livenessProbe", "resources", "securityContext"):
        assert rendered[key] == source[key]
    helper = Path(__file__).resolve().parents[5] / "modules/gateway/infra/fixture-edge/scripts/fixture_rollout.py"
    spec = importlib.util.spec_from_file_location("fixture_rollout_contract", helper)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.INSTRUMENTATION_OPT_OUT == keys
    assert report["instrumentation_opt_out"] == keys
