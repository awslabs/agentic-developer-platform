"""Exercise the hosted authoring path without GitHub writes or live AWS access."""

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import MagicMock
from urllib.error import HTTPError

import pytest

WORKER = Path(__file__).resolve().parents[1]
ROOT = WORKER.parents[2]
sys.path.insert(0, str(WORKER))

from lib import engine_registration as registration  # noqa: E402
from lib import flow_authoring as authoring  # noqa: E402


@pytest.fixture
def proposal(tmp_path, monkeypatch):
    document = json.loads(
        (ROOT / "modules/gateway/tests/orchestration/fixtures/proposal.bounded.json").read_text()
    )
    document["proposed_execution_policy"]["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(days=14)
    ).isoformat()
    document["org_id"] = ""
    artifact = registration.proposal_artifact_path(tmp_path, 12)
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps(document))
    monkeypatch.setenv("ADP_TENANT_ID", document["proposed_execution_policy"]["org_id"])
    monkeypatch.setenv("ADP_GATEWAY_ENDPOINT", "https://gateway.invalid")
    monkeypatch.setenv("ADP_MESSAGE_ID", "test-run")
    for variable in (
        registration.DISABLED_ENV,
        registration.AMENDMENT_REQUEST_ENV,
        registration.FLOW_ID_ENV,
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(
        registration, "_sigv4_sign_request", lambda _method, _url, headers, _data: headers
    )
    monkeypatch.setattr(registration.time, "sleep", lambda *_: None)
    return tmp_path, artifact, document


def preview(**overrides):
    return {
        "would_register": True,
        "execution_is_unbounded": False,
        "proposed_execution_policy": {"limits": {}},
        "plan_hash": "hash-1",
        "plan_hash_is_bindable": True,
        **overrides,
    }


def receipt(**overrides):
    return {"flow_id": "flow-1", "plan_version": 1, "plan_hash": "hash-1", **overrides}


def response(body):
    value = MagicMock()
    value.__enter__.return_value = value
    value.read.return_value = json.dumps(body).encode()
    return value


def test_registration_previews_identical_tenant_bound_document_before_post(proposal, monkeypatch):
    folder, artifact, document = proposal
    http = MagicMock(side_effect=[response(preview()), response(receipt())])
    monkeypatch.setattr(registration, "urlopen", http)
    assert registration.register_loop_proposal(work_dir=folder, issue=12) == receipt()
    requests = [call.args[0] for call in http.call_args_list]
    assert requests[0].full_url.endswith("/agent/orchestration/flows/drafts/preview")
    assert requests[1].full_url.endswith("/agent/orchestration/flows/drafts")
    assert requests[0].data == requests[1].data
    assert json.loads(requests[0].data)["org_id"] == document["proposed_execution_policy"]["org_id"]
    assert requests[0].get_header("X-agent-runid") == "test-run"
    assert json.loads(artifact.read_text())["org_id"] == ""


def test_invalid_prerequisites_never_reach_gateway(proposal, monkeypatch):
    folder, artifact, document = proposal
    document["proposed_execution_policy"]["evaluation_acceptance"] = {}
    artifact.write_text(json.dumps(document))
    http = MagicMock()
    monkeypatch.setattr(registration, "urlopen", http)
    with pytest.raises(registration.EngineRegistrationError, match="every eval address"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)
    http.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        preview(would_register=False, violations=["schema changed"]),
        preview(execution_is_unbounded=True),
        preview(plan_hash_is_bindable=False),
    ],
)
def test_preview_refusal_stops_registration(proposal, monkeypatch, body):
    folder, _, _ = proposal
    http = MagicMock(return_value=response(body))
    monkeypatch.setattr(registration, "urlopen", http)
    with pytest.raises(registration.EngineRegistrationError, match="preflight failed"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)
    assert http.call_count == 1


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("lost response"), HTTPError("url", 503, "unavailable", {}, io.BytesIO(b"down"))],
)
def test_transient_registration_retries_identical_document(proposal, monkeypatch, failure):
    folder, _, _ = proposal
    http = MagicMock(
        side_effect=[response(preview()), failure, response(receipt(already_registered=True))]
    )
    monkeypatch.setattr(registration, "urlopen", http)
    note = registration.required_draft_registration_note(work_dir=folder, issue=12)
    assert "already registered" in note
    assert http.call_args_list[1].args[0].data == http.call_args_list[2].args[0].data


