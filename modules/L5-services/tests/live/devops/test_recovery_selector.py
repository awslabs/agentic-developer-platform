"""Offline SCN-02 authorization, journal and fault-selector checks."""

import json
import time
from datetime import UTC, datetime

import pytest

from recovery_selector import ACTIONS, READBACKS, HTTPRecoveryTarget, authorize_recovery, qualify_recovery
from test_recovery import FakeReader, FakeTarget, recovery_case
from test_selector import FakeReader as FakeReleaseReader, selector_case


@pytest.fixture
def recovery_selection(selector_case, monkeypatch):
    manifest, path, directory, prior_reader = selector_case
    manifest["authorization"]["scenarios"].append("recovery")
    manifest["recovery"] = recovery_case.__wrapped__()["recovery"]
    manifest["recovery"]["users"] = [
        {"id": "user-one", "credential_ref": "DEVOPS_USER_ONE_TOKEN"},
        {"id": "user-two", "credential_ref": "DEVOPS_USER_TWO_TOKEN"}]
    for index, name in enumerate(("DEVOPS_USER_ONE_TOKEN", "DEVOPS_USER_TWO_TOKEN")):
        monkeypatch.setenv(name, f"different-human-{index}")
    for label, names in (("action", ACTIONS), ("readback", READBACKS)):
        manifest["recovery"][label + "_channels"] = {
            name: {"source": name, "url": f"https://{label}-{name.replace('_', '-')}.example.org/",
                   "token_env": f"DEVOPS_{label.upper()}_{name.upper()}_TOKEN"}
            for name in names}
        for name in names:
            monkeypatch.setenv(f"DEVOPS_{label.upper()}_{name.upper()}_TOKEN", f"private-{label}-{name}-token")
    path.write_text(json.dumps(manifest))
    return manifest, path, directory, prior_reader


class FakeAdapter:
    def __init__(self, manifest, directory, *, deadline, max_requests):
        self.driver = FakeTarget()
        self.reader = FakeReader(self.driver)
        self.closed = False

    def close(self):
        self.closed = True

    def launch(self, credential, scope, kind, attempt_ref):
        synthetic_credential = "SECRET_USER_ONE" if credential == "DEVOPS_USER_ONE_TOKEN" else "SECRET_USER_TWO"
        return self.driver.launch(synthetic_credential, scope, kind, attempt_ref)

    def __getattr__(self, name):
        target = self.driver if hasattr(self.driver, name) else self.reader
        return getattr(target, name)


def test_recovery_selector_requires_private_bound_authorization_and_retains_receipt(recovery_selection):
    manifest, path, directory, prior_reader = recovery_selection
    adapters = []
    def factory(fixture, evidence_dir, **kwargs):
        adapter = FakeAdapter(fixture, evidence_dir, **kwargs)
        adapters.append(adapter)
        return adapter
    result = qualify_recovery(manifest["release"]["source_sha"], path, directory,
                              target_factory=factory,
                              release_reader_factory=lambda fixture, **kwargs: FakeReleaseReader(
                                  fixture, prior_reader, **kwargs),
                              now=datetime(2026, 10, 28, tzinfo=UTC))
    assert result == manifest["authorization"]["run_id"]
    assert adapters[0].closed
    evidence = json.loads((directory / f"devops-{result}-recovery.json").read_text())
    assert evidence["cleanup"]["owned_absent"] is True
    assert set(evidence["recovery"]) == {"worker", "event", "reporting"}


