"""Report source-to-consumer gaps in the pinned acceptance mapping."""

import argparse
import ast
import hashlib
import json
import re
import subprocess
from pathlib import Path

from criterion_execution import OFFLINE_STORIES, REPOSITORY
from criterion_producers import (
    MAPPING_PATH,
    SCENARIO_PATH,
    SCENARIO_SELECTOR,
    STORY_COUNTS,
    require_scenario_selector,
)

S09_BUILD_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-s09-build-source.yml",
    "source_producer": "modules/insights/poc/devlake/s09_build_source.py",
    "build_entrypoint": "modules/insights/poc/devlake/scripts/verify-poc.sh",
    "binary_oracle": "modules/insights/poc/devlake/scripts/verify_poc.py",
    "image_inspector": "modules/insights/poc/devlake/publish.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S09_RETRY_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-s09-build-source.yml",
    "source_producer": "modules/insights/poc/devlake/s09_build_source.py",
    "build_entrypoint": "modules/connectors/devlake/scripts/build.sh",
    "native_repair_observer": "modules/insights/poc/devlake/native_recovery.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S01_MEASUREMENT_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-measurement-plan-source.yml",
    "source_producer": "modules/insights/poc/devlake/measurement_plan_source.py",
    "definition_oracle": "modules/insights/poc/devlake/measurement_plan.py",
    "measurement_contract": "docs/engineering-insights/devlake-poc/measurement-plan.md",
    "pilot_bounds": "docs/engineering-insights/devlake-poc/pilot-contract.json",
    "native_binding": "modules/gateway/src/orchestration/proposal.py",
    "native_hash": "modules/gateway/src/orchestration/compile.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S01_EVALUATION_CONTRACT = {
    **S01_MEASUREMENT_CONTRACT,
    "source_workflow": ".github/workflows/devlake-poc-evaluation-contract-source.yml",
    "definition_oracle": "modules/insights/poc/devlake/evaluation_contract.py",
    "evaluation_contract": "docs/engineering-insights/devlake-poc/evaluation-contract.md",
    "architecture": "docs/engineering-insights/devlake-poc/architecture.md",
    "optional_deployment": "docs/engineering-insights/devlake-poc/optional-deployment.md",
    "readiness": "docs/engineering-insights/devlake-poc/readiness.md",
    "field_map": "docs/engineering-insights/devlake-poc/source-field-map.json",
}

S01_PARTIAL_PROVIDER_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml",
    "source_producer": "modules/insights/poc/devlake/provider_fixture_source.py",
    "native_reader": "modules/insights/poc/devlake/provider_profile_source.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "partial_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S10_EXECUTION_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml",
    "source_producer": "modules/insights/poc/devlake/provider_fixture_source.py",
    "native_reader": "modules/insights/poc/devlake/provider_profile_source.py",
    "image_inspector": "modules/insights/poc/devlake/publish.py",
    "go_connector": "modules/connectors/devlake/cmd/connector-api/main.go",
    "go_provider": "modules/connectors/devlake/providers/discovery.go",
    "gateway_execution": "modules/gateway/src/product_onboarding/discovery_evidence.py",
    "gateway_binding": "modules/gateway/src/internal/profile_discovery_authority.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S14_PROFILE_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml",
    "source_producer": "modules/insights/poc/devlake/provider_fixture_source.py",
    "native_reader": "modules/insights/poc/devlake/provider_profile_source.py",
    "profile_oracle": "modules/insights/poc/devlake/provider_evidence.py",
    "go_provider": "modules/connectors/devlake/providers/discovery.go",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S06_RESULT_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-native-source.yml",
    "source_producer": "modules/insights/poc/devlake/result_criterion_source.py",
    "publication_reader": "modules/insights/poc/devlake/infrastructure_source.py",
    "result_oracle": "modules/insights/poc/devlake/served_result_source.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S13_POLICY_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-native-source.yml",
    "source_producer": "modules/insights/poc/devlake/result_criterion_source.py",
    "policy_oracle": "modules/insights/poc/devlake/served_result_source.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

