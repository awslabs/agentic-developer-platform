"""Kubernetes startup observations never mask API errors or create native IDs."""

import json
from copy import deepcopy
from hashlib import sha256

import httpx
import pytest

from l5_services.adapters.transform.ndjson import TransformProtocolError
from l5_services.adapters.transform.provider_diagnostics import provider_stop
from l5_services.workers.execution import AuthorityRevoked
from test_isolated_executor import observation, prepared


def waiting(reason="ContainerCreating"):
    return {"phase": "Pending", "containerStatuses": [{"name": "provider", "restartCount": 0,
        "ready": False, "started": False, "lastState": {}, "state": {"waiting": {"reason": reason}}}]}


async def launched(monkeypatch, status=None):
    control, api, _, intent, manifest, authority, _ = prepared()
    request = api.request

    def create(method, path, **kwargs):
        result = request(method, path, **kwargs)
        if method == "POST" and path.endswith("/pods"):
            pod = api.objects[path + "/" + result["metadata"]["name"]]
            pod["status"] = deepcopy(status if status is not None else waiting())
            result = deepcopy(pod)
        return result

    monkeypatch.setattr(api, "request", create)
    initial = await control.launch_provider(intent=intent, manifest=manifest, authority=authority)
    path = f"/api/v1/namespaces/transform-provider/pods/{intent['executor_name']}"
    return control, api, intent, authority, path, initial