def test_permanent_refusal_is_not_retried(proposal, monkeypatch):
    folder, _, _ = proposal
    http = MagicMock(
        side_effect=[
            response(preview()),
            HTTPError("url", 422, "bad", {}, io.BytesIO(b"invalid scope")),
        ]
    )
    monkeypatch.setattr(registration, "urlopen", http)
    with pytest.raises(registration.EngineRegistrationError, match="invalid scope"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)
    assert http.call_count == 2


def test_exhausted_retries_remain_incomplete_and_preserve_artifact(proposal, monkeypatch):
    folder, artifact, _ = proposal
    original = artifact.read_bytes()
    http = MagicMock(
        side_effect=[response(preview()), TimeoutError(), TimeoutError(), TimeoutError()]
    )
    monkeypatch.setattr(registration, "urlopen", http)
    with pytest.raises(registration.EngineRegistrationError, match="cannot reach gateway"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)
    assert http.call_count == 4
    assert artifact.read_bytes() == original


@pytest.mark.parametrize("result", [{}, receipt(plan_hash="different"), receipt(flow_id=None)])
def test_registration_requires_matching_receipt(proposal, monkeypatch, result):
    folder, _, _ = proposal
    monkeypatch.setattr(
        registration, "urlopen", MagicMock(side_effect=[response(preview()), response(result)])
    )
    with pytest.raises(registration.EngineRegistrationError, match="registration receipt"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)


@pytest.mark.parametrize("stage_format", ["json", "md", "draft"])
def test_missing_final_proposal_is_incomplete(proposal, stage_format):
    folder, artifact, _ = proposal
    artifact.unlink()
    space = folder / "aidlc/spaces/issue-12"
    if stage_format == "json":
        (space / "aidlc-state.json").write_text('{"stage":"loop-proposal"}')
    elif stage_format == "md":
        (space / "aidlc-state.md").write_text("**Stage**: Loop Proposal\n")
    else:
        artifact.with_name("wave-map.md").write_text("Wave 1")
    with pytest.raises(registration.EngineRegistrationError, match="proposal.json is missing"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)


def test_earlier_stage_and_other_intent_are_not_failed(proposal):
    folder, artifact, _ = proposal
    artifact.unlink()
    (folder / "aidlc/spaces/issue-12/aidlc-state.json").write_text(
        '{"stage":"requirements-analysis"}'
    )
    assert registration.required_draft_registration_note(work_dir=folder, issue=12) == ""
    artifact.write_text("{}")
    assert registration.required_draft_registration_note(work_dir=folder, issue=99) == ""


def test_disabled_final_registration_is_incomplete(proposal, monkeypatch):
    folder, _, _ = proposal
    monkeypatch.setenv(registration.DISABLED_ENV, "true")
    with pytest.raises(registration.EngineRegistrationError, match="disabled"):
        registration.required_draft_registration_note(work_dir=folder, issue=12)


def test_commissioned_amendment_does_not_reregister_original_flow(proposal, monkeypatch):
    folder, _, _ = proposal
    monkeypatch.setenv(registration.AMENDMENT_REQUEST_ENV, "request")
    monkeypatch.setenv(registration.FLOW_ID_ENV, "flow")
    assert registration.required_draft_registration_note(work_dir=folder, issue=12) == ""


