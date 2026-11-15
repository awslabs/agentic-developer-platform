"""UI, CLI and MCP share the strict public remediation workflow boundary."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator


CONTRACT = Path(__file__).resolve().parents[4] / "docs/l5-services/contracts/v1"


def test_rescan_receipt_proves_a_publication_and_never_exposes_internal_journal():
    schema = json.loads((CONTRACT / "schemas.json").read_text())
    validator = Draft202012Validator({**schema, "$ref": "#/$defs/ContinuumRemediationReceipt"})
    source = {"tenant_id":"example", "project_id":"project", "source_connection_id":"connection",
              "record_type":"repository_commit", "record_id":"repository", "record_revision":"b" * 40}
    publication = {"provider":"github", "url":"https://github.com/example/repository/pull/1", "number":1,
                   "branch":"adp-task-example", "head_revision":"b" * 40, "validation_status":"passed"}
    plan = {"schema_version":"1.0", "task_id":"task", "source_run_id":"original", "source_result_id":"result",
            "artifact_id":"patch", "source_ref":source, "binding_id":"binding", "original_configuration_revision":1,
            "idempotency_key":"original-key", "max_scans":1, "publication":publication}
    receipt = {"state":"rescan_pending", "task_request":{}, "idempotency_key":"prepared-key", "fixed":False,
               "auto_rescan":True, "publication":publication, "rescan_plan":plan,
               "candidate_run_id":"candidate", "candidate_run_state":"running"}
    validator.validate(receipt)
    preparing = {key:value for key,value in receipt.items() if key not in {'candidate_run_id','candidate_run_state'}}
    preparing.update(state='rescan_preparing', rescan_readiness={
        'operation_id':'check','binding_id':'binding','binding_generation':2,'state':'accepted'})
    validator.validate(preparing)
    assert not validator.is_valid({key:value for key,value in preparing.items() if key != 'rescan_readiness'})
    assert not validator.is_valid({**preparing, 'candidate_run_id':'invented-success'})
    assert not validator.is_valid({**receipt, "rescan_workflow":{"private_profile":"internal"}})
    assert not validator.is_valid({**receipt, "fixed":True})
    assert not validator.is_valid({**receipt, "publication":{**publication,"validation_status":"unverified"}})
    assert not validator.is_valid({**receipt, "rescan_plan":{**plan,"max_scans":2}})
    assert not validator.is_valid({**receipt, "publication":{**publication,"url":"https://example.org/forged"}})
    verified = {**receipt, "state":"verified_in_revision", "fixed":True, "task_id":"task", "task_observation":{},
                "candidate_result_id":"candidate-result", "verified_revision":"b" * 40, "rescan_native_ref":source,
                "deployment_verified":False, "merge_verified":False}
    validator.validate(verified)
    assert not validator.is_valid({**verified, "merge_verified":True})
    ready = {"state": "pr_ready_unverified", "task_request": {}, "idempotency_key": "key", "fixed": False,
             "task_id": "task", "task_observation": {}, "publication": publication, "auto_rescan": False}
    validator.validate(ready)
    for change in ({"fixed": True}, {"auto_rescan": True}, {"candidate_run_id": "unselected"}):
        assert not validator.is_valid({**ready, **change})
    assert not validator.is_valid({key: value for key, value in ready.items() if key != "publication"})


def test_product_rescan_choice_is_optional_and_strictly_boolean():
    schema = json.loads((CONTRACT / "schemas.json").read_text())
    validator = Draft202012Validator({**schema, "$ref": "#/$defs/ConfigurationInput"})
    source = {"tenant_id": "example", "project_id": "project", "source_connection_id": "connection",
              "record_type": "repository_commit", "record_id": "repository", "record_revision": "a" * 40}
    settings = {"profile_ref": {**source, "record_type": "product", "record_id": "product"},
                "source_refs": [source], "capabilities": ["code_review"], "enabled": False,
                "visibility": "only_me", "exclusions": [], "overrides": [], "triggers": []}
    validator.validate(settings)
    for value in (True, False):
        validator.validate({**settings, "continuum_auto_rescan": value})
    for value in ("true", 1, None):
        assert not validator.is_valid({**settings, "continuum_auto_rescan": value})
    native = Draft202012Validator({**schema, "$ref": "#/$defs/ContinuumSettings"})
    selection = {"source_bucket": "example-source", "integration_ref": {**source, "record_type": "continuum_integration"}}
    native.validate(selection)
    assert not native.is_valid({**selection, "continuum_auto_rescan": True})


def test_new_read_and_advance_operations_share_server_owned_rescan_idempotency():
    tools = {item["x-http-operation"]:item for item in json.loads((CONTRACT / "mcp-tools.json").read_text())}
    spec = json.loads((CONTRACT / "openapi.json").read_text())
    operations = {item["operationId"]:(method,item) for methods in spec["paths"].values() for method,item in methods.items()}
    for name in ("getContinuumRemediationContext", "getContinuumRemediationStatus"):
        assert operations[name][0] == "get"
        assert tools[name]["annotations"]["readOnlyHint"] is True
        assert "input" not in tools[name]["inputSchema"]["properties"]
    for name in ("prepareContinuumRemediationRescan", "startContinuumRemediationRescan", "mergeContinuumRemediation"):
        method, operation = operations[name]
        tool = tools[name]
        assert method == "post" and tool["annotations"]["readOnlyHint"] is False
        assert "idempotency_key" not in tool["inputSchema"]["properties"]
        assert not any(item["name"] == "Idempotency-Key" for item in operation["parameters"])
        validator = Draft202012Validator(tool["inputSchema"])
        arguments = {"product_id":"product", "project_id":"project", "service_id":"security",
                     "result_id":"result", "artifact_id":"patch", "input":{}}
        validator.validate(arguments)
        assert not validator.is_valid({**arguments,"input":{"commit":"c" * 40}})
        assert not validator.is_valid({**arguments,"idempotency_key":"another-key"})


def test_merge_contract_requires_confirmed_provider_receipt_without_inventing_security_verification():
    schema = json.loads((CONTRACT / 'schemas.json').read_text())
    validator = Draft202012Validator({**schema, '$ref':'#/$defs/ContinuumRemediationReceipt'})
    publication = {'provider':'github','url':'https://github.com/example/repository/pull/1','number':1,
                   'branch':'repair','head_revision':'b' * 40,'validation_status':'passed'}
    receipt = {'state':'pr_ready_unverified','task_request':{},'idempotency_key':'key','fixed':False,
               'task_id':'task','task_observation':{},'auto_rescan':False,'delivery_mode':'auto_merge','publication':publication,
               'merge_verified':True,'merge':{'state':'merged','head_revision':'b' * 40,'merge_commit':'c' * 40,
                 'observed_at':'2026-01-01T00:00:00Z','reason_codes':[]}}
    validator.validate(receipt)
    for change in ({'fixed':True}, {'delivery_mode':'pull_request'}, {'merge_verified':False}, {'merge_workflow':{}},
                   {'merge':{k:v for k,v in receipt['merge'].items() if k != 'merge_commit'}}):
        assert not validator.is_valid({**receipt, **change})


def test_linked_retry_contract_retains_explicit_selector_and_strict_original_input():
    schema = json.loads((CONTRACT / "schemas.json").read_text())
    original = Draft202012Validator({**schema, "$ref": "#/$defs/ContinuumRemediationInput"})
    prepare = Draft202012Validator({**schema, "$ref": "#/$defs/ContinuumRemediationPrepareInput"})
    for body in ({"artifact_ids": ["art_fresh"]}, {"board_artifact_id": "art_board"}):
        prepare.validate(body)
        assert not original.is_valid(body)
    assert not prepare.is_valid({})
    assert not prepare.is_valid({"artifact_ids": ["art_fresh"], "instructions": "Change the reviewed scope"})
    tools = {item["x-http-operation"]: item for item in json.loads((CONTRACT / "mcp-tools.json").read_text())}
    spec = json.loads((CONTRACT / "openapi.json").read_text())
    operations = {item["operationId"]: item for methods in spec["paths"].values() for item in methods.values()}
    for name in ("prepareContinuumRemediation", "getContinuumRemediationStatus", "prepareContinuumRemediationRescan",
                 "startContinuumRemediationRescan", "verifyContinuumRemediation", "mergeContinuumRemediation"):
        selector = next(item for item in operations[name]["parameters"] if item["name"] == "attempt_id")
        assert selector["in"] == "query" and selector["required"] is False
        assert "attempt_id" in tools[name]["inputSchema"]["properties"]
        assert "attempt_id" not in tools[name]["inputSchema"]["required"]
    assert tools["getContinuumRemediationAttempts"]["annotations"]["readOnlyHint"] is True
    retry = Draft202012Validator(tools["retryContinuumRemediation"]["inputSchema"])
    arguments = {"product_id": "product", "project_id": "project", "service_id": "security",
                 "result_id": "result", "artifact_id": "patch", "idempotency_key": "continuum-retry-key",
                 "input": {"expected_predecessor_task_id": "tsk_00000000-0000-4000-8000-000000000001", "reason": "Retry retained evidence"}}
    retry.validate(arguments)
    for key in ("short", "continuum retry key", "x" * 129):
        assert not retry.is_valid({**arguments, "idempotency_key": key})
    assert not retry.is_valid({**arguments, "attempt_id": "implicit-latest"})
    assert not retry.is_valid({**arguments, "input": {**arguments["input"], "auto_rescan": True}})


def test_replan_contract_requires_explicit_additions_without_replacing_original_intent():
    schema = json.loads((CONTRACT / "schemas.json").read_text())
    validator = Draft202012Validator({**schema, "$ref": "#/$defs/ContinuumRemediationReplanInput"})
    body = {"expected_predecessor_task_id": "tsk_00000000-0000-4000-8000-000000000000", "reason": "Expand repair scope",
            "repository_alias": "expanded", "supplemental_paths": ["src/sender.py"], "rescan_exclusions": ["docs"],
            "additional_acceptance_criteria": ["Sender replay check passes"], "additional_review_constraints": []}
    validator.validate(body)
    for extra in ({"acceptance_criteria": []}, {"review_constraints": []}, {"source_ref": {}},
                  {"supplemental_paths": ["../escape"]}, {"supplemental_paths": ["src/.GIT/config"]},
                  {"supplemental_paths": []}, {"rescan_exclusions": ["docs"] * 101}):
        assert not validator.is_valid({**body, **extra})
    tools = {item["x-http-operation"]: item for item in json.loads((CONTRACT / "mcp-tools.json").read_text())}
    tool = tools["replanContinuumRemediation"]
    assert tool["annotations"]["readOnlyHint"] is False
    arguments = {"product_id": "product", "project_id": "project", "service_id": "security",
                 "result_id": "result", "artifact_id": "patch", "input": body, "idempotency_key": "owner-replan-key-0001"}
    Draft202012Validator(tool["inputSchema"]).validate(arguments)
    assert "attempt_id" not in tool["inputSchema"]["properties"]


def test_prepared_intent_correction_is_strict_and_cannot_replace_source_or_scan_authority():
    schema = json.loads((CONTRACT / "schemas.json").read_text())
    validator = Draft202012Validator({**schema, "$ref": "#/$defs/ContinuumPreparedIntentInput"})
    body = {"expected_receipt_sha256": "a" * 64, "expected_task_request_sha256": "b" * 64,
            "reason": "Owner selected one repair Task and CI.", "auto_rescan": False,
            "delivery_mode": "auto_merge", "review_constraints": ["Preserve original protocol and check lineage."]}
    validator.validate(body)
    for change in ({"source_ref": {}}, {"acceptance_criteria": []}, {"patch_artifact_ids": []},
                   {"auto_rescan": "false"}, {"reason": " "}, {"expected_receipt_sha256": "stale"}):
        assert not validator.is_valid({**body, **change})
    tools = {item["x-http-operation"]: item for item in json.loads((CONTRACT / "mcp-tools.json").read_text())}
    assert tools["getPreparedContinuumIntent"]["annotations"]["readOnlyHint"] is True
    tool = tools["revisePreparedContinuumIntent"]
    assert tool["annotations"]["readOnlyHint"] is False
    arguments = {"product_id": "product", "project_id": "project", "service_id": "security", "result_id": "result",
                 "artifact_id": "patch", "input": body, "idempotency_key": "prepared-intent-key-01"}
    tool_validator = Draft202012Validator(tool["inputSchema"])
    tool_validator.validate(arguments)
    assert not tool_validator.is_valid({**arguments, "idempotency_key": "short"})
    assert not tool_validator.is_valid({**arguments, "attempt_id": "implicit-latest"})
