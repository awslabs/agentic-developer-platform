"""The maintained operator command checks the installed target and never resumes it."""

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest

from l5_services.well_architected_dispatch_protocol import PROTOCOL, REQUEST_KEY
from test_worker_lifecycle import ACCOUNT, MODULE, ROLE, SOURCE, WHEEL, FakeAWS


SPEC = importlib.util.spec_from_file_location("dispatch_wa_work", MODULE / "scripts/dispatch-well-architected-work.py")
dispatch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dispatch)


class DispatchAWS(FakeAWS):
    def __init__(self, fault=None):
        super().__init__("well_architected")
        self.mapping, self.rule = "Disabled", "DISABLED"
        self.code = dict.fromkeys(self.code, base64.b64encode(hashlib.sha256(self.archive).digest()).decode())
        self.fault, self.selected_calls = fault, []
        if fault == "mapping":
            self.mapping = "Enabled"
        if fault == "repair":
            self.rule = "ENABLED"
        if fault == "archive":
            self.code[self.prefix + "-worker"] = "stale"
        if fault == "manifest":
            self.source = "c" * 40
        if fault == "database":
            self.database_probe_responses[self.prefix + "-worker"] = {"service_id": "well_architected", "status": "failed"}

    def __call__(self, *args):
        if args[:2] == ("lambda", "invoke"):
            payload = json.loads(args[args.index("--payload") + 1])
            if REQUEST_KEY in payload:
                self.calls.append(args)
                self.selected_calls.append(payload)
                assert os.environ["AWS_MAX_ATTEMPTS"] == "1"
                assert args[args.index("--invocation-type") + 1] == "RequestResponse"
                assert args[args.index("--cli-read-timeout") + 1] == "55"
                assert self.mapping == "Disabled" and self.rule == "DISABLED"
                response_path = Path(args[-1])
                retained = json.loads(response_path.with_name(response_path.name.removesuffix(".lambda-response.json")).read_text())
                assert retained["request"] == payload and retained["invocation_requested"] is True
                if self.fault == "uncertain":
                    raise subprocess.CalledProcessError(1, args)
                selected = payload[REQUEST_KEY]
                result = {
                    "protocol": PROTOCOL, "action": selected["action"], "selection": selected["selection"],
                    "parent_sha256": selected.get("parent_sha256", "a" * 64), "parent_state": "running",
                    "work": {"work_id": "work-example", "generation": 1, "fence": 0,
                             "due_at": "2026-11-16T00:00:00+00:00", "state": "pending", "lease_until": None},
                    "outcome": "ready" if selected["action"] == "inspect" else "worker_completed",
                    "reason": None, "worker_returned": None if selected["action"] == "inspect" else True,
                    "native_acceptance": "not_evaluated", "release_qualification": "not_evaluated",
                }
                if self.fault == "response":
                    result["selection"] = {**result["selection"], "product_id": "foreign"}
                if self.fault == "noop":
                    result.update(outcome="noop", reason="not_due", worker_returned=None)
                if self.fault == "worker_incomplete":
                    result.update(outcome="worker_incomplete", worker_returned=False)
                response_path.write_text(json.dumps(result))
                if self.fault == "final_mapping":
                    self.mapping = "Enabled"
                if self.fault == "crash":
                    raise KeyboardInterrupt("lost client after invoking")
                return {"StatusCode": 200, **({"FunctionError": "Unhandled"} if self.fault == "function" else {})}
        result = super().__call__(*args)
        if args[:2] == ("lambda", "get-function-configuration"):
            result["Timeout"] = 25
            function = args[args.index("--function-name") + 1]
            if function.endswith("-worker") and self.fault in {"timeout", "worker_oversized"}:
                result["Timeout"] = 24 if self.fault == "timeout" else 300
            if function.endswith("-repair") and self.fault in {"repair_timeout", "repair_oversized"}:
                result["Timeout"] = 24 if self.fault == "repair_timeout" else 300
            if self.selected_calls and self.fault == "revision":
                result["RevisionId"] = "changed-after-invocation"
        return result


def arguments(tmp_path):
    request = tmp_path / "request.json"
    request.write_text(json.dumps({REQUEST_KEY: {
        "protocol": PROTOCOL, "action": "inspect", "selection": {
            "tenant_id": "tenant-example", "product_id": "product-example", "project_id": "project-example",
            "parent_kind": "run", "parent_id": "run-example",
        },
    }}))
    request.chmod(0o600)
    return ["--environment", "dev", "--account", ACCOUNT, "--role-arn", ROLE, "--bucket", "private-artifacts",
            "--source-sha", SOURCE, "--gateway-wheel-sha256", WHEEL, "--manifest-version", "manifest-v1",
            "--request", str(request), "--receipt", str(tmp_path / "inspection.json")]


