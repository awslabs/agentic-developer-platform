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


def test_new_read_and_advance_operations_share_server_owned_rescan_idempotency():
    tools = {item["x-http-operation"]:item for item in json.loads((CONTRACT / "mcp-tools.json").read_text())}
    spec = json.loads((CONTRACT / "openapi.json").read_text())
    operations = {item["operationId"]:(method,item) for methods in spec["paths"].values() for method,item in methods.items()}
    for name in ("getContinuumRemediationContext", "getContinuumRemediationStatus"):
        assert operations[name][0] == "get"
        assert tools[name]["annotations"]["readOnlyHint"] is True
        assert "input" not in tools[name]["inputSchema"]["properties"]
    for name in ("prepareContinuumRemediationRescan", "startContinuumRemediationRescan"):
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
