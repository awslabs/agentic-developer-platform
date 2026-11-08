from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from moto import mock_aws

from src.activity import tool_routes
from src.activity.service import _decode_cursor, _encode_cursor
from src.activity.tool_calls import ToolActivityPage, ToolActivityService
from src.admin.config import Permission
from src.auth.dependencies import get_current_user
from src.shared.database import get_db

DAY = date(2026, 11, 8)


@pytest.fixture
def service():
    with mock_aws():
        db = boto3.resource("dynamodb", region_name="us-east-1")
        db.create_table(
            TableName="tool-history",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"} for name in ["event_id", "arrived_at", "user_id", "tenant_id"]],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": f"{name}-index",
                    "Projection": {"ProjectionType": "ALL"},
                    "KeySchema": [{"AttributeName": f"{name}_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
                }
                for name in ["user", "tenant"]
            ],
        )
        yield ToolActivityService(table_name="tool-history", dynamodb_resource=db)


def insert(service, id, **changes):
    item = dict(
        event_id=id,
        arrived_at=f"{DAY}T12:00:00Z",
        user_id="owner",
        tenant_id="org",
        channel="tool",
        status="tool_authorized",
        tool_name="websearch___answer",
        run_id="run-one",
    )
    item.update(changes)
    service._table.put_item(Item=item)


def query(service, **changes):
    return service.query_tool_calls(**dict(tenant_id="org", user_id="owner", since=DAY, until=DAY) | changes)


def test_private_history_projects_safe_fields_and_distinguishes_outcomes(service):
    insert(service, "authorized", arguments={"password": "private"}, result={"secret": "private"}, error_message="sensitive provider error")
    insert(
        service, "success", result_status="confirmed", estimated_cost_usd=Decimal(".01"), settled_cost_usd=Decimal("0"), accounting_status="settled"
    )
    insert(service, "failed", result_status="failed")
    insert(service, "unknown", result_status="unknown")
    insert(service, "future", result_status="new_state")
    insert(service, "future-status", status="new_status", estimated_cost_usd="1E1000")
    insert(service, "denied", status="tool_denied", denial_code="personal_preference")
    insert(service, "foreign-owner", user_id="someone-else")
    insert(service, "foreign-org", tenant_id="other-org")
    rows = {row.id: row for row in query(service).items}
    assert {key: row.outcome for key, row in rows.items()} == {
        "authorized": "authorized",
        "success": "succeeded",
        "failed": "failed",
        "unknown": "unknown",
        "future": "unknown",
        "future-status": "unknown",
        "denied": "denied",
    }
    assert rows["success"].settled_cost_usd == 0
    assert rows["authorized"].settled_cost_usd is None
    assert "private" not in query(service).model_dump_json()
    assert "sensitive" not in query(service).model_dump_json()
    assert all(row.tool == "websearch.answer" for row in rows.values())
    assert rows["future-status"].estimated_cost_usd is None
    assert len(query(service, user_id=None).items) == 8


def test_missing_and_unrecognized_sources_are_not_guessed_from_run_ids(service):
    for origin in ["user_client", "dev_box", "adp_agent"]:
        insert(service, origin, origin=origin)
    insert(service, "legacy", run_id="looks-like-a-dev-box-run")
    insert(service, "unexpected", origin={"private": "unrecognized metadata"})
    rows = {row.id: row for row in query(service).items}
    assert {name: row.origin for name, row in rows.items()} == {
        "user_client": "user_client",
        "dev_box": "dev_box",
        "adp_agent": "adp_agent",
        "legacy": None,
        "unexpected": None,
    }
    assert "unrecognized metadata" not in query(service).model_dump_json()


def test_original_source_survives_outcome_recovery_and_denial_storage(service):
    today = datetime.now(UTC).date()
    service.record_tool_call(
        receipt_id="source-receipt",
        tenant_id="org",
        user_id="owner",
        team_id="team",
        run_id=None,
        tool="websearch___answer",
        request_id="source-request",
        estimated_cost_usd=Decimal(".01"),
        origin="dev_box",
    )
    service.record_tool_outcome(
        receipt_id="source-receipt",
        tenant_id="org",
        user_id="owner",
        team_id="team",
        run_id=None,
        tool="websearch___answer",
        request_id="source-request",
        execution_id="execution-one",
        result_status="confirmed",
    )
    service.record_tool_denial(
        tenant_id="org",
        user_id="owner",
        team_id="team",
        run_id=None,
        tool="websearch___answer",
        request_id="denied-request",
        denial_code="personal_preference",
        origin="user_client",
    )
    rows = query(service, since=today, until=today).items
    assert {(row.outcome, row.origin) for row in rows} == {("succeeded", "dev_box"), ("denied", "user_client")}


@pytest.mark.parametrize("outcome", ["authorized", "succeeded", "failed", "unknown", "denied"])
def test_filters_apply_to_all_history_not_only_the_first_page(service, outcome):
    for i, (status, result) in enumerate(
        [
            ("tool_authorized", None),
            ("tool_authorized", "confirmed"),
            ("tool_authorized", "failed"),
            ("tool_authorized", "unknown"),
            ("tool_denied", None),
        ]
    ):
        insert(service, str(i), status=status, **({"result_status": result} if result else {}))
    insert(service, "other-run", run_id="run-other", result_status="confirmed")
    insert(service, "other-tool", tool_name="browser___start", result_status="confirmed")
    page = query(service, outcome=outcome, tool="websearch.answer", run_id="run-one")
    assert len(page.items) == 1 and page.items[0].outcome == outcome


