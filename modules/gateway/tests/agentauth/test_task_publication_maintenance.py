"""Maintenance selects a reviewed contract without changing private requests."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth import task_publication_evidence, task_publication_recovery, task_publication_refusal_evidence, task_publication_refusal_recovery


@pytest.fixture
def command():
    spec = importlib.util.spec_from_file_location(
        "publication_maintenance_contract", Path(__file__).parents[2] / "scripts/reconcile-task-publication.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("contract", ["historical", "ref-create-403"])
def test_script_selects_only_the_matching_trusted_adapter_and_reconciler(command, contract):
    evidence, reconcile = command.reviewed_contract(contract)
    if contract == "historical":
        assert evidence is task_publication_evidence.HistoricalPublicationEvidence
        assert reconcile is task_publication_recovery.reconcile_publication
    else:
        assert evidence is task_publication_refusal_evidence.RefCreationRefusalEvidence
        assert reconcile is task_publication_refusal_recovery.reconcile_publication


@pytest.mark.parametrize("contract", [None, "auto", "403", "", {"source_hashes": {}}])
def test_script_cannot_infer_a_contract_from_operator_labels(command, contract):
    with pytest.raises(ValueError, match="explicit reviewed publication contract"):
        command.reviewed_contract(contract)


@pytest.fixture
def invocation(command, tmp_path, monkeypatch):
    config = dict.fromkeys(
        (
            *command.PROVENANCE,
            "requests_table",
            "authority_table",
            "validation_table",
            "artifact_bucket",
            "task_id",
            "reason",
            "owner_token_file",
            "product_id",
            "project_id",
            "result_id",
            "artifact_id",
            "attempt_id",
        ),
        "fixture",
    )
    config.update(account="123456789012", region="us-east-1")
    request, output = tmp_path / "request.json", tmp_path / "receipt.json"
    request.write_text(json.dumps(config))
    session = Mock(return_value=SimpleNamespace(client=lambda service: SimpleNamespace(get_caller_identity=lambda: {"Account": config["account"]})))
    monkeypatch.setattr(command.boto3, "Session", session)
    run = AsyncMock(
        return_value={"status": "preview", "snapshot": "a" * 64, "classification": "fixture", "task_resumed": False, "tool_output_available": False}
    )
    monkeypatch.setattr(command, "run", run)
    for name in ("WEBHOOK_EVENTS_TABLE", "AGENT_AUTHORITY_TABLE", "ADP_VALIDATION_TABLE", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    argv = ["reconcile-task-publication.py", "--request", str(request), "--output", str(output)]
    monkeypatch.setattr(command.sys, "argv", argv)
    return SimpleNamespace(**locals())


@pytest.mark.parametrize("contract", [None, "historical", "ref-create-403"])
def test_cli_default_and_explicit_contract_preserve_exact_request_shape(command, invocation, contract):
    i = invocation
    if contract is not None:
        i.argv.extend(["--contract", contract])
    command.main()
    request, args, aws = i.run.await_args.args
    assert request == i.config and "contract" not in request
    assert args.contract == (contract or "historical")
    assert args.apply is False and args.expected_snapshot is None
    assert aws is i.session.return_value
    i.session.assert_called_once_with(region_name="us-east-1")
    assert i.output.stat().st_mode & 0o777 == 0o600
    assert json.loads(i.output.read_text()) == i.run.return_value


def test_contract_is_not_an_extra_private_request_field(command, invocation):
    i = invocation
    i.request.write_text(json.dumps({**i.config, "contract": "ref-create-403"}))
    with pytest.raises(SystemExit) as error:
        command.main()
    assert error.value.code == 2
    assert not i.session.call_count and not i.run.await_count and not i.output.exists()