COLLECTION_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-collection-source.yml",
    "source_producer": "modules/insights/poc/devlake/collection_result_source.py",
    "worker_collector": "modules/insights/poc/devlake/cmd/collector-worker/internal/collection/incremental_checkpoint.go",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S09_PUBLICATION_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
    "source_producer": "modules/insights/poc/devlake/infrastructure_source.py",
    "image_inspector": "modules/insights/poc/devlake/s09_registry_image.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S07_OPERATING_CONTRACT = {
    "source_workflow": ".github/workflows/_devlake-poc-window.yml",
    "criterion_workflow": ".github/workflows/devlake-poc-operating-source.yml",
    "criterion_producer": "modules/insights/poc/devlake/operating_criterion_source.py",
    "source_producer": "modules/insights/poc/devlake/operating_batch_source.py",
    "resource_reader": "modules/insights/poc/devlake/workload_source.py",
    "resource_history_reader": "modules/insights/poc/devlake/worker_resource_source.py",
    "cpu_capacity_reader": "modules/insights/poc/devlake/worker_cpu_source.py",
    "billing_reader": "modules/insights/poc/devlake/billing_source.py",
    "period_attribution_reader": "modules/insights/poc/devlake/attributed_billing_source.py",
    "estimate_reader": "modules/insights/poc/devlake/cost_estimate_source.py",
    "estimate_oracle": "modules/insights/poc/devlake/cost_calculation.py",
    "billing_workflow": ".github/workflows/devlake-poc-qualify.yml",
    "artifact_reader": "modules/insights/poc/devlake/checkpoint_store.py",
    "criterion_reader": "modules/insights/poc/devlake/source_reader.py",
    "bounds_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S07_RECOVERY_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-native-source.yml",
    "source_producer": "modules/insights/poc/devlake/native_source.py",
    "native_repair_observer": "modules/insights/poc/devlake/native_recovery.py",
    "checkpoint_oracle": "modules/insights/poc/devlake/resume_campaign.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S12_POLICY_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-policy-realm-source.yml",
    "source_producer": "modules/insights/poc/devlake/policy_realm_source.py",
    "route_producer": "tests/e2e/product_onboarding/test_connector_scope.py",
    "policy_oracle": "modules/insights/poc/devlake/policy_realm_oracle.py",
    "consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
}

S08_RECOMMENDATION_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-native-source.yml",
    "source_producer": "modules/insights/poc/devlake/native_source.py",
    "review_oracle": "modules/insights/poc/devlake/recommendation_source.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S14_CLEANUP_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
    "source_producer": "modules/insights/poc/devlake/infrastructure_source.py",
    "tool_observer": "modules/insights/poc/devlake/tool_sources.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}

S08_CLEANUP_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
    "artifact_observer": "modules/insights/poc/devlake/infrastructure_source.py",
    "artifact_finalizer": "modules/insights/poc/devlake/finalize_artifacts.py",
    "finalizer_execution_observer": "modules/insights/poc/devlake/finalizer_execution.py",
    "protected_ledger": "modules/insights/poc/devlake/finalize.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "resource_cleanup": "modules/insights/poc/devlake/optional_resource_cleanup.py",
    "retention_observer": "modules/insights/poc/devlake/optional_retention.py",
    "retention_acceptance": "modules/insights/poc/devlake/measurement_plan_source.py",
    "retention_definition": "modules/insights/poc/devlake/evaluation_contract.py",
    "shared_data_observer": "modules/insights/poc/devlake/shared_state_source.py",
    "registry_preservation_observer": "modules/insights/poc/devlake/registry_preservation_source.py",
    "owned_untagged_digest_observer": "modules/insights/poc/devlake/registry_preservation_source.py",
    "retained_read_observer": "modules/insights/poc/devlake/retained_read_source.py",
    "disabled_mode_observer": "modules/insights/poc/devlake/disabled_mode_source.py",
}

S02_CELL_CONTRACT = {
    "source_workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
    "credential_adapter": "modules/insights/poc/devlake/source_credentials.py",
    "source_producer": "modules/insights/poc/devlake/infrastructure_source.py",
    "artifact_reader": "modules/insights/poc/devlake/source_reader.py",
    "pilot_consumer": "modules/insights/poc/devlake/verify_campaign.py",
    "closure_consumer": "modules/insights/poc/devlake/verify_campaign.py",
}


