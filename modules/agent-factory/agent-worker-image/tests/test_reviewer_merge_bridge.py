import json
import sys
from unittest.mock import Mock

import pytest

from lib import reviewer_merge, run_report, status_gateway_client


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("refused", [False, True])
def test_merge_bridge_uses_bound_transport_and_keeps_credentials_private(monkeypatch, capsys, tmp_path, shared, refused):
    monkeypatch.setattr(sys, "argv", ["reviewer_merge", "a" * 40, "squash", "b" * 40])
    monkeypatch.setattr(run_report, "_assignment", None)
    receipt = {"contract_version": 1, "head_sha": "a" * 40, "merged": True, "merge_sha": "c" * 40}
    call = Mock(return_value=receipt)
    if shared:
        credential = tmp_path / "credential"
        credential.write_text("private-fixture")
        monkeypatch.setenv("ADP_RUN_REPORT_CREDENTIAL_FILE", str(credential))
        monkeypatch.setenv("ADP_MESSAGE_ID", "reviewer")
        monkeypatch.setenv("ADP_ORCHESTRATION_ATTEMPT", "1")
        monkeypatch.setattr(run_report, "request", call)
        if refused:
            call.side_effect = run_report.RunReportError("policy_expired", retryable=False)
    else:
        monkeypatch.delenv("ADP_RUN_REPORT_CREDENTIAL_FILE", raising=False)
        monkeypatch.setattr(status_gateway_client, "_post_bytes", call)
        if refused:
            call.side_effect = status_gateway_client.StatusGatewayError("private body", code="policy_expired", retryable=False)
    reviewer_merge.main()
    value = json.loads(capsys.readouterr().out)
    assert value == ({"error": "policy_expired", "retryable": False} if refused else receipt)
    args = call.call_args.args
    assert args[0] == "/review-merge"
    assert (args[1] if shared else json.loads(args[1])) == {"head_sha": "a" * 40, "method": "squash", "base_sha": "b" * 40}


@pytest.mark.parametrize("code,retryable", [("review_merge_not_assigned", False), ("review_merge_unavailable", True), ("review_merge_requirements_changed", True)])
def test_merge_refusals_keep_safe_retry_disposition(code, retryable):
    from lib.reviewer_errors import review_refusal
    response = Mock(status_code=503 if retryable else 409)
    response.raw.read.return_value = json.dumps({"detail": code}).encode()
    assert review_refusal(response, "/review-merge", "fallback") == (code, retryable)
