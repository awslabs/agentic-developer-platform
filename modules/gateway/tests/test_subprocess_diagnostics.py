"""Failures retain child context without changing outcomes or exposing credentials."""

import subprocess
from types import SimpleNamespace

import pytest

from tests.migrations import conftest_postgres
from tests.subprocess_diagnostics import report_child_failure


def test_child_output_redacts_credentials_before_bounding_tail(capsys):
    secret = "sensitive-offline-value" * 1000
    report_child_failure(
        "offline failure",
        ("old noise" * 3000 + secret + "\nFAILED selected_case: deadline exceeded").encode(),
        b"Bearer token-value\neyJhbGciOiJSUzI1NiJ9.payload.signature\npostgresql+asyncpg://user:password@localhost/db",
        secrets=(secret,),
    )
    output = capsys.readouterr().out
    assert "FAILED selected_case: deadline exceeded" in output
    assert "sensitive-offline-value" not in output and "token-value" not in output
    assert "payload.signature" not in output and "user:password" not in output
    assert len(output) < 16500


def test_alembic_interruption_reaps_child_and_preserves_original_failure(monkeypatch, capsys):
    class Interrupted(BaseException):
        pass

    interruption = Interrupted("original timeout")
    calls = []

    class Child:
        def communicate(self):
            calls.append("communicate")
            if len(calls) == 1:
                raise interruption
            return "active revision 201", "waiting postgresql://user:password@localhost/db"

        def poll(self):
            return None

        def kill(self):
            calls.append("kill")

    monkeypatch.setattr(conftest_postgres.subprocess, "Popen", lambda *args, **kwargs: Child())
    with pytest.raises(Interrupted) as raised:
        conftest_postgres.run_alembic("postgresql://user:password@localhost/db", "upgrade", "head")
    assert raised.value is interruption
    assert calls == ["communicate", "kill", "communicate"]
    output = capsys.readouterr().out
    assert "Interrupted Alembic upgrade head" in output and "active revision 201" in output
    assert "password" not in output


@pytest.mark.parametrize("returncode", [0, 1])
def test_alembic_completion_preserves_output_and_exit_code(monkeypatch, capsys, returncode):
    calls = []

    def launch(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=returncode, communicate=lambda: ("original stdout", "original stderr"))

    monkeypatch.setattr(conftest_postgres.subprocess, "Popen", launch)
    result = conftest_postgres.run_alembic("postgresql://user:password@localhost/db", "downgrade", "base")
    assert isinstance(result, subprocess.CompletedProcess) and result.returncode == returncode
    assert (result.stdout, result.stderr) == ("original stdout", "original stderr")
    command, options = calls[0]
    assert command[-2:] == ["downgrade", "base"] and options["text"] is True
    assert options["env"]["BG_DATABASE_URL"] == "postgresql+asyncpg://user:password@localhost/db"
    assert capsys.readouterr().out == ""