def test_bundle_validates_customer_checkout_without_adp_source(proposal, monkeypatch, tmp_path):
    _, artifact, _ = proposal
    source = tmp_path / "source/agent-factory"
    source.mkdir(parents=True)
    (source / "skills").symlink_to(WORKER.parent / "skills", target_is_directory=True)
    runtime = tmp_path / "runtime"
    subprocess.run(
        ["bash", str(WORKER / "stage-personas.sh"), str(source.parent), str(runtime)],
        check=True,
        capture_output=True,
    )
    shutil.copytree(WORKER / "lib", runtime / "lib")
    customer = tmp_path / "customer"
    customer.mkdir()
    assert not (customer / "modules/gateway").exists()
    assert not (customer / ".github/scripts/validate_loop_proposal.py").exists()
    result = subprocess.run(
        [sys.executable, "-m", "lib.flow_authoring", "--help"],
        cwd=customer,
        env={**os.environ, "PYTHONPATH": str(runtime)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    spec = importlib.util.spec_from_file_location(
        "staged_authoring", runtime / "lib/flow_authoring.py"
    )
    staged = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(staged)
    assert staged.shared_helpers() == runtime / "skills/_shared"
    http = MagicMock(return_value=response(preview()))
    monkeypatch.setattr(registration, "urlopen", http)
    monkeypatch.chdir(customer)
    assert staged.main(["--authored", str(artifact)]) == 0
    assert http.call_count == 1
    assert http.call_args.args[0].full_url.endswith("/preview")


@pytest.mark.parametrize("path", ["self_created", "entrypoint_created", "existing_pr"])
def test_finalization_failure_never_reports_success_or_handoff(path, monkeypatch):
    import entrypoint

    monkeypatch.syspath_prepend(str(WORKER / "tests"))
    from test_entrypoint_handoff import _stub_entrypoint

    _stub_entrypoint(entrypoint, monkeypatch, path)
    monkeypatch.setattr(
        entrypoint,
        "_register_authored_draft",
        MagicMock(side_effect=registration.EngineRegistrationError("schema refused")),
    )
    comment, status, handoff = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(entrypoint, "_post_comment", comment)
    monkeypatch.setattr(entrypoint, "update_invocation_status", status)
    monkeypatch.setattr(entrypoint, "delivery_handoff_note", handoff)
    assert (
        entrypoint._handle_success(
            "example/repository", 12, "agent/issue-12", "aidlc", "run", "arrival"
        )
        == 1
    )
    assert comment.call_args.args[3] == "failed"
    assert "schema refused" in comment.call_args.args[4]
    assert status.call_args.args[2] == "failed"
    handoff.assert_not_called()


def test_product_defaults_are_saved_before_registration_not_during_it(proposal, monkeypatch):
    # Reuse the recorded authoring interview, exercising the real shared resolver.
    monkeypatch.syspath_prepend(str(WORKER.parent / "skills/adp-flow/tests"))
    from test_prerequisite_defaults import example, WRITER

    folder, artifact, _ = proposal
    fixture_dir = folder / "recorded-interview"
    fixture_dir.mkdir()
    intent, ledger, facts = example.__wrapped__(fixture_dir)
    document, _, _ = WRITER.build_plan(intent, ledger, facts)
    node = next(n for n in document["nodes"] if n.get("issue_ref") == "103")
    for field in ("repository", "target", "component", "default_branch", "workflows"):
        node["operational_release_binding"].pop(field)
    node["required_inputs"] = [
        i for i in node["required_inputs"] if i["source"].startswith("node:")
    ]
    node["evidence_expectations"] = []
    artifact.write_text(json.dumps(document))
    artifact.with_name("authoring-facts.json").write_text(json.dumps(facts))
    original = artifact.read_bytes()
    with pytest.raises(ValueError, match="have not been saved"):
        authoring.prepare_document(document, artifact)
    assert artifact.read_bytes() == original
    prepared = authoring.prepare_document(document, artifact, write_defaults=True)
    assert json.loads(artifact.read_text()) == prepared
    assert (
        next(n for n in prepared["nodes"] if n["address"] == node["address"])[
            "operational_release_binding"
        ]["default_branch"]
        == "trunk"
    )
    report = json.loads(artifact.with_name("prerequisite-defaults.json").read_text())
    assert report["applied"] and not report["unresolved"]
    assert authoring.prepare_document(prepared, artifact) == prepared
    authoring.prepare_document(prepared, artifact, write_defaults=True)
    assert json.loads(artifact.with_name("prerequisite-defaults.json").read_text()) == report


def test_unresolved_product_choices_stop_even_a_structurally_complete_plan(proposal):
    _, artifact, document = proposal
    artifact.with_name("authoring-facts.json").write_text(
        json.dumps({"node_environment_selections": {"node": "production"}})
    )
    with pytest.raises(ValueError, match="Read the Product profile"):
        authoring.prepare_document(document, artifact)


def test_amendment_validation_preserves_legacy_policy_and_cannot_register(proposal, monkeypatch):
    _, artifact, document = proposal
    document.pop("product_id")
    document["execution_policy"] = document.pop("proposed_execution_policy")
    artifact.write_text(json.dumps(document))
    original = artifact.read_bytes()
    http = MagicMock(return_value=response(preview()))
    monkeypatch.setattr(registration, "urlopen", http)
    assert authoring.main(["--authored", "--amendment", str(artifact)]) == 0
    assert artifact.read_bytes() == original
    assert http.call_count == 1
    assert http.call_args.args[0].full_url.endswith("/preview")
    assert authoring.main(["--amendment", "--write-defaults", str(artifact)]) == 1
    assert http.call_count == 1


def test_cli_rejects_wrong_policy_tenant_before_preview(proposal, monkeypatch):
    _, artifact, document = proposal
    document["proposed_execution_policy"]["org_id"] = "another-tenant"
    artifact.write_text(json.dumps(document))
    http = MagicMock()
    monkeypatch.setattr(registration, "urlopen", http)
    assert authoring.main(["--authored", str(artifact)]) == 1
    http.assert_not_called()