def infrastructure_unchanged(fake):
    assert not any(call[0] in {"sqs", "iam"} and not call[1].startswith(("get-", "list-"))
                   or call[:2] in {("events", "enable-rule"), ("events", "disable-rule"),
                                   ("lambda", "update-event-source-mapping"), ("lambda", "update-function-code"),
                                   ("lambda", "update-function-configuration"), ("lambda", "put-function-recursion-config"),
                                   ("s3api", "put-object")} for call in fake.calls)


@pytest.mark.parametrize("fault", [None, "mapping", "repair", "archive", "manifest", "timeout", "worker_oversized",
                                   "repair_timeout", "repair_oversized", "role", "database",
                                   "uncertain", "response", "function", "final_mapping", "revision", "noop"])
def test_readbacks_failure_and_noop_are_explicit_without_infrastructure_changes(monkeypatch, tmp_path, fault):
    fake = DispatchAWS(fault)
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "4")
    args = arguments(tmp_path)
    if fault == "role":
        args[args.index("--role-arn") + 1] = f"arn:aws:iam::{ACCOUNT}:role/foreign"
    result = dispatch.main(args)
    assert result == (0 if fault in {None, "noop"} else 1)
    receipt = json.loads((tmp_path / "inspection.json").read_text())
    invoked = fault in {None, "uncertain", "response", "function", "final_mapping", "revision", "noop"}
    assert receipt["invocation_requested"] is invoked and len(fake.selected_calls) == int(invoked)
    assert receipt["native_acceptance"] == receipt["release_qualification"] == "not_evaluated"
    assert os.environ["AWS_MAX_ATTEMPTS"] == "4"
    assert (tmp_path / "inspection.json").stat().st_mode & 0o077 == 0
    if fault == "noop":
        assert receipt["result"] == "noop" and receipt["response"]["worker_returned"] is None
    infrastructure_unchanged(fake)


def test_ready_inspection_selects_one_exact_transition_on_the_same_release(monkeypatch, tmp_path):
    fake = DispatchAWS()
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    args = arguments(tmp_path)
    assert dispatch.main(args) == 0
    args[args.index("--request")] = "--inspection"
    args[args.index("--inspection") + 1] = str(tmp_path / "inspection.json")
    args[args.index("--receipt") + 1] = str(tmp_path / "dispatch.json")
    assert dispatch.main(args) == 0
    request = fake.selected_calls[-1][REQUEST_KEY]
    assert request["action"] == "dispatch"
    assert request["work"] == {"work_id": "work-example", "generation": 1, "fence": 0}
    receipt = json.loads((tmp_path / "dispatch.json").read_text())
    assert receipt["result"] == "worker_completed"
    assert receipt["response"]["worker_returned"] is True
    infrastructure_unchanged(fake)
    args[args.index("--manifest-version") + 1] = "different-version"
    args[args.index("--receipt") + 1] = str(tmp_path / "changed.json")
    assert dispatch.main(args) == 1 and len(fake.selected_calls) == 2


@pytest.mark.parametrize("fault", ["uncertain", "crash", "worker_incomplete"])
def test_effecting_invocation_is_not_retried_and_original_receipt_survives(monkeypatch, tmp_path, fault):
    fake = DispatchAWS()
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    args = arguments(tmp_path)
    assert dispatch.main(args) == 0
    args[args.index("--request")] = "--inspection"
    args[args.index("--inspection") + 1] = str(tmp_path / "inspection.json")
    args[args.index("--receipt") + 1] = str(tmp_path / "dispatch.json")
    fake.fault = fault
    if fault == "crash":
        with pytest.raises(KeyboardInterrupt):
            dispatch.main(args)
    else:
        assert dispatch.main(args) == 1
    receipt_path = tmp_path / "dispatch.json"
    retained = receipt_path.read_bytes()
    assert json.loads(retained)["invocation_requested"] is True
    with pytest.raises(SystemExit):
        dispatch.main(args)
    assert receipt_path.read_bytes() == retained and len(fake.selected_calls) == 2
    infrastructure_unchanged(fake)


def test_public_input_is_rejected_before_any_cloud_calls(monkeypatch, tmp_path):
    fake = DispatchAWS()
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    args = arguments(tmp_path)
    (tmp_path / "request.json").chmod(0o644)
    assert dispatch.main(args) == 1 and fake.calls == []