def inventory(mapping, revision, digest):
    rows = mapping.get("criteria") if isinstance(mapping, dict) else None
    expected = {
        f"{story}-AC-{number:02}"
        for story, count in STORY_COUNTS.items()
        for number in range(1, count + 1)
    }
    if (
        not isinstance(rows, list)
        or len(rows) != len(expected)
        or {row.get("criterion_id") for row in rows if isinstance(row, dict)}
        != expected
        or any(
            not isinstance(row, dict)
            or row.get("criterion_id")
            != f"{row.get('story')}-{row.get('acceptance_id')}"
            or row.get("scenario_id") != f"SCN-{row['criterion_id'][-2:]}"
            or not isinstance(row.get("scenario_reference"), str)
            or not row["scenario_reference"]
            for row in rows
        )
    ):
        raise ValueError("original acceptance inventory is missing or changed")
    entries = []
    for row in rows:
        story = row["story"]
        reference = row["scenario_reference"]
        if row["criterion_id"] == "S09-AC-01" and (
            row.get("scenario_kind") != "automatic-integration"
            or reference
            != "modules/insights/tests/devlake_poc/test_s09.py::test_source_build"
        ):
            raise ValueError("controlled build source differs from frozen criterion")
        protected_operating = row["criterion_id"] == "S07-AC-01"
        recovery_reference = {"S07-AC-02": "test_integrated_recovery",
                              "S07-AC-03": "test_compatibility_recovery",
                              "S07-AC-04": "test_end_to_end_isolation"}.get(row["criterion_id"])
        protected_recovery = recovery_reference is not None
        if protected_recovery and (row.get("scenario_kind") != "automatic-e2e" or reference !=
                                   "modules/insights/tests/devlake_poc/test_s07.py::" + recovery_reference):
            raise ValueError("native recovery differs from frozen criterion")
        protected_retry = row["criterion_id"] == "S09-AC-03"
        if protected_retry and (row.get("scenario_kind") != "automatic-integration" or reference !=
                                "modules/insights/tests/devlake_poc/test_s09.py::test_failed_build_retry"):
            raise ValueError("failed-build retry differs from frozen criterion")
        if protected_operating and (
            row.get("scenario_kind") != "automatic-e2e"
            or reference != "modules/insights/tests/devlake_poc/test_s07.py::test_freshness_and_bounds"
        ):
            raise ValueError("controlled operating source differs from frozen criterion")
        protected_build = row["criterion_id"] == "S09-AC-01"
        protected_result = story == "S06"
        protected_current_policy = story == "S13"
        two_provider_execution = row["criterion_id"] == "S10-AC-01"
        protected_profile = row["criterion_id"] in ("S14-AC-01", "S14-AC-05")
        protected_recommendation = row["criterion_id"] in ("S08-AC-01", "S08-AC-02")
        protected_cleanup = row["criterion_id"] == "S08-AC-03"
        protected_tool_cleanup = row["criterion_id"] == "S14-AC-04"
        protected_cell = story == "S02"
        if protected_cell and (row.get("scenario_kind") != "automatic-e2e" or
                               row.get("issue") != 8889 or reference !=
                               "modules/insights/tests/devlake_poc/test_s02.py::" + {
                                   "SCN-01": "test_install", "SCN-02": "test_isolation",
                                   "SCN-03": "test_restart", "SCN-04": "test_iam_renewal",
                                   "SCN-05": "test_optional_deployment_modes",
                               }[row["scenario_id"]]):
            raise ValueError("S02 source differs from frozen criterion")
        protected_definition = row["criterion_id"] in ("S01-AC-01", "S01-AC-03")
        definition_contract = S01_EVALUATION_CONTRACT if row["criterion_id"] == "S01-AC-01" else S01_MEASUREMENT_CONTRACT
        if protected_definition and (row.get("scenario_kind") != "manual" or row.get("issue") != 8888):
            raise ValueError("measurement definition differs from frozen criterion")
        protected_publication = row["criterion_id"] == "S09-AC-02"
        original_collection = story in ("S03", "S04")
        normalized_provider = row["criterion_id"] == "S14-AC-03"
        if protected_publication and (
            row.get("scenario_kind") != "automatic-integration"
            or reference != "modules/insights/tests/devlake_poc/test_s09.py::test_publication"
        ):
            raise ValueError("controlled publication source differs from frozen criterion")
        policy_reference = {"S12-AC-01": "test_context_authority", "S12-AC-02": "test_policy_realms", "S12-AC-03": "test_revocation_replay"}.get(row["criterion_id"])
        protected_policy = policy_reference is not None
        if protected_policy and (row.get("scenario_kind") != "automatic-integration" or
                                 row.get("issue") != 8919 or reference !=
                                 "tests/e2e/product_onboarding/test_connector_scope.py::" + policy_reference):
            raise ValueError("controlled policy-realm source differs from frozen criterion")
        offline = (
            story in OFFLINE_STORIES
            and row.get("scenario_kind") in ("automatic-e2e", "automatic-integration")
            and re.fullmatch(
                rf"modules/insights/tests/devlake_poc/test_{story.lower()}\.py::test_[a-z0-9_]+",
                reference,
            )
        )
        entries.append(
            {
                "criterion_id": row["criterion_id"],
                "story": story,
                "scenario_id": row["scenario_id"],
                "scenario_reference": reference,
                "offline_producer": ".github/workflows/devlake-poc-scenario-source.yml"
                if offline
                else None,
                "offline_artifact": (
                    f"devlake-offline-{row['criterion_id']}-{{run_id}}-{{run_attempt}}"
                    if offline
                    else None
                ),
                "offline_oracle": reference if offline else None,
                "offline_consumer": "verify_campaign.pilot_document"
                if story != "S08"
                else "verify_campaign.closure_document",
                "pilot_consumer": (S14_CLEANUP_CONTRACT["pilot_consumer"] if protected_tool_cleanup else
                                   S02_CELL_CONTRACT["pilot_consumer"] if protected_cell else
                                   COLLECTION_CONTRACT["pilot_consumer"] if original_collection or normalized_provider else
                                   definition_contract["pilot_consumer"] if protected_definition else
                                   S06_RESULT_CONTRACT["pilot_consumer"] if protected_result else
                                   S13_POLICY_CONTRACT["pilot_consumer"] if protected_current_policy else
                                   S10_EXECUTION_CONTRACT["pilot_consumer"] if two_provider_execution else
                                   S14_PROFILE_CONTRACT["pilot_consumer"] if protected_profile else
                                   S07_OPERATING_CONTRACT["bounds_consumer"] if protected_operating else
                                   S07_RECOVERY_CONTRACT["pilot_consumer"] if protected_recovery else
                                   S09_BUILD_CONTRACT["pilot_consumer"] if protected_build else
                                   S09_RETRY_CONTRACT["pilot_consumer"] if protected_retry else
                                   S09_PUBLICATION_CONTRACT["pilot_consumer"] if protected_publication else
                                   S12_POLICY_CONTRACT["consumer"] if protected_policy else None),
                "live_producer": (S08_RECOMMENDATION_CONTRACT["source_workflow"] if protected_recommendation else
                                  S08_CLEANUP_CONTRACT["source_workflow"] if protected_cleanup else
                                  S14_CLEANUP_CONTRACT["source_workflow"] if protected_tool_cleanup else
                                  S02_CELL_CONTRACT["source_workflow"] if protected_cell else
                                  COLLECTION_CONTRACT["source_workflow"] if normalized_provider else
                                  definition_contract["source_workflow"] if protected_definition else
                                  S06_RESULT_CONTRACT["source_workflow"] if protected_result else
                                  S13_POLICY_CONTRACT["source_workflow"] if protected_current_policy else
                                  S10_EXECUTION_CONTRACT["source_workflow"] if two_provider_execution else
                                  S14_PROFILE_CONTRACT["source_workflow"] if protected_profile else
                                  S07_OPERATING_CONTRACT["criterion_workflow"] if protected_operating else
                                  S07_RECOVERY_CONTRACT["source_workflow"] if protected_recovery else
                                  S09_BUILD_CONTRACT["source_workflow"] if protected_build else
                                  S09_RETRY_CONTRACT["source_workflow"] if protected_retry else
                                  S09_PUBLICATION_CONTRACT["source_workflow"] if protected_publication else
                                  S12_POLICY_CONTRACT["source_workflow"] if protected_policy else None),
                # S02 readers supply partial observations; the complete original
                # criterion oracles are still missing and must block readiness.
                "independent_live_oracle": (S08_RECOMMENDATION_CONTRACT["review_oracle"] if protected_recommendation else
                                            S08_CLEANUP_CONTRACT["shared_data_observer"] if protected_cleanup else
                                            S14_CLEANUP_CONTRACT["source_producer"] if protected_tool_cleanup else
                                            None if protected_cell else
                                            COLLECTION_CONTRACT["source_producer"] if normalized_provider else
                                            definition_contract["definition_oracle"] if protected_definition else
                                            S06_RESULT_CONTRACT["result_oracle"] if protected_result else
                                            S13_POLICY_CONTRACT["policy_oracle"] if protected_current_policy else
                                            S14_PROFILE_CONTRACT["profile_oracle"] if protected_profile else
                                            S07_OPERATING_CONTRACT["bounds_consumer"] if protected_operating else
                                            S07_RECOVERY_CONTRACT["checkpoint_oracle"] if protected_recovery else
                                            S09_BUILD_CONTRACT["binary_oracle"] if protected_build else
                                            S09_RETRY_CONTRACT["build_entrypoint"] if protected_retry else
                                            S09_PUBLICATION_CONTRACT["image_inspector"] if protected_publication else
                                            S12_POLICY_CONTRACT["policy_oracle"] if protected_policy else None),
                "closure_consumer": (S08_RECOMMENDATION_CONTRACT["closure_consumer"] if protected_recommendation else
                                     S08_CLEANUP_CONTRACT["closure_consumer"] if protected_cleanup else
                                     S14_CLEANUP_CONTRACT["closure_consumer"] if protected_tool_cleanup else
                                     S02_CELL_CONTRACT["closure_consumer"] if protected_cell else
                                     COLLECTION_CONTRACT["closure_consumer"] if original_collection or normalized_provider else
                                     definition_contract["pilot_consumer"] if protected_definition else
                                     S06_RESULT_CONTRACT["closure_consumer"] if protected_result else
                                     S13_POLICY_CONTRACT["closure_consumer"] if protected_current_policy else
                                     S10_EXECUTION_CONTRACT["closure_consumer"] if two_provider_execution else
                                     S14_PROFILE_CONTRACT["closure_consumer"] if protected_profile else
                                     S07_OPERATING_CONTRACT["bounds_consumer"] if protected_operating else
                                     S07_RECOVERY_CONTRACT["pilot_consumer"] if protected_recovery else
                                     S09_BUILD_CONTRACT["pilot_consumer"] if protected_build else
                                     S09_RETRY_CONTRACT["pilot_consumer"] if protected_retry else
                                     S09_PUBLICATION_CONTRACT["pilot_consumer"] if protected_publication else
                                     S12_POLICY_CONTRACT["consumer"] if protected_policy else None),
                "partial_live_contract": (S02_CELL_CONTRACT if protected_cell else
                                          COLLECTION_CONTRACT if original_collection else
                                          S10_EXECUTION_CONTRACT if two_provider_execution else
                                          S01_PARTIAL_PROVIDER_CONTRACT if row["criterion_id"] == "S01-AC-02" else None),
                "controlled_source_contract": (
                    S02_CELL_CONTRACT if protected_cell else
                    COLLECTION_CONTRACT if original_collection or normalized_provider else
                    definition_contract if protected_definition else
                    S07_OPERATING_CONTRACT if protected_operating else
                    S07_RECOVERY_CONTRACT if protected_recovery else
                    S10_EXECUTION_CONTRACT if row["criterion_id"] == "S10-AC-01" else
                    S14_PROFILE_CONTRACT if protected_profile else
                    S06_RESULT_CONTRACT if protected_result else
                    S13_POLICY_CONTRACT if protected_current_policy else
                    S09_BUILD_CONTRACT if row["criterion_id"] == "S09-AC-01" else
                    S09_RETRY_CONTRACT if protected_retry else
                    S09_PUBLICATION_CONTRACT if protected_publication else
                    S12_POLICY_CONTRACT if protected_policy else
                    S08_RECOMMENDATION_CONTRACT if protected_recommendation else
                    S14_CLEANUP_CONTRACT if protected_tool_cleanup else
                    S08_CLEANUP_CONTRACT if protected_cleanup else None
                ),
            }
        )
    for entry in entries:
        entry["missing_pilot_links"] = (
            [field for field in ("live_producer", "independent_live_oracle", "pilot_consumer")
             if not entry[field]] if entry["story"] != "S08" else []
        )
        entry["missing_closure_links"] = [
            field for field in ("live_producer", "independent_live_oracle", "closure_consumer")
            if not entry[field]
        ]
    missing_pilot = [entry["criterion_id"] for entry in entries if entry["missing_pilot_links"]]
    missing_closure = [entry["criterion_id"] for entry in entries if entry["missing_closure_links"]]
    return {
        "scope": "source-to-consumer-gap-inventory",
        "status": "incomplete" if missing_pilot or missing_closure else "complete",
        "source_revision": revision,
        "mapping_sha256": digest,
        "original_pilot_criterion_count": 41,
        "original_closure_criterion_count": 44,
        "pilot_criterion_count": len(entries) - STORY_COUNTS["S08"],
        "closure_criterion_count": len(entries),
        "offline_selector_count": sum(
            entry["offline_producer"] is not None for entry in entries
        ),
        "missing_pilot": missing_pilot,
        "missing_closure": missing_closure,
        "criteria": entries,
    }


