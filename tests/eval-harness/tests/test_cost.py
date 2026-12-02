"""#9710 AC-03: reported cost is the real usage-ledger sum for the run's own time window, never recomputed.

GET /me/persona-models/costs looked right but is scoped to AI *persona*
spend, not a principal's own direct model calls -- a live run against
integration-test returned call_count: 0 for every arm. GET /usage/logs is the
general ledger: raw per-call rows, each already priced, filterable by org,
user and an exact time range.
"""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from cost import read_usage_cost, resolve_identity

START = datetime(2026, 11, 8, 7, 0, tzinfo=UTC)
END = datetime(2026, 11, 8, 7, 5, tzinfo=UTC)


class _FakeResponse:
    status = 200

    def __init__(self, body: dict):
        self._body = __import__("json").dumps(body).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _log(cost_usd: float, *, timestamp: str = "2026-11-08T07:01:00Z") -> dict:
    return {
        "id": "x",
        "timestamp": timestamp,
        "org_id": "org",
        "department_id": "d",
        "team_id": "t",
        "user_id": "u",
        "account_type": "human",
        "model": "claude-haiku-4-5",
        "input_tokens": 10,
        "output_tokens": 5,
        "cost_usd": cost_usd,
        "latency_ms": 100,
        "status_code": 200,
        "request_id": "r",
        "bedrock_account_id": "608380991969",
    }


def test_resolve_identity_reads_org_and_user_from_the_token_itself():
    with patch(
        "cost.urllib.request.urlopen",
        return_value=_FakeResponse(
            {"org_id": "eval-regression-integration", "user_id": "d448c448-..."}
        ),
    ) as mocked:
        org_id, user_id = resolve_identity("https://gateway.example.test/api", "tok")
    assert org_id == "eval-regression-integration" and user_id == "d448c448-..."
    assert mocked.call_args[0][0].full_url == "https://gateway.example.test/api/auth/me"


def test_resolve_identity_rejects_a_response_missing_either_field():
    with patch(
        "cost.urllib.request.urlopen", return_value=_FakeResponse({"org_id": "o"})
    ):
        with pytest.raises(ValueError):
            resolve_identity("https://gateway.example.test/api", "tok")


def test_sums_the_real_cost_usd_column_never_a_recomputed_value():
    body = {
        "items": [_log(0.004), _log(0.002)],
        "total": 2,
        "page": 1,
        "page_size": 100,
        "has_more": False,
    }
    with patch(
        "cost.urllib.request.urlopen", return_value=_FakeResponse(body)
    ) as mocked:
        result = read_usage_cost(
            "https://gateway.example.test/api",
            "admin-tok",
            org_id="org",
            user_id="user",
            start=START,
            end=END,
        )
    assert result.amount_usd == pytest.approx(0.006)
    assert result.call_count == 2
    assert result.unpriced_call_count == 0
    request = mocked.call_args[0][0]
    assert request.full_url.startswith("https://gateway.example.test/api/usage/logs?")
    assert "org_id=org" in request.full_url and "user_id=user" in request.full_url
    assert request.headers["Authorization"] == "Bearer admin-tok"


def test_an_empty_window_reports_zero_not_none():
    body = {"items": [], "total": 0, "page": 1, "page_size": 100, "has_more": False}
    with patch("cost.urllib.request.urlopen", return_value=_FakeResponse(body)):
        result = read_usage_cost(
            "https://gateway.example.test/api",
            "admin-tok",
            org_id="org",
            user_id="user",
            start=START,
            end=END,
        )
    assert result.amount_usd == 0.0 and result.call_count == 0


def test_paginates_until_a_page_returns_fewer_rows_than_the_page_size(monkeypatch):
    import cost as cost_module

    monkeypatch.setattr(cost_module, "LOGS_PAGE_SIZE", 2)
    pages = [
        {
            "items": [_log(0.001), _log(0.001)],
            "total": 2,
            "page": 1,
            "page_size": 2,
            "has_more": True,
        },
        {
            "items": [_log(0.001)],
            "total": 1,
            "page": 2,
            "page_size": 2,
            "has_more": False,
        },
    ]
    responses = iter(_FakeResponse(page) for page in pages)
    with patch(
        "cost.urllib.request.urlopen", side_effect=lambda *a, **k: next(responses)
    ) as mocked:
        result = read_usage_cost(
            "https://gateway.example.test/api",
            "admin-tok",
            org_id="org",
            user_id="user",
            start=START,
            end=END,
        )
    assert result.call_count == 3
    assert result.amount_usd == pytest.approx(0.003)
    assert mocked.call_count == 2
    assert "offset=0" in mocked.call_args_list[0][0][0].full_url
    assert "offset=2" in mocked.call_args_list[1][0][0].full_url


def test_rows_outside_the_requested_window_are_excluded_even_if_the_server_returned_them():
    """#9713: the server's own start_date/end_date filter was silently ignored; this must not depend on it."""
    body = {
        "items": [
            _log(0.004, timestamp="2026-11-08T07:01:00Z"),  # inside [START, END)
            _log(
                999.0, timestamp="2026-11-06T04:00:00Z"
            ),  # two days before: unrelated traffic
            _log(
                888.0, timestamp="2026-11-08T07:05:00Z"
            ),  # exactly at end: exclusive upper bound
        ],
        "total": 3,
        "page": 1,
        "page_size": 100,
        "has_more": False,
    }
    with patch("cost.urllib.request.urlopen", return_value=_FakeResponse(body)):
        result = read_usage_cost(
            "https://gateway.example.test/api",
            "admin-tok",
            org_id="org",
            user_id="user",
            start=START,
            end=END,
        )
    assert result.amount_usd == pytest.approx(0.004)
    assert result.call_count == 1


def test_a_naive_timestamp_from_the_server_is_treated_as_utc_not_rejected():
    body = {
        "items": [_log(0.01, timestamp="2026-11-08T07:01:00")],  # no offset
        "total": 1,
        "page": 1,
        "page_size": 100,
        "has_more": False,
    }
    with patch("cost.urllib.request.urlopen", return_value=_FakeResponse(body)):
        result = read_usage_cost(
            "https://gateway.example.test/api",
            "admin-tok",
            org_id="org",
            user_id="user",
            start=START,
            end=END,
        )
    assert result.amount_usd == pytest.approx(0.01) and result.call_count == 1


def test_a_non_200_status_raises_rather_than_reporting_a_silent_zero():
    class _Bad(_FakeResponse):
        status = 500

    with patch("cost.urllib.request.urlopen", return_value=_Bad({})):
        with pytest.raises(ValueError):
            read_usage_cost(
                "https://gateway.example.test/api",
                "admin-tok",
                org_id="org",
                user_id="user",
                start=START,
                end=END,
            )
