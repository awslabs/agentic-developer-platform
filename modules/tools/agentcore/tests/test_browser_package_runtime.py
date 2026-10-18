"""Exercise lazy Browser entry points with only shared packages installed."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[4]


def test_shared_browser_startup_without_cyber_or_path_mutation(tmp_path):
    script = r'''
import sys
from unittest.mock import Mock, patch
before = list(sys.path)
from agentcore_tools.browser_runtime import local_browser, investigation_browser, native_browser
from agentcore_tools.browser_runtime.errors import BrowserBrokerError
assert sys.path == before
assert investigation_browser.validate_start({"url": "https://example.com"})["url"] == "https://example.com"
for url in ("https://user:pass@example.com", "https://example.com/?token=secret"):
    try:
        investigation_browser.validate_start({"url": url})
    except ValueError:
        pass
    else:
        raise AssertionError("credential URL accepted")
# Exercise the actual lazy imports and process entry point without provider work.
with patch.object(local_browser.subprocess, "Popen", return_value=Mock(poll=lambda: 1)) as launch:
    try:
        local_browser.investigation_request("start", {"url": "https://example.com"})
    except BrowserBrokerError as error:
        assert error.code == "session_ended"
    else:
        raise AssertionError("dead child was accepted")
    assert launch.call_args.args[0][1:3] == ["-m", "agentcore_tools.browser_runtime.local_browser"]
provider = Mock()
provider.start.return_value = "session"
provider.generate_ws_headers.return_value = ("wss://example.com", {})
playwright = Mock()
session = native_browser.open_native_browser("https://example.com", playwright, client_factory=lambda **kw: provider)
assert session is not None and provider.start.call_count == 1
assert not any(name in sys.modules for name in ("cyber_tools", "research_case", "browser_client", "case_capture"))
'''
    with tempfile.TemporaryDirectory(prefix="b6671-") as short_tmp:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "modules/tools/agentcore"), "TMPDIR": short_tmp}
        subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, check=True, timeout=20)


def test_browser_stop_needs_terminated_readback(monkeypatch):
    import boto3
    from agentcore_tools.browser_runtime.isolated_browser import stop_session

    class Provider:
        def __init__(self):
            self.status = "READY"
            self.calls = []

        def get_browser_session(self, **kwargs):
            self.calls.append("get")
            return {"status": self.status}

        def stop_browser_session(self, **kwargs):
            self.calls.append("stop")
            return {}

    provider = Provider()
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: provider)
    assert stop_session("private-session") is False
    assert provider.calls == ["get", "stop", "get"]
    provider.status = "TERMINATED"
    assert stop_session("private-session") is True
    assert provider.calls[-1] == "get"


def test_browser_supervisor_disregards_unverified_worker_stop(monkeypatch):
    from threading import Event, Lock, RLock
    from unittest.mock import Mock
    from agentcore_tools.browser_runtime import isolated_browser

    actor = isolated_browser.ProcessActor.__new__(isolated_browser.ProcessActor)
    actor.cleanup_lock = Lock()
    actor.ended = Event()
    actor.process = Mock(pid=123, poll=lambda: 0)
    actor.lock = RLock()
    actor.pending = {}
    actor.on_exit = lambda actor: None
    actor.session_id = "private-session"
    actor.close_result = {"cleanup_status": "stopped", "session_open": False}
    actor.stop = lambda session_id: False
    monkeypatch.setattr(isolated_browser.os, "killpg", lambda *args: None)
    actor.abort()
    assert actor.ended.is_set()
    assert actor.close_result["cleanup_status"] == "unknown"


def test_browser_close_returns_supervisor_verdict_not_worker_acknowledgement():
    from threading import Event, Lock, RLock
    from agentcore_tools.browser_runtime.isolated_browser import ProcessActor

    actor = ProcessActor.__new__(ProcessActor)
    actor.ended = Event()
    actor.call_lock = Lock()
    actor.lock = RLock()
    actor.pending = {}
    actor.sequence = 0
    actor.action_seconds = 1
    actor.close_result = {"cleanup_status": "unknown", "session_open": False}

    def send(message):
        actor.pending[message["id"]].set_result({"cleanup_status": "stopped", "session_open": False})
        actor.ended.set()

    actor._send = send
    assert actor.call({"action": "close"}) == actor.close_result
    assert actor.close_result["cleanup_status"] == "unknown"


def test_browser_start_deadline_is_checked_before_provider_and_limits_lease(monkeypatch):
    import time
    from unittest.mock import Mock
    import pytest
    from agentcore_tools.browser_runtime import investigation_browser, native_browser
    from agentcore_tools.browser_runtime.runtime_limits import LEASE_SECONDS

    current = int(time.time())
    with pytest.raises(investigation_browser.InvestigationError):
        investigation_browser.validate_start({"url": "https://example.com", "deadline_at": current})
    with pytest.raises(investigation_browser.InvestigationError):
        investigation_browser.validate_start({"url": "https://example.com", "deadline_at": "300"})
    assert investigation_browser.validate_start({"url": "https://example.com",
                                                 "deadline_at": current + 30})["deadline_at"] == current + 30
    provider = Mock()
    provider.start.return_value = "session"
    provider.generate_ws_headers.return_value = ("wss://example.com", {})
    session = native_browser.open_native_browser("https://example.com", Mock(),
        client_factory=lambda **kwargs: provider, deadline_at=current + 30)
    assert 1 <= provider.start.call_args.kwargs["session_timeout_seconds"] <= 30
    session.close()
    assert LEASE_SECONDS >= 30
    provider.reset_mock()
    with pytest.raises(ValueError, match="authority expired"):
        native_browser.open_native_browser("https://example.com", Mock(),
            client_factory=lambda **kwargs: provider, deadline_at=current - 1)
    provider.start.assert_not_called()


def test_browser_worker_lease_cannot_outlive_the_signed_deadline(monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    from unittest.mock import Mock
    import pytest
    from agentcore_tools.browser_runtime import isolated_browser
    from agentcore_tools.browser_runtime.investigation_browser import InvestigationError

    process = Mock()
    process.stdin = Mock()
    launched = Mock(return_value=process)
    monkeypatch.setattr(isolated_browser.subprocess, "Popen", launched)
    monkeypatch.setattr(isolated_browser.threading, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    with pytest.raises(InvestigationError, match="authority expired"):
        isolated_browser.ProcessActor({"url": "https://example.com", "deadline_at": int(time.time()) - 1},
                                      None, lambda _: None)
    launched.assert_not_called()
    deadline = int(time.time()) + 30
    actor = isolated_browser.ProcessActor({"url": "https://example.com", "deadline_at": deadline},
                                          None, lambda _: None)
    assert actor.deadline <= time.monotonic() + 30
    assert json.loads(process.stdin.write.call_args.args[0])["payload"]["deadline_at"] == deadline
