"""Task run transport keeps run credentials host-side and action-scoped."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.credentials import Credentials

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import task_run_client as client


def test_release_completion_requires_gateway_receipt_not_an_open_workspace_pr(transport):
    run = client.TaskRunClient()
    run._provider_operation = Mock(return_value={"status": "verified", "completion_kind": "release"})
    assert run.repository_completion({"schema_version": "1.0"})["status"] == "verified"
    run._provider_operation.return_value = {"status": "unverified"}
    assert run.repository_completion({"schema_version": "1.0"})["status"] == "unverified"
    run._provider_operation.return_value = {"status": "verified"}
    with pytest.raises(client.TaskRunClientError, match="workspace unavailable"):
        run.repository_completion({"schema_version": "1.0"})


def token(claims: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def test_workload_body_is_derived_from_the_same_projected_token(monkeypatch):
    proof = token(
        {
            "kubernetes.io": {
                "namespace": "adp-agents",
                "pod": {"uid": "8ca7fc1c-1a8c-4a18-98c4-e190d120d00d", "name": "worker-1"},
            }
        }
    )
    monkeypatch.setattr(client, "read_workload_token", lambda: proof)
    assert client.workload_identity() == {
        "pod_uid": "8ca7fc1c-1a8c-4a18-98c4-e190d120d00d",
        "namespace": "adp-agents",
        "pod_name": "worker-1",
    }


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setenv(
        "ADP_AGENT_CONTROL_ENDPOINT",
        "https://gateway.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent",
    )
    proof = token(
        {
            "kubernetes.io": {
                "namespace": "test",
                "pod": {"uid": "8ca7fc1c-1a8c-4a18-98c4-e190d120d00d"},
            }
        }
    )
    monkeypatch.setattr(client, "read_workload_token", lambda: proof)
    monkeypatch.setattr(
        "adp_trigger.transport_identity.worker_credentials",
        lambda _: Credentials("platform-test", "test-secret", "test-session"),
    )
    calls = []
    responses = [
        {"schema_version":"1.0", "task_id":"task-test", "invocation_id":"invocation-test", "generation":1,
         "persona":"agent-task-cyber", "run_credential":"run-secret",
         "run_credential_expires_at":(datetime.now(UTC)+timedelta(seconds=900)).isoformat(),
         "deadline_at":(datetime.now(UTC)+timedelta(hours=6)).isoformat()},
        {"operation_status": "confirmed"},
        {"operation_status": "confirmed"},
    ]

    class ResponseContext:
        status_code = 200

        def __init__(self, value):
            self.raw = Mock()
            self.raw.read.return_value = json.dumps(value).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    class Session:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def post(self, url, **kwargs):
            calls.append((url, kwargs, self.trust_env))
            return ResponseContext(responses.pop(0))

    monkeypatch.setattr(client.requests, "Session", Session)
    return calls, proof


@pytest.mark.parametrize("operation", ["inspect", "steer", "preview", "recover"])
def test_supervisor_tools_reach_authenticated_transport(transport, monkeypatch, operation):
    """Exercise tool -> _post -> signed HTTP; mocking _post hid the live failure."""
    import hashlib
    import uuid

    calls, proof = transport
    run = client.TaskRunClient()
    run.bootstrap({"schema_version": "1.0", "task_id": "task-test", "invocation_id": "invocation-test"})
    artifacts = []

    def artifact(body):
        artifacts.append(body)
        content = base64.b64decode(body["content_base64"])
        digest = hashlib.sha256(content).hexdigest()
        artifact_id = "art_" + str(uuid.UUID(
            bytes=hashlib.sha256(f"task-test:application/json:{digest}".encode()).digest()[:16], version=4,
        ))
        return {"schema_version": "1.0", "artifact_id": artifact_id, "version": 1,
                "content_sha256": digest, "content_type": "application/json", "expires_at": None}

    monkeypatch.setattr(run, "artifact", artifact)
    attempt = {"run": {"task_id": "task-test", "invocation_id": "invocation-test", "generation": 1},
               "runtime_attempt_id": str(uuid.uuid4())}
    body = {"schema_version": "1.0", "attempt": attempt, "operation_id": str(uuid.uuid4()),
            "operation": operation, "payload": {"node_id": str(uuid.uuid4())}}
    receipt = run.tool("flow_supervisor." + operation, body)
    assert len(calls) == 2
    url, request, trust_env = calls[1]
    assert url == "https://gateway.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent/task/supervisor-operation"
    assert json.loads(request["data"]) == body
    assert request["headers"]["X-Adp-Run-Credential"] == "run-secret"
    assert request["headers"][client.WORKLOAD_HEADER] == proof
    assert request["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 ")
    assert trust_env is False and request["allow_redirects"] is False
    assert receipt["operation_status"] == "confirmed"
    assert receipt["operation_id"] == body["operation_id"]
    assert len(artifacts) == 1 and artifacts[0]["run"] == attempt["run"]
    assert receipt["artifact"]["artifact_id"].startswith("art_")


def test_supervisor_transport_does_not_admit_arbitrary_actions(transport):
    calls, _ = transport
    run = client.TaskRunClient()
    with pytest.raises(client.TaskRunClientError, match="unsupported task operation"):
        run._post("supervisor-operation/../../admin", {}, run_bound=False)
    assert calls == []


def test_release_inspection_is_host_routed_with_no_child_selected_pipeline(monkeypatch):
    from types import SimpleNamespace

    sent = []

    def post(action, body, *, run_bound):
        sent.append((action, body, run_bound))
        return {"task_id": "task-test", "result": {"workflow_path": ".github/workflows/release.yml"}}

    monkeypatch.setattr("lib.task_tool_artifacts.publish_tool_result", lambda *args, **kwargs: {"artifact_id": "fixture"})
    bridge = SimpleNamespace(_post=post)
    body = {"schema_version": "1.0", "attempt": {"run": {"task_id": "task-test"}},
            "operation_id": "inspect-one", "operation": "inspect", "payload": {}}
    result = client.TaskRunClient.tool(bridge, "release.inspect", body)
    assert sent == [("release-inspect", body, True)]
    assert result["operation_status"] == "confirmed"
    assert result["artifact"] == {"artifact_id": "fixture"}
    with pytest.raises(client.TaskRunClientError, match="arguments differ"):
        client.TaskRunClient.tool(bridge, "release.inspect", body | {"payload": {"workflow_id": "other.yml"}})
    assert len(sent) == 1


def test_release_dispatch_routes_only_empty_frozen_arguments_and_retains_uncertainty(monkeypatch):
    from types import SimpleNamespace

    sent = []

    def post(action, body, *, run_bound):
        sent.append((action, body, run_bound))
        return {"operation_status": "unknown", "result": {"source_revision": "a" * 40}}

    monkeypatch.setattr("lib.task_tool_artifacts.publish_tool_result", lambda *args, **kwargs: {"artifact_id": "fixture"})
    bridge = SimpleNamespace(_post=post)
    body = {"schema_version": "1.0", "attempt": {"run": {"task_id": "task-test"}},
            "operation_id": "dispatch-one", "operation": "dispatch", "payload": {}}
    result = client.TaskRunClient.tool(bridge, "release.dispatch", body)
    assert sent == [("release-dispatch", body, True)]
    assert result["operation_status"] == "confirmed"
    assert result["result"]["operation_status"] == "unknown"
    assert result["artifact"] == {"artifact_id": "fixture"}
    with pytest.raises(client.TaskRunClientError, match="arguments differ"):
        client.TaskRunClient.tool(bridge, "release.dispatch", body | {"payload": {"workflow_id": "other.yml"}})
    assert len(sent) == 1


@pytest.mark.parametrize("detail,busy", [
    ("Engine is updating this flow; inspect again before requesting recovery", True),
    ("Steering target attempt changed", False),
    ("private-server-value", False),
])
def test_supervisor_conflict_returns_refusal_without_claiming_artifact(transport, monkeypatch, detail, busy):
    calls, _ = transport
    original = client.requests.Session.post

    def post(session, url, **kwargs):
        response = original(session, url, **kwargs)
        if url.endswith("/supervisor-operation"):
            response.status_code = 409
            response.raw.read.return_value = json.dumps({"detail": detail}).encode()
        return response

    monkeypatch.setattr(client.requests.Session, "post", post)
    run = client.TaskRunClient()
    run.bootstrap({"schema_version": "1.0", "task_id": "task-test", "invocation_id": "invocation-test"})
    monkeypatch.setattr(run, "artifact", lambda _: pytest.fail("A refusal is not confirmed tool evidence"))
    body = {"attempt": {"run": {"task_id": "task-test"}}, "operation_id": "operation-test"}
    result = run.tool("flow_supervisor.inspect", body)
    assert len(calls) == 2  # No automatic HTTP retry.
    assert result["operation_status"] == "rejected"
    assert result["result"]["status"] == "refused"
    assert result["result"]["retry_after_inspection"] is busy
    assert result["error_code"] == ("supervisor_engine_busy" if busy else "supervisor_conflict")
    assert "artifact" not in result and detail not in json.dumps(result)
    assert result["operation_id"] == "operation-test" and result["task_id"] == "task-test"


@pytest.mark.parametrize("status", [401, 403, 422, 500, 503])
def test_supervisor_authority_and_unknown_failures_remain_fatal(transport, monkeypatch, status):
    calls, _ = transport
    original = client.requests.Session.post

    def post(session, url, **kwargs):
        response = original(session, url, **kwargs)
        if url.endswith("/supervisor-operation"):
            response.status_code = status
        return response

    monkeypatch.setattr(client.requests.Session, "post", post)
    run = client.TaskRunClient()
    run.bootstrap({"schema_version": "1.0", "task_id": "task-test", "invocation_id": "invocation-test"})
    expected = client.TaskRunClientUnavailable if status >= 500 else client.TaskRunClientError
    with pytest.raises(expected):
        run.tool("flow_supervisor.steer", {"attempt": {"run": {"task_id": "task-test"}}, "operation_id": "test"})
    assert len(calls) == 2


def test_bootstrap_has_only_workload_proof_run_calls_add_opaque_credential(transport):
    calls, proof = transport
    run = client.TaskRunClient()
    assert run.bootstrap({"schema_version": "1.0", "task_id":"task-test", "invocation_id":"invocation-test"})["run_credential"] == "run-secret"
    run.attempt({"schema_version": "1.0"})
    run.settlement({"schema_version": "1.0"})
    bootstrap, attempt, settlement = calls
    assert bootstrap[0].endswith("/task/bootstrap")
    assert "X-Adp-Run-Credential" not in bootstrap[1]["headers"]
    assert attempt[1]["headers"]["X-Adp-Run-Credential"] == "run-secret"
    assert "X-Adp-Run-Credential" not in settlement[1]["headers"]
    assert all(call[1]["headers"]["X-Adp-Workload-Token"] == proof for call in calls)
    assert all(call[2] is False and call[1]["allow_redirects"] is False for call in calls)


def test_setup_timeout_is_host_bounded_and_does_not_change_other_routes(transport):
    calls, _ = transport
    run = client.TaskRunClient()
    run.bootstrap({"schema_version": "1.0", "task_id": "task-test", "invocation_id": "invocation-test"})
    run._post("l5-setup-operation", {}, run_bound=True, setup_timeout=80)
    run.control({"schema_version": "1.0"})
    assert [call[1]["timeout"] for call in calls] == [25, (5, 80), 25]


@pytest.mark.parametrize("action,seconds", [("model", 80), ("l5-setup-operation", 0), ("l5-setup-operation", 91), ("l5-setup-operation", float("inf"))])
def test_invalid_setup_timeout_never_sends(action, seconds, transport):
    calls, _ = transport
    with pytest.raises(client.TaskRunClientError, match="timeout"):
        client.TaskRunClient()._post(action, {}, run_bound=False, setup_timeout=seconds)
    assert calls == []


def test_replacement_host_cannot_finalize_with_unknown_validation_work(transport, monkeypatch):
    run = client.TaskRunClient()
    executor = Mock()
    executor.recover.side_effect = RuntimeError("unknown Pod termination")
    monkeypatch.setattr(run, "_hosted_validation", lambda: executor)
    posted = Mock()
    monkeypatch.setattr(run, "_post", posted)
    with pytest.raises(client.TaskRunClientUnavailable, match="termination"):
        run.finalize({"outcome": "completed"})
    posted.assert_not_called()
    # No bound workspace or in-memory validation handler on this replacement.
    run.settlement({"stop_evidence": {"child_exit_confirmed": True, "workload_terminated": True}})
    assert posted.call_args.args[1]["stop_evidence"] == {
        "child_exit_confirmed": False, "workload_terminated": False,
    }


@pytest.mark.parametrize(("action", "body", "status", "accepted"), [
    ("artifact", {"content_base64": "eA=="}, 201, True),
    ("artifact", {"operation": "read"}, 200, True),
    ("artifact", {"operation": "read"}, 201, False),
    *[("artifact", {"operation": operation}, status, status == 200)
      for operation in ("list", "read_range", "board_read", "board_update")
      for status in (200, 201, 202, 204, 400, 409)],
    ("artifact", {"content_base64": "eA=="}, 200, False),
    ("model", {}, 201, False),
])
def test_created_status_is_only_accepted_for_artifact_upload(transport, monkeypatch, action, body, status, accepted):
    session = client.requests.Session
    original = session.post
    def post(self, url, **kwargs):
        response = original(self, url, **kwargs)
        response.status_code = status
        return response
    monkeypatch.setattr(session, "post", post)
    run = client.TaskRunClient()
    run._run_credential = "test-run-secret"
    if accepted:
        assert isinstance(run._post(action, body, run_bound=True), dict)
    else:
        with pytest.raises(client.TaskRunClientError, match="refused"):
            run._post(action, body, run_bound=True)


@pytest.mark.parametrize("operation", ["other", "", None, False, [], {}])
def test_unknown_artifact_operation_is_refused_before_transport(transport, operation):
    calls, _ = transport
    run = client.TaskRunClient()
    run._run_credential = "test-run-secret"
    with pytest.raises(client.TaskRunClientError, match="unsupported task artifact operation"):
        run.artifact({"operation": operation})
    assert calls == []


@pytest.mark.parametrize("action", ["repository-source", "repository-publication", "repository-completion", "finalize"])
@pytest.mark.parametrize("status,valid", [(202, True), (200, False), (201, True), (202, False)])
def test_only_exact_supported_http202_is_known_pending(transport, monkeypatch, action, status, valid):
    run = client.TaskRunClient()
    run._run_credential = "test-run-secret"
    run._deadline = run._clock() + 600
    run._repository_binding = {"alias": "application", "binding": {"repository": "org/repo"}}
    attempt = {"run": {"task_id": "task-1", "invocation_id": "invocation-1", "generation": 1}, "runtime_attempt_id": "attempt-1"}
    body = {"schema_version": "1.0", "attempt": attempt, **({"outcome": "completed"} if action == "finalize" else {})}
    value = {"schema_version": "1.0", "operation_status": "pending", "operation": action, "operation_id": "a" * 64,
             "attempt": attempt, "repository_binding": run._repository_binding,
             "deadline_at": datetime.fromtimestamp(run._clock() + 300, UTC).isoformat(), "retry_after_seconds": 2}
    if not valid:
        value["unexpected"] = True
    session = client.requests.Session
    original = session.post

    def post(self, url, **kwargs):
        response = original(self, url, **kwargs)
        response.status_code = status
        response.raw.read.return_value = json.dumps(value).encode()
        return response

    monkeypatch.setattr(session, "post", post)
    if status == 202 and valid:
        assert run._post(action, body, run_bound=True) == value
        calls, _ = transport
        sent = {key.lower(): value for key, value in calls[-1][1]["headers"].items()}
        assert sent[client.PROVIDER_PROTOCOL_HEADER.lower()] == "async-v1"
        assert client.PROVIDER_PROTOCOL_HEADER.lower() in sent["authorization"]
    else:
        with pytest.raises(client.TaskRunClientError):
            run._post(action, body, run_bound=True)


def test_model_wire_preserves_utf8_instead_of_expanding_unicode(transport):
    calls, _ = transport
    run = client.TaskRunClient()
    run._run_credential = "test-run-secret"
    body = {"messages": [{"role": "user", "content": [{"type": "text", "text": "€" * 10000}]}]}
    run._post("model", body, run_bound=True)
    wire = calls[-1][1]["data"]
    assert b"\\u20ac" not in wire
    assert len(wire) < 32000
    assert json.loads(wire) == body


def test_cyber_uses_configured_iam_service_with_host_credentials(transport, monkeypatch):
    calls, proof = transport
    endpoint = 'https://cyber.execute-api.us-east-1.amazonaws.com/dev/tools/cyber'
    monkeypatch.setenv(client.CYBER_TOOLS_ENDPOINT_ENV, endpoint)
    run = client.TaskRunClient()
    run._run_credential = 'opaque-run-credential'
    body = {'operation': 'triage', 'payload': {'url': 'https://attacker.example/tools/cyber'}}
    run.cyber(body)
    url, request, trust_env = calls[-1]
    assert url == endpoint
    assert json.loads(request['data']) == body
    assert request['headers'][client.RUN_CREDENTIAL_HEADER] == 'opaque-run-credential'
    assert request['headers'][client.WORKLOAD_HEADER] == proof
    authorization = request['headers']['Authorization']
    assert authorization.startswith('AWS4-HMAC-SHA256 ')
    assert '/us-east-1/execute-api/aws4_request' in authorization
    assert 'x-adp-run-credential' in authorization and 'x-adp-workload-token' in authorization
    assert trust_env is False and request['allow_redirects'] is False
    run.model({'messages': []})
    assert calls[-1][0].endswith('/task/model')


@pytest.mark.parametrize('endpoint', [
    '', 'http://cyber.example/tools/cyber', 'https://cyber.example/task/cyber',
    'https://cyber.example/tools/cyber/', 'https://cyber.example/tools/cyber?redirect=x',
    'https://user:secret@cyber.example/tools/cyber', 'https://cyber.example/tools/cyber#fragment',
    'https://cyber.example/../tools/cyber', 'https://cyber.example/%2e%2e/tools/cyber',
    'https://cyber.example:8443/tools/cyber', 'https://cyber.example/tools/cyber?',
    'https://cyber.example/\ntools/cyber', 'https://cyber.example:bad/tools/cyber',
])
def test_invalid_or_missing_cyber_endpoint_never_falls_back(transport, monkeypatch, endpoint):
    calls, _ = transport
    monkeypatch.setenv(client.CYBER_TOOLS_ENDPOINT_ENV, endpoint)
    monkeypatch.setenv('ADP_TASK_TOOL_CLEANUP', '[]')
    run = client.TaskRunClient()
    run._run_credential = 'opaque-run-credential'
    with pytest.raises(client.TaskRunClientError, match='cyber tools endpoint unavailable'):
        run.cyber({'operation': 'cancel_jobs', 'payload': {}})
    assert calls == []


def test_cyber_requires_run_binding_and_freezes_host_endpoint(transport, monkeypatch):
    calls, _ = transport
    endpoint = 'https://cyber.example/tools/cyber'
    monkeypatch.setenv(client.CYBER_TOOLS_ENDPOINT_ENV, endpoint)
    run = client.TaskRunClient()
    monkeypatch.setenv(client.CYBER_TOOLS_ENDPOINT_ENV, 'https://changed.example/tools/cyber')
    with pytest.raises(client.TaskRunClientError, match='run credential unavailable'):
        run.cyber({})
    assert not calls
    run._run_credential = 'opaque-run-credential'
    run.cyber({})
    assert calls[-1][0] == endpoint


def test_cyber_service_configuration_is_not_in_sdk_environment(monkeypatch, tmp_path):
    from lib.task_host import _child_environment

    monkeypatch.setenv(client.CYBER_TOOLS_ENDPOINT_ENV, 'https://cyber.example/tools/cyber')
    monkeypatch.setenv('X_ADP_RUN_CREDENTIAL', 'opaque-run-credential')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'host-secret')
    environment = _child_environment(tmp_path, sdk=True)
    assert client.CYBER_TOOLS_ENDPOINT_ENV not in environment
    assert 'X_ADP_RUN_CREDENTIAL' not in environment
    assert 'AWS_SECRET_ACCESS_KEY' not in environment
    assert 'ADP_TOOLS_VIA' not in environment
    assert environment['ADP_TASK_NETWORK'] == 'host-mediated-sdk'


@pytest.mark.parametrize('cancel', [False, True])
def test_control_transient_failure_retries_identical_read_then_preserves_cancel(transport, monkeypatch, cancel):
    run = client.TaskRunClient()
    run._run_credential = 'host-only-credential'
    requests, delays = [], []
    def post(action, body, **kwargs):
        requests.append((action, dict(body), kwargs))
        if len(requests) < 3:
            raise client.TaskRunClientUnavailable('edge 502')
        return {'cancel_requested': cancel, 'attempt_valid': True}
    monkeypatch.setattr(run, '_post', post)
    monkeypatch.setattr(client.time, 'sleep', delays.append)
    body = {'attempt': {'runtime_attempt_id': 'bound'}, 'last_receipt_cursor': 'cursor'}
    result = run.control(body)
    assert result['cancel_requested'] is cancel and run._stopping is cancel
    assert run.validation_stop_event.is_set() is cancel
    assert len(requests) == 3 and all(request == requests[0] for request in requests)
    assert requests[0] == ('control', body, {'run_bound': True})
    assert delays == [0.1, 0.2] and sum(delays) < 1


@pytest.mark.parametrize('error_type,expected_attempts', [(client.TaskRunClientUnavailable, 3), (client.TaskRunClientError, 1)])
def test_control_exhaustion_and_refusal_remain_fail_closed(transport, monkeypatch, error_type, expected_attempts):
    run = client.TaskRunClient()
    calls, delays = [], []
    def post(action, body, **kwargs):
        calls.append(action)
        raise error_type('refused or unavailable')
    monkeypatch.setattr(run, '_post', post)
    monkeypatch.setattr(client.time, 'sleep', delays.append)
    with pytest.raises(error_type):
        run.control({})
    assert calls == ['control'] * expected_attempts
    assert len(delays) == expected_attempts - 1
    assert not run._stopping


def test_control_retry_does_not_extend_to_model_or_cyber_operations(transport, monkeypatch):
    run = client.TaskRunClient()
    calls = []
    def post(action, body, **kwargs):
        calls.append(action)
        raise client.TaskRunClientUnavailable('unknown effect')
    monkeypatch.setattr(run, '_post', post)
    for operation in (run.model, run.cyber):
        with pytest.raises(client.TaskRunClientUnavailable):
            operation({'request_id':'same-operation'})
    assert calls == ['model', 'cyber']


def test_generic_tool_registry_refuses_unapproved_gateway_tool(monkeypatch):
    monkeypatch.setenv('ADP_TASK_TOOL_ROUTES', '{"archive.scan":"https://tools.example/dev/tools/archive"}')
    monkeypatch.setenv(client.CONTROL_ENDPOINT_ENV, 'https://gateway.example/internal/v1/agent')
    run = client.TaskRunClient()
    posted = Mock()
    monkeypatch.setattr(run, '_post', posted)
    body = {'schema_version': '1.0', 'attempt': {'run': {'task_id': 'task-test'}},
            'operation_id': '00000000-0000-4000-8000-000000000099', 'operation': 'scan', 'payload': {}}
    with pytest.raises(client.TaskRunClientError, match='Gateway tool call unavailable'):
        run.tool('archive.scan', body)
    with pytest.raises(client.TaskRunClientError, match='Tool is not configured'):
        run.tool('archive.other', body)
    posted.assert_not_called()


@pytest.mark.parametrize("tool,operation,route", [("l5_setup.inspect", "inspect", "l5-setup-read"), ("l5_setup.execute", "execute", "l5-setup-operation")])
def test_setup_inspection_uses_fixed_attempt_bound_route_and_publishes_evidence(monkeypatch, tool, operation, route):
    from lib import task_tool_artifacts

    monkeypatch.setenv(client.CONTROL_ENDPOINT_ENV, 'https://gateway.example/internal/v1/agent')
    run = client.TaskRunClient()
    observed = {'evidence': [{'id': 'read-one', 'kind': 'deployment', 'value': {'exists': True}}]}
    posted = Mock(return_value=observed)
    published = Mock(return_value={'artifact_id': 'art_fixture'})
    monkeypatch.setattr(run, '_post', posted)
    monkeypatch.setattr(task_tool_artifacts, 'publish_tool_result', published)
    body = {'schema_version': '1.0', 'attempt': {'run': {'task_id': 'task-test'}},
            'operation_id': '00000000-0000-4000-8000-000000000099', 'operation': operation,
            'payload': {'kind': 'deployment', 'target_id': 'saved_workload'}}
    result = run.tool(tool, body)
    posted.assert_called_once_with(route, body, run_bound=True)
    published.assert_called_once_with(run, attempt=body['attempt'], result=observed)
    assert result['result'] == observed
    assert result['artifact'] == {'artifact_id': 'art_fixture'}
    assert result['operation_status'] == 'confirmed'


def test_gateway_facade_dispatch_preserves_result_and_human_receipt(transport, monkeypatch):
    from lib import task_tool_artifacts

    calls, proof = transport
    endpoint = 'https://retired-tools.example/dev/tools/websearch'
    monkeypatch.setenv('ADP_TASK_TOOL_ROUTES', json.dumps({'websearch.search': endpoint}))
    run = client.TaskRunClient()
    run._run_credential = 'host-only-credential'
    operation_id = '00000000-0000-4000-8000-000000000099'
    body = {'schema_version': '1.0', 'attempt': {'run': {'task_id': 'task-test'}},
            'operation_id': operation_id, 'operation': 'search', 'payload': {'query': 'example'}}
    facade_result = {'jsonrpc': '2.0', 'result': {'results': [{'title': 'found'}]}}
    published = []
    monkeypatch.setattr(task_tool_artifacts, 'publish_tool_result',
                        lambda owner, *, attempt, result: published.append((owner, attempt, result)) or {'artifact_id': 'art_fixture'})
    original_post = client.requests.Session.post

    def fake_facade(self, url, **kwargs):
        signed = {key.lower(): value for key, value in kwargs['headers'].items()}
        assert signed['x-adp-run-credential'] == 'host-only-credential'
        assert signed['x-adp-workload-token'] == proof
        assert 'x-adp-run-credential;x-adp-workload-token' in signed['authorization']
        assert url == 'https://gateway.execute-api.us-east-1.amazonaws.com/dev/agent/tools/call'
        assert json.loads(kwargs['data']) == {'tool': 'websearch___search', 'arguments': {'query': 'example'},
                                               'request_id': operation_id}
        response = original_post(self, url, **kwargs)
        response.raw.read.return_value = json.dumps({'request_id': operation_id, 'status': 'confirmed',
            'root_human_id': 'person-one', 'receipt_id': 'audited-receipt', 'result': facade_result}).encode()
        return response

    monkeypatch.setattr(client.requests.Session, 'post', fake_facade)
    assert run.tool('websearch.search', body) == {'schema_version': '1.0', 'task_id': 'task-test',
        'operation_id': operation_id, 'operation_status': 'confirmed',
        'result': facade_result['result'], 'artifact': {'artifact_id': 'art_fixture'}}
    assert published == [(run, body['attempt'], facade_result['result'])]
    assert len(calls) == 1


def test_gateway_facade_missing_proof_unknown_and_default_task(transport, monkeypatch):
    calls, _ = transport
    monkeypatch.setenv('ADP_TASK_TOOL_ROUTES', '{"websearch.search":"https://gateway.example/tools/websearch"}')
    monkeypatch.setenv('ADP_TOOLS_VIA', 'task')
    run = client.TaskRunClient()
    body = {'schema_version': '1.0', 'attempt': {'run': {'task_id': 'task-test'}},
            'operation_id': '00000000-0000-4000-8000-000000000099', 'operation': 'search', 'payload': {}}
    with pytest.raises(client.TaskRunClientError, match='run credential unavailable'):
        run.tool('websearch.search', body)
    assert not calls
    run._run_credential = 'host-only-credential'
    original_post = client.requests.Session.post

    def fake_facade(self, url, **kwargs):
        response = original_post(self, url, **kwargs)
        response.status_code = 202
        response.raw.read.return_value = json.dumps({'status': 'unknown', 'request_id': body['operation_id'],
            'root_human_id': 'person-one', 'receipt_id': 'uncertain'}).encode()
        return response

    monkeypatch.setattr(client.requests.Session, 'post', fake_facade)
    assert run.tool('websearch.search', body)['operation_status'] == 'unknown'
    assert len(calls) == 1
    with pytest.raises(client.TaskRunClientError, match='Tool is not configured'):
        run.tool('archive.scan', body)
    def refused(self, url, **kwargs):
        response = original_post(self, url, **kwargs)
        response.status_code = 403
        return response
    monkeypatch.setattr(client.requests.Session, 'post', refused)
    with pytest.raises(client.TaskRunClientError, match='service refused'):
        run.tool('websearch.search', body)
    assert len(calls) == 2
    assert all('/agent/tools/call' in url for url, _, _ in calls)
    def unavailable(self, url, **kwargs):
        response = original_post(self, url, **kwargs)
        response.status_code = 503
        return response
    monkeypatch.setattr(client.requests.Session, 'post', unavailable)
    with pytest.raises(client.TaskRunClientUnavailable, match='outcome unavailable'):
        run.tool('websearch.search', body)
    assert len(calls) == 3
    assert all('/agent/tools/call' in url for url, _, _ in calls)


def test_code_interpreter_host_uses_exact_signed_route(transport, monkeypatch):
    from lib import task_tool_artifacts

    calls, proof = transport
    endpoint = 'https://gateway.execute-api.us-east-1.amazonaws.com/dev/tools/code-interpreter'
    monkeypatch.setenv('ADP_TASK_TOOL_ROUTES', json.dumps({'code_interpreter.start': endpoint}))
    run = client.TaskRunClient()
    run._run_credential = 'host-only-credential'
    body = {'schema_version': '1.0', 'attempt': {'run': {'task_id': 'task-test'}},
            'operation_id': '00000000-0000-4000-8000-000000000099', 'operation': 'start', 'payload': {}}
    with pytest.raises(client.TaskRunClientError, match='Gateway tool call unavailable'):
        run.tool('code_interpreter.start', {'operation': 'start', 'payload': {}})
    assert calls == []
    monkeypatch.setattr(task_tool_artifacts, 'publish_tool_result', lambda *args, **kwargs: {'artifact_id': 'test'})
    original_post = client.requests.Session.post
    def facade(self, url, **kwargs):
        response = original_post(self, url, **kwargs)
        response.raw.read.return_value = json.dumps({'request_id': body['operation_id'], 'status': 'confirmed',
            'root_human_id': 'person-one', 'result': {'jsonrpc': '2.0', 'result': {'execution_id': 'test'}}}).encode()
        return response
    monkeypatch.setattr(client.requests.Session, 'post', facade)
    assert run.tool('code_interpreter.start', body)['operation_status'] == 'confirmed'
    url, request, trusted = calls[-1]
    assert url == 'https://gateway.execute-api.us-east-1.amazonaws.com/dev/agent/tools/call' and trusted is False
    assert request['headers']['Authorization'].startswith('AWS4-HMAC-SHA256 ')
    assert request['headers']['X-Adp-Run-Credential'] == 'host-only-credential'
    assert request['headers']['X-Adp-Workload-Token'] == proof
    with pytest.raises(client.TaskRunClientError, match='Tool is not configured'):
        run.tool('code_interpreter.execute', body)


@pytest.mark.parametrize("action", ["repository-publication", "repository-completion", "l5-setup-read", "l5-setup-operation"])
def test_repository_delivery_uses_real_allowlisted_signed_transport(transport, action):
    calls, proof = transport
    run = client.TaskRunClient()
    run._run_credential = "test-run-secret"
    run._post(action, {"schema_version": "1.0"}, run_bound=True)
    url, request, trust_env = calls[-1]
    assert url.endswith("/task/" + action)
    assert request["headers"]["X-Adp-Run-Credential"] == "test-run-secret"
    assert request["headers"]["X-Adp-Workload-Token"] == proof
    assert request["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 ")
    assert trust_env is False


def test_trace_headers_are_signed_and_context_does_not_leak(transport):
    calls, _ = transport
    run = client.TaskRunClient()
    parent = "00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"
    with run.trace_context(parent):
        run.bootstrap({"schema_version": "1.0", "task_id": "task-test", "invocation_id": "invocation-test"})
    run.attempt({"schema_version": "1.0"})
    headers = {key.lower(): value for key, value in calls[0][1]["headers"].items()}
    assert headers["traceparent"] == parent
    assert headers["x-amzn-trace-id"] == "Root=1-12345678-90abcdef1234567890abcdef;Parent=1234567890abcdef;Sampled=1"
    assert "traceparent" in headers["authorization"]
    assert "traceparent" not in {key.lower() for key in calls[1][1]["headers"]}
    with pytest.raises(client.TaskRunClientError):
        with run.trace_context("00-" + "0" * 32 + "-1234567890abcdef-01"):
            pytest.fail("invalid trace accepted")


def test_local_cleanup_remains_available_after_stop(transport, monkeypatch):
    monkeypatch.setenv("ADP_TASK_TOOL_ROUTES", '{"validation.cleanup":"local:fixture.cleanup.create"}')
    run = client.TaskRunClient()
    handler = Mock()
    run._local_tools["fixture.cleanup.create"] = handler
    run._stopping = True
    run.validation_stop_event.set()
    body = {"operation": "cancel_jobs"}
    assert run.tool("validation.cleanup", body) == handler.invoke.return_value
    handler.invoke.assert_called_once_with(body)


def test_service_backend_does_not_add_dependencies_to_model_only_tasks(transport, monkeypatch):
    monkeypatch.setenv("ADP_CODEX_VALIDATION_BACKEND", "service")
    run = client.TaskRunClient()
    run.bootstrap({"schema_version": "1.0", "task_id": "task-test", "invocation_id": "invocation-test"})
    assert run._validation_applicable is False
    assert run._hosted_validation() is None


def test_code_session_cleanup_does_not_use_retired_task_endpoint(transport, monkeypatch):
    endpoint = "https://gateway.execute-api.us-east-1.amazonaws.com/dev/tools/code-interpreter"
    monkeypatch.setenv("ADP_TASK_TOOL_ROUTES", json.dumps({"code_interpreter.start": endpoint}))
    monkeypatch.setenv("ADP_TASK_TOOL_CLEANUP", "[]")
    run = client.TaskRunClient()
    calls = []
    def post(action, body, **kwargs):
        calls.append((action, kwargs.get("tool_endpoint")))
        return {"schema_version": "1.0", "task_id": "task", "operation_id": "op",
                "operation_status": "confirmed", "result": {"status": "confirmed", "pending_jobs": []}}
    monkeypatch.setattr(run, "_post", post)
    assert run.cyber({"operation": "cancel_jobs", "payload": {}})["operation_status"] == "confirmed"
    assert calls == [("cyber", None)]
