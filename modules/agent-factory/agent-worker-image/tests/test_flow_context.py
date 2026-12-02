"""Hosted Product discovery uses the existing authenticated worker transport."""

import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

WORKER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKER))

from lib import flow_context  # noqa: E402
from lib.mediated_github import MediatedRefused  # noqa: E402


def test_context_reads_without_cli_login_or_deployment(monkeypatch, capsys):
    response = {"schema_version": 1, "repository_context": {"status": "resolved"}, "product_profile": {"revision": 27}}
    request = Mock(return_value=response)
    monkeypatch.setattr(flow_context, "_request", request)
    assert flow_context.main([]) == 0
    request.assert_called_once_with({}, path="/internal/v1/agent/self/flow-authoring-context", max_response_bytes=512 * 1024)
    assert json.loads(capsys.readouterr().out) == response


def test_explicit_choice_is_a_pair_not_an_identity_override(monkeypatch):
    request = Mock(return_value={"schema_version": 1, "repository_context": {"status": "resolved"}})
    monkeypatch.setattr(flow_context, "_request", request)
    assert flow_context.main(["--product", "p", "--project", "j"]) == 0
    assert request.call_args.args == ({"product_id": "p", "project_id": "j"},)
    with pytest.raises(SystemExit):
        flow_context.main(["--product", "p"])
    assert request.call_count == 1


def test_refusal_has_nonzero_exit_and_no_fabricated_facts(monkeypatch, capsys):
    monkeypatch.setattr(flow_context, "_request", Mock(side_effect=MediatedRefused("operation refused")))
    assert flow_context.main([]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "Product context unavailable" in output.err


def test_worker_installs_command_and_persona_uses_it():
    dockerfile = (WORKER / "Dockerfile").read_text()
    assert "python3 -m lib.flow_context" in dockerfile
    persona = (WORKER.parent / "rules/personas/aidlc.md").read_text()
    assert "run `adp-flow-context` first" in persona
    assert "Do not search the filesystem" in persona