def test_bounded_empty_pages_keep_cursor_and_do_not_omit_later_matches(service):
    for i in range(8):
        insert(service, f"noise-{i}", channel="github", arrived_at=f"{DAY}T13:00:0{i}Z")
    insert(service, "wanted")
    first = query(service, page_size=1)
    assert not first.items and first.last_key
    second = query(service, page_size=1, last_key=first.last_key)
    assert [item.id for item in second.items] == ["wanted"]
    assert second.last_key is None
    for changes in [{"user_id": "someone-else"}, {"tenant_id": "other-org"}, {"outcome": "failed"}, {"run_id": "different"}]:
        with pytest.raises(ValueError):
            query(service, last_key=first.last_key, **changes)
    edited = _decode_cursor(first.last_key)
    edited["key"]["user_id"] = "someone-else"
    with pytest.raises(ValueError):
        query(service, last_key=_encode_cursor(edited))


def test_date_range_includes_the_whole_last_second_and_excludes_adjacent_days(service):
    for index, timestamp in enumerate(["00:00:00.000Z", "23:59:59Z", "23:59:59.999Z", "23:59:59.999999Z"]):
        insert(service, str(index), arrived_at=f"{DAY}T{timestamp}")
    insert(service, "previous-day", arrived_at="2026-11-07T23:59:59.999Z")
    insert(service, "next-day", arrived_at="2026-11-09T00:00:00.000Z")
    assert {row.id for row in query(service).items} == {"0", "1", "2", "3"}


def test_store_failure_is_not_an_empty_history(service):
    service._table.delete()
    with pytest.raises(ClientError):
        query(service)


def test_denied_calls_do_not_inflate_agent_run_statistics(service):
    from datetime import UTC, datetime

    from src.activity.stats_service import StatsService

    timestamp = datetime.now(UTC).isoformat()
    insert(service, "denied", status="tool_denied", arrived_at=timestamp)
    insert(service, "agent-run", status="complete", channel="github", arrived_at=timestamp)
    stats = StatsService(table_name="tool-history", dynamodb_resource=service._dynamodb)
    records = stats._fetch_items(index_name="user-index", partition_key_name="user_id", partition_key_value="owner", days=7, tenant_id="org")
    assert [item["event_id"] for item in records] == ["agent-run"]


def test_denial_record_contains_only_verified_identity_and_safe_reason(service):
    service.record_tool_denial(
        tenant_id="org",
        user_id="owner",
        team_id="team",
        run_id="run-one",
        tool="websearch___answer",
        request_id="request-one",
        denial_code="secret arbitrary exception",
    )
    item = service._table.scan()["Items"][0]
    assert item["denial_code"] == "access_refused"
    assert item["status"] == "tool_denied"
    assert set(item) == {
        "event_id",
        "arrived_at",
        "channel",
        "status",
        "tenant_id",
        "user_id",
        "team_id",
        "tool_name",
        "denial_code",
        "run_id",
        "request_id",
    }


@pytest.fixture
def api(monkeypatch, regular_user):
    app = FastAPI()
    app.include_router(tool_routes.router)
    app.dependency_overrides[get_current_user] = lambda: regular_user
    app.dependency_overrides[get_db] = lambda: object()
    service = Mock()
    service.query_tool_calls.return_value = ToolActivityPage(tenant_id=regular_user.org_id, scope="mine", items=[])
    app.dependency_overrides[tool_routes.tool_activity_service] = lambda: service
    canonical = AsyncMock(return_value="canonical-owner")
    monkeypatch.setattr(tool_routes, "resolve_canonical_user_id", canonical)
    permission = AsyncMock()
    monkeypatch.setattr(tool_routes, "AccessControl", lambda db: Mock(check_permission=permission))
    return TestClient(app), service, permission, regular_user


def test_user_and_org_api_cannot_be_widened_by_query_parameters(api):
    client, service, permission, user = api
    assert client.get("/me/tool-calls?user_id=other&tenant_id=other&since=2026-11-08&until=2026-11-08").status_code == 200
    assert service.query_tool_calls.call_args.kwargs["user_id"] == "canonical-owner"
    assert service.query_tool_calls.call_args.kwargs["tenant_id"] == user.org_id
    permission.assert_not_awaited()
    assert client.get("/admin/tool-calls?tenant_id=other").status_code == 200
    permission.assert_awaited_once_with(user, Permission.ACTIVITY_READ_ALL, target_org_id=user.org_id)
    assert service.query_tool_calls.call_args.kwargs["tenant_id"] == user.org_id
    assert service.query_tool_calls.call_args.kwargs["user_id"] is None
    permission.side_effect = HTTPException(403, "not permitted")
    service.reset_mock()
    assert client.get("/admin/tool-calls").status_code == 403
    service.query_tool_calls.assert_not_called()


def test_api_errors_and_validation(api):
    client, service, _, _ = api
    for path in ["?outcome=invalid", "?page_size=0", "?tool=invalid", "?since=not-a-date"]:
        assert client.get("/me/tool-calls" + path).status_code == 422
    assert client.get("/me/tool-calls?since=2026-11-09&until=2026-11-08").status_code == 400
    service.query_tool_calls.side_effect = ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "private"}}, "Query")
    response = client.get("/me/tool-calls")
    assert response.status_code == 503 and "private" not in response.text
