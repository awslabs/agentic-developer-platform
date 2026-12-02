"""Remote diagnostic details remain private to explicit operation-aware callers."""

import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

CLI = Path(__file__).parents[2] / "cli"
spec = importlib.util.spec_from_file_location("adp_common_error_details", CLI / "adp_common.py")
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


def request_error(monkeypatch, detail, *, reason=None):
    monkeypatch.setattr(common, "crew_binding", lambda: None)
    monkeypatch.setattr(common, "gateway_url", lambda: "https://gateway.example/api")
    client = common.Api()
    payload = {"detail": detail}
    if reason is not None:
        payload["error"] = reason

    def refuse(request, **kwargs):
        raise urllib.error.HTTPError(
            request.full_url,
            409,
            "Conflict",
            {},
            io.BytesIO(json.dumps(payload).encode()),
        )

    monkeypatch.setattr(client.opener, "open", refuse)
    with pytest.raises(common.CliError) as caught:
        client.request("GET", "/example/status", authenticated=False)
    return caught.value


@pytest.mark.parametrize(
    "detail,expected",
    [
        ("Original allocation is already sealed", "Original allocation is already sealed"),
        ({"message": "Original allocation is already sealed"}, "Original allocation is already sealed"),
        ([{"loc": ["body", "workspace_id"], "msg": "Required"}], "workspace_id: Required"),
        (None, None),
        (17, None),
    ],
)
def test_actual_http_error_preserves_supported_detail_without_reclassification(monkeypatch, detail, expected):
    error = request_error(monkeypatch, detail)
    assert error.server_message == expected
    assert (error.code, error.exit_code, error.status_code) == ("http_error", 5, 409)
    assert str(error) == "ADP returned HTTP 409 (http_error). Configuration changed. Read its current status before retrying."


@pytest.mark.parametrize("shape", ["string", "dict", "list"])
def test_server_message_keeps_existing_2000_character_bound(monkeypatch, shape):
    message = "x" * 2500
    detail = message if shape == "string" else {"message": message} if shape == "dict" else [{"msg": message}]
    assert request_error(monkeypatch, detail).server_message == message[:2000]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("shape", ["string", "dict", "list"])
def test_generic_reporting_never_emits_server_detail(monkeypatch, capsys, as_json, shape):
    secret = "PRIVATE_SERVER_DETAIL_CANARY"
    detail = secret if shape == "string" else {"message": secret} if shape == "dict" else [{"msg": secret}]
    error = request_error(monkeypatch, detail, reason="budget_exceeded")
    assert error.server_message == secret
    assert error.code == "budget_exhausted"  # Existing normalization remains unchanged.
    assert common.report_error(error, "example", as_json) == error.exit_code
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert "server_message" not in captured.out + captured.err
    if as_json:
        document = json.loads(captured.out)
        assert document["error"] == {"code": error.code, "message": str(error)}
