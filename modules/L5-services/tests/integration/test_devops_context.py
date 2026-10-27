"""Offline fixtures for selected, scoped DevOps Context evidence."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from l5_services.devops.context import translate_result


SOURCE = {"tenant_id": "tenant-one", "project_id": "project-one",
          "source_connection_id": "connection-one", "record_type": "runbook",
          "record_id": "source-one", "record_revision": "4"}
NATIVE_JOB = {"record_type": "investigation", "record_id": "native-one", "record_revision": "2"}
OBSERVED_AT = "2026-10-26T09:00:00Z"


@pytest.fixture
def result_fixture():
    scope = {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one",
             "visibility": "product_team", "owner_id": "member-one", "relationship_revision": "3"}
    result = SimpleNamespace(tenant_id="tenant-one", result_id="result-one", payload={
        "result_id": "result-one", "run_id": "run-one", "revision": 2, "scope": scope,
        "native_job_ref": NATIVE_JOB, "observed_at": OBSERVED_AT, "service_id": "devops"})
    finding = SimpleNamespace(tenant_id="tenant-one", result_id="result-one",
                              finding_id="finding-one", native_id="provider-finding-one",
                              kind="static_finding", payload={
                                  "native_id": "provider-finding-one", "native_job_ref": NATIVE_JOB,
                                  "claim": "release latency increased", "validation": "supported",
                                  "confidence": 0.8, "source_refs": [SOURCE],
                                  "evidence": [{"artifact_id": "report-one", "version": "2"}]})
    return result, finding


def test_translation_selected_provenance_and_exports(result_fixture):
    result, finding = result_fixture
    native_skill = {"kind": "skill", "asset_id": "skill-one", "version": 5,
                    "source_ref": SOURCE, "visibility": "product_team", "export_status": "verified",
                    "content_ref": {"artifact_id": "skill-export", "version": "5"},
                    "confidence": 0.7}
    topology = {"version": 3, "source_ref": SOURCE, "export_status": "verified",
                "content_ref": {"artifact_id": "topology-export", "version": "3"}}
    original = deepcopy((result.payload, finding.payload, native_skill, topology))
    contribution = translate_result(result, [finding], selected_finding_ids={"finding-one"},
                                    native_assets=[native_skill], topology=topology)

    assert (contribution["scope"]["product_id"], contribution["scope"]["project_id"]) == (
        "product-one", "project-one")
    assert contribution["authority"] == "provider_observation"
    assert (contribution["result_id"], contribution["result_version"], contribution["run_id"]) == (
        "result-one", 2, "run-one")
    assert contribution["native_job_ref"] == NATIVE_JOB
    assert contribution["observed_at"] == OBSERVED_AT
    assert contribution["findings"] == [{"finding_id": "finding-one", "native_id": "provider-finding-one",
                                         "kind": "static_finding", "claim": "release latency increased",
                                         "validation": "supported", "confidence": 0.8,
                                         "source_refs": [SOURCE],
                                         "evidence": [{"artifact_id": "report-one", "version": "2"}]}]
    assert contribution["native_assets"][0]["content_ref"] == native_skill["content_ref"]
    assert contribution["native_assets"][0]["version"] == 5
    assert contribution["topology"] == {"status": "available", "version": 3,
                                        "source_ref": SOURCE, "content_ref": topology["content_ref"]}
    assert (result.payload, finding.payload, native_skill, topology) == original


def test_unqualified_exports_and_profile_remain_unchanged(result_fixture):
    result, finding = result_fixture
    profile = {"facts": [{"id": "fact-one", "value": "approved configuration"}]}
    profile_before = deepcopy(profile)
    asset = {"kind": "memory", "asset_id": "memory-one", "version": 1,
             "source_ref": SOURCE, "visibility": "product_team"}
    contribution = translate_result(result, [finding], selected_finding_ids={"finding-one"},
                                    native_assets=[asset])
    assert contribution["topology"] == {"status": "unavailable",
                                        "reason": "native_export_unqualified"}
    assert contribution["native_assets"] == [{"kind": "memory", "asset_id": "memory-one",
                                              "version": 1, "status": "unavailable",
                                              "reason": "native_export_unqualified"}]
    assert "facts" not in contribution
    assert profile == profile_before
    with pytest.raises(ValueError, match="selected finding not found"):
        translate_result(result, [finding], selected_finding_ids={"missing"})
    foreign = deepcopy(finding)
    foreign.payload["source_refs"] = [{**SOURCE, "project_id": "sibling-project"}]
    with pytest.raises(ValueError, match="scoped provenance"):
        translate_result(result, [foreign], selected_finding_ids={"finding-one"})
    with pytest.raises(ValueError, match="scoped provenance"):
        translate_result(result, [finding], selected_finding_ids={"finding-one"},
                         native_assets=[{**asset, "source_ref": {**SOURCE, "project_id": "sibling-project"}}])