@pytest.mark.parametrize("reason", ["ContainerCreating", "PodInitializing"])
async def test_initial_never_started_container_does_not_request_logs_or_relaunch(monkeypatch, reason):
    control, api, intent, authority, path, initial = await launched(monkeypatch, waiting(reason))
    assert initial == {"executor_name": intent["executor_name"],
                       "executor_uid": api.objects[path]["metadata"]["uid"], "readback": None}
    assert await control.completed_observation(intent=intent, authority=authority) is None
    assert not any(call[1].endswith("/log") for call in api.calls)
    api.objects[path]["status"] = {"phase": "Running", "containerStatuses": [{"name": "provider",
        "restartCount": 0, "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}}}]}
    api.logs[path + "/log"] = observation(intent)
    assert (await control.read_provider(intent=intent, authority=authority))["readback"]["native_id"] == "native-a"
    assert len([call for call in api.calls if call[0] == "POST" and call[1].endswith("/pods")]) == 1


@pytest.mark.parametrize("change", ["missing_status", "missing_containers", "unknown_wait", "image_failure",
    "running", "terminated", "restart", "boolean_restart", "previous_state", "container_id", "started", "ready",
    "foreign_container", "extra_container"])
async def test_other_states_cannot_hide_log_api_failure(monkeypatch, change):
    control, api, intent, authority, path, _ = await launched(monkeypatch)
    status = api.objects[path]["status"]
    container = status["containerStatuses"][0]
    if change == "missing_status":
        api.objects[path].pop("status")
    elif change == "missing_containers":
        status.pop("containerStatuses")
    elif change in {"unknown_wait", "image_failure"}:
        container["state"]["waiting"]["reason"] = "Unexpected" if change == "unknown_wait" else "ErrImagePull"
    elif change == "running":
        status["phase"] = "Running"
    elif change == "terminated":
        container["state"] = {"terminated": {"exitCode": 1}}
    elif change in {"restart", "boolean_restart"}:
        container["restartCount"] = 1 if change == "restart" else False
    elif change == "previous_state":
        container["lastState"] = {"terminated": {"exitCode": 1}}
    elif change == "container_id":
        container["containerID"] = "containerd://original"
    elif change in {"started", "ready"}:
        container[change] = True
    elif change == "foreign_container":
        container["name"] = "foreign"
    else:
        status["containerStatuses"].append(deepcopy(container))
    request = api.request
    failure = httpx.HTTPStatusError("fixture log failure", request=httpx.Request("GET", "https://example.invalid/log"),
                                    response=httpx.Response(400))

    def fail_log(method, resource, **kwargs):
        if resource == path + "/log":
            raise failure
        return request(method, resource, **kwargs)

    monkeypatch.setattr(api, "request", fail_log)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await control.read_provider(intent=intent, authority=authority)
    assert raised.value is failure


@pytest.mark.parametrize("code", [400, 401, 403, 500])
async def test_running_container_preserves_all_api_errors(monkeypatch, code):
    control, api, intent, authority, path, _ = await launched(monkeypatch)
    api.objects[path]["status"]["phase"] = "Running"
    request = api.request

    def fail_log(method, resource, **kwargs):
        if resource == path + "/log":
            response = httpx.Response(code, request=httpx.Request("GET", "https://example.invalid/log"))
            response.raise_for_status()
        return request(method, resource, **kwargs)

    monkeypatch.setattr(api, "request", fail_log)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await control.read_provider(intent=intent, authority=authority)
    assert raised.value.response.status_code == code


async def test_starting_container_still_requires_current_isolation(monkeypatch):
    control, api, intent, authority, path, _ = await launched(monkeypatch)
    api.objects[path]["spec"]["containers"][0]["env"] = [{"name": "AWS_ROLE_ARN", "value": "foreign"}]
    with pytest.raises(AuthorityRevoked):
        await control.read_provider(intent=intent, authority=authority)
    assert not any(call[1].endswith("/log") for call in api.calls)


@pytest.mark.parametrize("mode", ["diagnostic", "old_receipt", "changed_uid", "false_session", "extra_output",
                                 "child_sigterm", "child_exit_zero", "invalid_child"])
async def test_pre_session_stop_stays_unknown_without_cleanup_or_relaunch(monkeypatch, mode):
    control, api, intent, authority, path, _ = await launched(monkeypatch)
    api.objects[path]["status"] = {"phase": "Succeeded"}
    raw_frame = b'{"type":"error","message":"start_session failed: Authentication failed: private-text"}'
    diagnostic = provider_stop(json.loads(raw_frame), raw_frame, session_observed=False)
    receipt = json.loads(observation(intent))
    receipt["readback"] = None
    if mode != "old_receipt":
        receipt["provider_stop"] = diagnostic
        receipt["capability_trace"] = {"schema": "transform-provider-trace/v1",
            "frames": [{"type": "provider_stop", **diagnostic}], "continuations": [], "agent_minutes_limit": 1}
    if mode == "false_session":
        diagnostic["session_observed"] = True
    if mode in {"child_sigterm", "child_exit_zero", "invalid_child"}:
        receipt["local_child_outcomes"] = {"schema": "transform-local-child-outcomes/v1", "children": [{
            "returncode_before_cleanup": None, "returncode_after_cleanup": 0 if mode == "child_exit_zero" else -15,
            "checkpoint_sigterm_sent": False, "cleanup_sigterm_sent": True, "cleanup_sigkill_sent": False}]}
        if mode == "invalid_child":
            receipt["local_child_outcomes"]["children"][0]["message"] = "private-text"
    api.logs[path + "/log"] = json.dumps(receipt).encode() + b"\n"
    if mode == "extra_output":
        api.logs[path + "/log"] += observation(intent)
    request = api.request

    def read(method, resource, **kwargs):
        result = request(method, resource, **kwargs)
        if mode == "changed_uid" and resource == path + "/log":
            api.objects[path]["metadata"]["uid"] = "replacement"
        return result

    monkeypatch.setattr(api, "request", read)
    api.calls.clear()
    expected = AuthorityRevoked if mode == "changed_uid" else (
        ValueError if mode in {"false_session", "extra_output", "invalid_child"} else TransformProtocolError)
    with pytest.raises(expected) as raised:
        await control.read_provider(intent=intent, authority=authority)
    if mode in {"diagnostic", "child_sigterm", "child_exit_zero"}:
        assert "authentication" in str(raised.value)
        assert sha256(raw_frame).hexdigest() in str(raised.value)
        assert "native outcome remains unknown" in str(raised.value)
    if mode in {"child_sigterm", "child_exit_zero"}:
        assert '"returncode_after_cleanup":' + ("0" if mode == "child_exit_zero" else "-15") in str(raised.value)
        assert '"cleanup_sigterm_sent":true' in str(raised.value)
    assert "private-text" not in str(raised.value)
    assert all(call[0] == "GET" for call in api.calls)
