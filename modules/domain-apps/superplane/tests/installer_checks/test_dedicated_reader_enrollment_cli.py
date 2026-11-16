"""The maintained CLI reaches only the selected, owner-locked reader phase."""

import contextlib
import json
from pathlib import Path

import pytest

from installation import dedicated_reader_enrollment_cli as cli
from installation.config import digest


def test_cli_applies_only_saved_reader_plan_under_original_lock(tmp_path, monkeypatch):
    env = {"control_plane_only": True}
    release = {"source": "approved"}
    output = tmp_path / "run"
    output.mkdir()
    (tmp_path / "environment.json").write_text(json.dumps(env))
    (tmp_path / "release.json").write_text(json.dumps(release))
    receipt = {
        "version": 1,
        "installation_id": "owner",
        "environment": env,
        "release_lock": release,
        "run_id": "a" * 16,
        "status": "reader-enrollment-planned",
    }
    (output / "receipt.json").write_text(json.dumps(receipt))
    plan = {"exact": "reader-plan"}
    (output / "reader-enrollment-plan.json").write_text(json.dumps(plan))
    calls = []

    class Installer:
        def __init__(self, environment, lock, directory, **kwargs):
            self.env, self.lock, self.directory = environment, lock, directory
            self.owner, self.release = "owner", digest(lock)
            self.receipt = {}
            self.receipt_path = Path(directory) / "receipt.json"

        def target(self):
            calls.append("target")

        @contextlib.contextmanager
        def exclusive(self):
            calls.append("lock")
            yield
            calls.append("unlock")

    def apply(installer, value, approved):
        assert installer.run_id == "a" * 16
        assert value == plan and approved == digest(plan)
        calls.append("reader-apply")
        return {"state": "installed-paused"}

    monkeypatch.setattr(cli, "Installer", Installer)
    monkeypatch.setattr(cli, "validate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "apply_locked", apply)
    assert (
        cli.main(
            [
                "--environment",
                str(tmp_path / "environment.json"),
                "--release-lock",
                str(tmp_path / "release.json"),
                "--output",
                str(output),
                "--apply",
                "--approved-plan-sha256",
                digest(plan),
            ]
        )
        == 0
    )
    assert calls == ["target", "lock", "reader-apply", "unlock"]


def test_retained_lock_is_rechecked_and_released_only_after_success(monkeypatch):
    from types import SimpleNamespace

    events = []
    lock = {"etag": "original"}
    installer = SimpleNamespace(
        receipt={"remote_lock": lock},
        release_lock=lambda value: events.append(("release", value)),
    )
    monkeypatch.setattr(cli, "require_lock", lambda _: events.append("verify-lock"))

    def fail():
        raise RuntimeError("observe incomplete")

    with pytest.raises(RuntimeError):
        cli.locked(installer, fail)
    assert events == ["verify-lock"]
    assert cli.locked(installer, lambda: "complete") == "complete"
    assert events[-1] == ("release", lock)
