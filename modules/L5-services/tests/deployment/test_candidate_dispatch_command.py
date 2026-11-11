"""The maintained operator command invokes one candidate and never resumes consumers."""

import base64
import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from l5_services.adapters.transform.qualification_candidate import ACTION
from l5_services.workers.transform_candidate_dispatch import PROTOCOL, REQUEST_KEY
from test_worker_lifecycle import ACCOUNT, MODULE, ROLE, SOURCE, WHEEL, FakeAWS

SPEC = importlib.util.spec_from_file_location("dispatch_transform_candidate", MODULE / "scripts/dispatch-transform-candidate.py")
dispatch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dispatch)


class CandidateAWS(FakeAWS):
    def __init__(self, fault=None):
        super().__init__("transform")
        self.mapping, self.rule = "Disabled", "DISABLED"
        self.code = dict.fromkeys(self.code, base64.b64encode(hashlib.sha256(self.archive).digest()).decode())
        self.fault = fault
        self.candidate_calls = []
        if fault == "mapping":
            self.mapping = "Enabled"
        if fault == "repair":
            self.rule = "ENABLED"
        if fault == "archive":
            self.code[self.prefix + "-worker"] = "stale"

    def __call__(self, *args):
        if args[:2] == ("lambda", "invoke"):
            payload = json.loads(args[args.index("--payload") + 1])
            if REQUEST_KEY in payload:
                self.calls.append(args)
                self.candidate_calls.append(payload)
                assert os.environ["AWS_MAX_ATTEMPTS"] == "1"
                assert "--invocation-type" in args and args[args.index("--invocation-type") + 1] == "RequestResponse"
                assert args[args.index("--cli-read-timeout") + 1] == "330"
                assert self.mapping == "Disabled" and self.rule == "DISABLED"
                if self.fault == "uncertain":
                    raise subprocess.CalledProcessError(1, args)
                selected = payload[REQUEST_KEY]
                result = {"protocol": PROTOCOL, "operation_id": selected["operation_id"],
                    "request_sha256": "f" * 64 if self.fault == "response" else selected["request_sha256"],
                    "state": "outcome_unknown" if self.fault == "blocked" else "succeeded",
                    "work_state": "blocked" if self.fault == "blocked" else "completed",
                    "terminal_observed": self.fault != "blocked", "qualified": False, "normal_run_admitted": False}
                Path(args[-1]).write_text(json.dumps(result))
                if self.fault == "final_mapping":
                    self.mapping = "Enabled"
                return {"StatusCode": 200}
        result = super().__call__(*args)
        if args[:2] == ("lambda", "get-function-configuration"):
            result["Timeout"] = 25 if self.fault == "timeout" else 300
        return result


def arguments(tmp_path):
    selected = {"action": ACTION, "purpose": ACTION, "qualified": False, "operation_id": "operation-a",
                "scope": {"tenant_id": "tenant-a", "product_id": "product-a", "project_id": "project-a"}}
    observation = tmp_path / "observation.json"
    observation.write_text(json.dumps({"operation_id": "operation-a", "action": ACTION, "selection": selected,
                                      "qualified": False, "normal_run_admitted": False}))
    return ["--environment", "dev", "--account", ACCOUNT, "--role-arn", ROLE,
            "--bucket", "private-artifacts", "--source-sha", SOURCE, "--gateway-wheel-sha256", WHEEL,
            "--manifest-version", "manifest-v1", "--candidate-observation", str(observation),
            "--receipt", str(tmp_path / "dispatch.json")]


@pytest.mark.parametrize("fault", [None, "mapping", "repair", "archive", "timeout", "role", "observation", "uncertain", "response", "blocked", "final_mapping"])
def test_dispatch_checks_target_archive_and_paused_consumers_without_infrastructure_writes(monkeypatch, tmp_path, fault):
    fake = CandidateAWS(fault)
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "4")
    args = arguments(tmp_path)
    if fault == "role":
        args[args.index("--role-arn") + 1] = f"arn:aws:iam::{ACCOUNT}:role/different"
    if fault == "observation":
        path = tmp_path / "observation.json"
        value = json.loads(path.read_text())
        path.write_text(json.dumps({**value, "qualified": True}))
    result = dispatch.main(args)
    assert result == (0 if fault is None else 1)
    receipt = json.loads((tmp_path / "dispatch.json").read_text())
    invoked = fault in {None, "uncertain", "response", "blocked", "final_mapping"}
    assert len(fake.candidate_calls) == int(invoked)
    assert receipt["candidate_invocation_requested"] is invoked
    assert receipt["qualified"] is False and receipt["normal_run_admitted"] is False
    assert os.environ["AWS_MAX_ATTEMPTS"] == "4"
    assert not any(call[0] in {"sqs", "events", "lambda", "iam"} and call[1] in {
        "receive-message", "delete-message", "send-message", "purge-queue", "enable-rule", "disable-rule",
        "update-event-source-mapping", "update-function-code", "update-function-configuration", "put-role-policy",
    } for call in fake.calls)
    if fault is None:
        assert receipt["result"] == "observed" and receipt["candidate"]["terminal_observed"] is True
        assert receipt["observed"]["mapping_state"] == "Disabled"
    if fault == "uncertain":
        assert receipt["failure_stage"] == "candidate_invocation"


def test_existing_receipt_cannot_be_overwritten_or_reinvoked(monkeypatch, tmp_path):
    fake = CandidateAWS()
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    args = arguments(tmp_path)
    receipt = tmp_path / "dispatch.json"
    receipt.write_text("retained original dispatch")
    with pytest.raises(SystemExit):
        dispatch.main(args)
    assert not fake.calls and receipt.read_text() == "retained original dispatch"