def readiness(report, revision):
    expected = {f"{story}-AC-{number:02}" for story, count in STORY_COUNTS.items()
                for number in range(1, count + 1)}
    rows = report.get("criteria") if isinstance(report, dict) else None
    if (not isinstance(report, dict) or report.get("scope") != "source-to-consumer-gap-inventory" or
            not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision) or
            report.get("source_revision") != revision or
            not isinstance(report.get("mapping_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", report["mapping_sha256"]) or
            type(report.get("pilot_criterion_count")) is not int or report["pilot_criterion_count"] != 46 or
            type(report.get("closure_criterion_count")) is not int or report["closure_criterion_count"] != 49 or
            report.get("original_pilot_criterion_count") != 41 or
            report.get("original_closure_criterion_count") != 44 or
            not isinstance(rows, list) or len(rows) != len(expected) or
            any(not isinstance(row, dict) or not isinstance(row.get("criterion_id"), str) for row in rows) or
            {row.get("criterion_id") for row in rows} != expected):
        raise ValueError("qualification source inventory differs from the pinned original criteria")
    missing = {"pilot": [], "closure": []}
    for row in rows:
        criterion = row["criterion_id"]
        if row.get("story") != criterion[:3] or row.get("scenario_id") != "SCN-" + criterion[-2:]:
            raise ValueError("qualification source inventory changes criterion identity")
        for phase in missing:
            fields = ("live_producer", "independent_live_oracle", phase + "_consumer")
            links = [field for field in fields if not isinstance(row.get(field), str) or not row[field]]
            if phase == "pilot" and row["story"] == "S08":
                links = []
            if row.get("missing_" + phase + "_links") != links:
                raise ValueError("qualification source inventory conceals missing producer or oracle links")
            if links:
                missing[phase].append(criterion)
    for phase, criteria in missing.items():
        if report.get("missing_" + phase) != criteria:
            raise ValueError("qualification source inventory conceals missing criteria")
    status = "incomplete" if any(missing.values()) else "complete"
    if report.get("status") != status:
        raise ValueError("qualification source inventory status differs from its executable chains")
    return {"mapping_sha256": report["mapping_sha256"], "missing_pilot": sorted(missing["pilot"]),
            "missing_closure": sorted(missing["closure"])}