@pytest.mark.parametrize("mutate", [
    lambda manifest, monkeypatch: manifest["recovery"].update(authorized_faults=False),
    lambda manifest, monkeypatch: manifest["recovery"]["readback_channels"].pop("provider_calls"),
    lambda manifest, monkeypatch: monkeypatch.setenv("DEVOPS_READBACK_WORK_TOKEN", "private-action-launch-token"),
    lambda manifest, monkeypatch: monkeypatch.delenv("DEVOPS_USER_ONE_TOKEN"),
    lambda manifest, monkeypatch: manifest["recovery"].update(foreign_scope=manifest["recovery"]["scope"]),
])
def test_recovery_selector_fails_before_faults_without_isolated_authority(recovery_selection, monkeypatch, mutate):
    manifest, path, directory, prior_reader = recovery_selection
    mutate(manifest, monkeypatch)
    with pytest.raises(ValueError):
        authorize_recovery(manifest, manifest["release"]["source_sha"], directory,
                           now=datetime(2026, 10, 28, tzinfo=UTC))
    assert list(directory.iterdir()) == []


def test_live_action_adapter_sends_missing_and_invalid_tokens_without_reusing_user_credential(recovery_selection):
    import httpx
    manifest, path, directory, prior_reader = recovery_selection
    requests = []
    def respond(request):
        requests.append(request)
        payload = json.loads(request.content)
        return httpx.Response(401, json={"target_ref": manifest["target_ref"],
            "qualification_run_id": manifest["authorization"]["run_id"],
            "observation": {"error": "session_required"}})
    adapter = HTTPRecoveryTarget(manifest, directory, deadline=time.monotonic() + 15, max_requests=60)
    adapter.client.close()
    adapter.client = httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False)
    try:
        scope = manifest["recovery"]["scope"]
        assert adapter.launch("DEVOPS_USER_ONE_TOKEN", scope, "missing", "attempt-missing")["status"] == 401
        assert adapter.launch("DEVOPS_USER_ONE_TOKEN", scope, "invalid", "attempt-invalid")["status"] == 401
        assert "Authorization" not in requests[0].headers
        assert requests[1].headers["Authorization"] == "Bearer invalid"
        entries = (directory / f"devops-{manifest['authorization']['run_id']}-recovery.jsonl").read_text().splitlines()
        assert len(entries) == 4
        assert all("different-human" not in entry for entry in entries)
    finally:
        adapter.close()
    with pytest.raises(FileExistsError):
        HTTPRecoveryTarget(manifest, directory, deadline=time.monotonic() + 15, max_requests=60)


def test_uncertain_submission_is_journaled_without_retry(recovery_selection):
    import httpx
    manifest, path, directory, prior_reader = recovery_selection
    adapter = HTTPRecoveryTarget(manifest, directory, deadline=time.monotonic() + 15, max_requests=60)
    adapter.client.close()
    adapter.client = httpx.Client(transport=httpx.MockTransport(
        lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("ack uncertain"))), follow_redirects=False)
    try:
        with pytest.raises(TimeoutError):
            adapter.submit(manifest["recovery"]["scope"], "worker", manifest["recovery"]["receipts"]["worker"])
    finally:
        adapter.close()
    entries = [json.loads(line) for line in (directory / f"devops-{manifest['authorization']['run_id']}-recovery.jsonl").read_text().splitlines()]
    assert [entry["phase"] for entry in entries] == ["prepared", "uncertain"]
    assert entries[0]["receipt"] == entries[1]["receipt"]


def test_cleanup_has_bounded_grace_after_operation_deadline(recovery_selection):
    import httpx
    manifest, path, directory, prior_reader = recovery_selection
    adapter = HTTPRecoveryTarget(manifest, directory, deadline=time.monotonic() - 1, max_requests=50)
    adapter.client.close()
    adapter.client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(204)), follow_redirects=False)
    try:
        with pytest.raises(ValueError, match="deadline"):
            adapter.submit(manifest["recovery"]["scope"], "worker", manifest["recovery"]["receipts"]["worker"])
        adapter.cleanup_routes(manifest["recovery"]["scope"], manifest["recovery"]["owned_routes"])
        assert adapter.cleanup_phase
    finally:
        adapter.close()
    entries = (directory / f"devops-{manifest['authorization']['run_id']}-recovery.jsonl").read_text().splitlines()
    assert [json.loads(line)["phase"] for line in entries] == ["prepared", "acknowledged"]
