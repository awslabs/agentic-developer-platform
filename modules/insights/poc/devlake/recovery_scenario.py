"""Evaluate the independently observed fixture recovery as an offline scenario."""

import hashlib
import json
import re

import native_recovery


SCENARIO_ID = "SCN-02"
PIN_FIELDS = ("campaign_run_id", "campaign_run_attempt", "source_revision", "definition_revision")
WITNESS_FIELDS = ("gateway_sha256", "flow_id_sha256", "invocation_sha256",
                  "worker_report_sha256", "worker_exit_sha256", "rotation_sha256",
                  "failed_workflow_run_sha256", "successor_node_sha256")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def receipt(observation):
    if (not isinstance(observation, dict) or
            observation.get("scope") != "independent-native-fixture-repair-observation" or
            any(not isinstance(observation.get(field), str) or not DIGEST.fullmatch(observation[field])
                for field in WITNESS_FIELDS) or
            not isinstance(observation.get("credential_epoch"), int) or
            observation["credential_epoch"] < 2 or
            not isinstance(observation.get("merge_sha"), str) or
            not re.fullmatch(r"[0-9a-f]{40}", observation["merge_sha"]) or
            any(not isinstance(observation.get(field), str) or not observation[field] for field in PIN_FIELDS)):
        raise ValueError("recovery scenario has no complete independent witness")
    return {"scenario_id": SCENARIO_ID, "scope": "offline-recovery-contract-evaluation",
            "outcome": "pass", **{field: observation[field] for field in PIN_FIELDS},
            "successor_node_sha256": observation["successor_node_sha256"],
            "observation_sha256": hashlib.sha256(json.dumps(observation, sort_keys=True).encode()).hexdigest()}


def evaluate(config, observe=native_recovery.observe):
    observation = observe(config)
    if (not isinstance(config, dict) or not isinstance(observation, dict) or
            any(observation.get(field) != config.get(field) for field in PIN_FIELDS) or
            observation.get("merge_sha") != config.get("merge_sha") or
            observation.get("successor_node_sha256") != hashlib.sha256(
                str(config.get("successor_node_id", "")).encode()).hexdigest() or
            observation.get("successor_node_sha256") == hashlib.sha256(
                str(config.get("pilot_node_id", "")).encode()).hexdigest()):
        raise ValueError("recovery scenario differs from fixture and pilot pins")
    return observation, receipt(observation)