def pinned_inventory(repository=REPOSITORY, run=subprocess.run):
    repository = Path(repository).resolve()
    revision = run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if revision.returncode or not re.fullmatch(
        r"[0-9a-f]{40}", revision.stdout.decode().strip()
    ):
        raise ValueError("pinned inventory checkout is unavailable")
    content = (repository / MAPPING_PATH).read_bytes()
    pinned = run(
        ["git", "show", f"HEAD:{MAPPING_PATH}"],
        cwd=repository,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if (
        not content
        or len(content) > 1024 * 1024
        or pinned.returncode
        or pinned.stdout != content
    ):
        raise ValueError("acceptance mapping differs from pinned checkout")
    mapping = json.loads(content)
    report = inventory(mapping, revision.stdout.decode().strip(),
                       hashlib.sha256(content).hexdigest())
    for label, contract in (("controlled build", S09_BUILD_CONTRACT),
                            ("controlled failed-build retry", S09_RETRY_CONTRACT),
                            ("accepted measurement definition", S01_MEASUREMENT_CONTRACT),
                            ("accepted evaluation definition", S01_EVALUATION_CONTRACT),
                            ("partial provider fixtures", S01_PARTIAL_PROVIDER_CONTRACT),
                            ("controlled operating", S07_OPERATING_CONTRACT),
                            ("controlled native recovery", S07_RECOVERY_CONTRACT),
                            ("controlled cleanup", S08_CLEANUP_CONTRACT),
                            ("controlled policy realms", S12_POLICY_CONTRACT),
                            ("controlled publication", S09_PUBLICATION_CONTRACT),
                            ("controlled two-provider execution", S10_EXECUTION_CONTRACT),
                            ("controlled seven-provider Profile", S14_PROFILE_CONTRACT),
                            ("protected result projection", S06_RESULT_CONTRACT),
                            ("protected current source policy", S13_POLICY_CONTRACT),
                            ("controlled normalized collection", COLLECTION_CONTRACT),
                            ("controlled S02", S02_CELL_CONTRACT),
                            ("controlled recommendations", S08_RECOMMENDATION_CONTRACT),
                            ("controlled tool cleanup", S14_CLEANUP_CONTRACT)):
        for path in contract.values():
            try:
                local = (repository / path).read_bytes()
            except OSError as error:
                raise ValueError(f"{label} source is unavailable") from error
            committed = run(
                ["git", "show", f"HEAD:{path}"],
                cwd=repository,
                capture_output=True,
                timeout=15,
                check=False,
            )
            if (
                not local
                or len(local) > 1024 * 1024
                or committed.returncode
                or committed.stdout != local
            ):
                raise ValueError(f"{label} source differs from pinned checkout")
    sources = {}
    for row, entry in zip(mapping["criteria"], report["criteria"], strict=True):
        if row["scenario_kind"] == "manual":
            continue
        label = "offline selector" if entry["offline_producer"] else "automatic selector"
        reference = entry["scenario_reference"]
        supplement = row["story"] == "S14"
        if supplement:
            path = reference.split("::", 1)[0]
            if row["scenario_kind"] != "automatic-integration" or not SCENARIO_PATH.fullmatch(path):
                raise ValueError("supplement source has no pinned file")
        else:
            if (row["scenario_kind"] not in ("automatic-e2e", "automatic-integration") or
                    not isinstance(reference, str) or reference.count("::") != 1):
                raise ValueError("automatic selector has no pinned source")
            path, selector = reference.split("::")
            if not SCENARIO_PATH.fullmatch(path) or not SCENARIO_SELECTOR.fullmatch(selector):
                raise ValueError(f"{label} has no pinned source")
        if path not in sources:
            try:
                local = (repository / path).read_bytes()
            except OSError as error:
                raise ValueError(f"{label} source is unavailable") from error
            pinned = run(["git", "show", f"HEAD:{path}"], cwd=repository,
                         capture_output=True, timeout=15, check=False)
            if (not local or len(local) > 1024 * 1024 or pinned.returncode or
                    pinned.stdout != local):
                raise ValueError(f"{label} source differs from pinned checkout")
            try:
                sources[path] = {node.name: node for node in ast.parse(local).body
                                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            except SyntaxError as error:
                raise ValueError(f"{label} source is invalid") from error
        if not supplement:
            require_scenario_selector(sources[path], selector, label)
    return report


def main():
    parser = argparse.ArgumentParser(
        description="Inspect gaps in the pinned DevLake acceptance inventory"
    )
    parser.add_argument("--require-pilot-ready", action="store_true")
    arguments = parser.parse_args()
    report = pinned_inventory()
    if arguments.require_pilot_ready:
        missing = readiness(report, report["source_revision"])["missing_pilot"]
        if missing:
            raise ValueError("pilot launch requires live producers, independent oracles and consumers: " +
                             ", ".join(missing))
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
