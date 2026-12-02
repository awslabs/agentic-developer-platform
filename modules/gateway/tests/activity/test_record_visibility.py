"""Shared-table ledger and Dev Box sessions never crowd normal Agent Activity."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import boto3
import pytest
from moto import mock_aws

from src.activity.records import activity_record, invocation_record, invocation_topic
from src.activity.service import ActivityService, _decode_cursor
from src.activity.stats_service import StatsService

_PAST = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def row(event_id="run", **fields):
    return {
        "event_id": event_id,
        "arrived_at": _PAST,
        "user_id": "owner",
        "root_human_id": "owner",
        "tenant_id": "tenant",
        "correlation_id": "chain",
        "status": "complete",
        **fields,
    }


@pytest.mark.parametrize("prefix", ["crew-model#", "crew-lease#", "crew-owner#"])
def test_internal_namespaces_are_not_invocations_even_with_titles(prefix):
    item = row(prefix + "run", topic="Looks like a run", channel="github")
    assert not invocation_record(item)
    assert not activity_record(item)


@pytest.mark.parametrize("timestamp", [None, "crew", "53ce19cf-773a-4d0c-a329-7af3d0d86835", "2026-02-30T12:00:00Z", "2026-10-01", 123])
def test_non_invocation_sort_keys_are_rejected(timestamp):
    assert not invocation_record(row(arrived_at=timestamp))


@pytest.mark.parametrize(
    "timestamp", ["2026-10-01T12:00:00Z", "2026-10-01T12:00:00.123456+00:00", "2026-10-01T12:00:00-04:00", "2026-10-01T12:00:00"]
)
def test_sparse_legacy_and_titleless_invocations_are_preserved(timestamp):
    item = {"pk": "legacy-run", "arrived_at": timestamp}
    assert invocation_record(item) and activity_record(item)
    assert invocation_topic(item) is None
    assert not invocation_record({"arrived_at": timestamp})


def test_devbox_visibility_is_exact_and_does_not_invent_an_sdk_or_topic():
    host = row(kind="crew", target_kind="ec2-instance")
    assert invocation_record(host) and not activity_record(host)
    assert invocation_topic(host) == "Dev Box session"
    assert activity_record(row(kind="agent", target_kind="ec2-instance", channel="gitlab"))
    eks = row(kind="crew", target_kind="eks-pod")
    assert activity_record(eks)
    assert invocation_topic(eks) == "Crew session"
    assert invocation_topic({**eks, "topic": "Fix checkout"}) == "Fix checkout"
    assert invocation_topic(row(channel="github")) is None


@pytest.fixture(scope="module")
def ledger_store():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        indexes = {"tenant-index": "tenant_id", "user-index": "user_id", "root-human-index": "root_human_id", "correlation-index": "correlation_id"}
        table = ddb.create_table(
            TableName="activity-ledger-regression",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in ["event_id", "arrived_at", *indexes.values()]],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": index,
                    "KeySchema": [{"AttributeName": key, "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
                for index, key in indexes.items()
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        ordinary = [
            row("github", channel="github"),
            row("gitlab", channel="gitlab", topic="Fix checkout"),
            row("eks", kind="crew", target_kind="eks-pod"),
            row("tool#browser", channel="tool", status="tool_authorized", topic="browser"),
            row("gitlab-on-ec2", kind="agent", target_kind="ec2-instance", channel="gitlab"),
        ]
        internal = row("crew-model#forged-title", channel="github", topic="Accounting receipt", status="failed")
        host = row("devbox", kind="crew", target_kind="ec2-instance", status="active")
        nontriggering = row("echo", channel="github", status="no_op")
        with table.batch_writer() as batch:
            for i in range(2000):
                # UUID-shaped receipt keys sort above every actual timestamp.
                batch.put_item(Item=row(f"crew-model#{i}", arrived_at=f"a0000000-0000-4000-8000-{i:012d}", status="confirmed"))
            for item in [*ordinary, internal, host, nontriggering]:
                batch.put_item(Item=item)
        yield ddb, table, ordinary, internal, host, nontriggering


def test_thousands_of_receipts_cannot_hide_real_first_page_or_inflate_counts(ledger_store):
    ddb, table, ordinary, internal, host, _ = ledger_store
    activity = ActivityService(table_name=table.name, dynamodb_resource=ddb)
    query = Mock(wraps=table.query)
    activity._table = Mock(query=query)
    expected = {item["event_id"] for item in ordinary}

    response = activity.query_by_tenant("tenant", page_size=30)
    assert {item.invocation_id for item in response.items} == expected
    assert response.count == len(expected) and response.last_key is None
    assert query.call_count == 1  # UUID rows are outside the key range, not 2,000 filtered reads.
    assert next(item for item in response.items if item.invocation_id == "github").topic is None
    assert next(item for item in response.items if item.invocation_id == "eks").topic == "Crew session"

    personal = activity.query_by_user("owner", tenant_id="tenant")
    assert {item.invocation_id for item in personal.items} == expected
    stats = StatsService(table_name=table.name, dynamodb_resource=ddb)
    tenant_stats = stats.get_stats_by_tenant("tenant", days=7)
    personal_stats = stats.get_stats_by_user("owner", tenant_id="tenant", days=7)
    assert sum(day.total for day in tenant_stats.daily) == len(expected)
    assert sum(day.total for day in personal_stats.daily) == len(expected)

    # Read filtering never deletes, renames or rewrites accounting/native rows.
    for item in (internal, host):
        key = {k: item[k] for k in ("event_id", "arrived_at")}
        assert table.get_item(Key=key)["Item"] == item
    assert table.item_count == 2008


def test_filters_dates_and_cursor_preserve_only_real_activity(ledger_store):
    ddb, table, ordinary, _, _, _ = ledger_store
    service = ActivityService(table_name=table.name, dynamodb_resource=ddb)
    expected = {item["event_id"] for item in ordinary}
    seen, cursor = [], None
    for _ in range(10):
        response = service.query_by_tenant("tenant", page_size=2, last_key=cursor)
        seen.extend(item.invocation_id for item in response.items)
        cursor = response.last_key
        if cursor is None:
            break
    assert set(seen) == expected and len(seen) == len(expected)
    assert cursor is None
    inclusive = service.query_by_tenant("tenant", include_non_triggering=True)
    assert {item.invocation_id for item in inclusive.items} == expected | {"echo"}
    assert [item.invocation_id for item in service.query_by_tenant("tenant", status="no_op").items] == ["echo"]
    assert service.query_by_tenant("tenant", status="confirmed").items == []
    assert service.query_by_tenant("tenant", status="active").items == []
    assert service.query_by_tenant("tenant", until="2000-01-01T00:00:00Z").items == []
    assert len(service.query_by_tenant("tenant", since=ordinary[0]["arrived_at"], until=ordinary[0]["arrived_at"]).items) == len(expected)


def test_chains_and_detail_separate_visibility_from_devbox_identity(ledger_store):
    ddb, table, ordinary, internal, _, _ = ledger_store
    service = ActivityService(table_name=table.name, dynamodb_resource=ddb)
    chain = service.get_chain("chain", tenant_id="tenant")
    assert {item.invocation_id for item in chain.items} == {item["event_id"] for item in ordinary}
    assert chain.total_count == len(ordinary)
    assert service.get_invocation(internal["event_id"], tenant_id="tenant") is None
    assert service.get_chain_member(internal["event_id"], tenant_id="tenant", correlation_id="chain") is None
    host = service.get_invocation("devbox", tenant_id="tenant", user_id="owner")
    assert host and host.invocation_id == "devbox" and host.topic == "Dev Box session"
    assert service.get_chain_member("devbox", tenant_id="tenant", correlation_id="chain") is not None
    assert service.get_invocation("devbox", tenant_id="tenant", activity_only=True) is None
    assert service.get_invocation("devbox", tenant_id="elsewhere") is None
    assert service.get_invocation("devbox", user_id="other") is None


def test_filtered_pages_do_not_consume_result_budget_or_replace_cursor(mock_dynamodb_resource, mock_dynamodb_table):
    first_key = {"event_id": "crew-model#1", "arrived_at": "receipt-1"}
    final_key = {"event_id": "visible", "arrived_at": row()["arrived_at"]}
    mock_dynamodb_table.query.side_effect = [
        {"Items": [row("crew-model#1")], "LastEvaluatedKey": first_key},
        {"Items": [row("devbox", kind="crew", target_kind="ec2-instance")], "LastEvaluatedKey": first_key},
        {"Items": [row("visible")], "LastEvaluatedKey": final_key},
    ]
    service = ActivityService(table_name="test", dynamodb_resource=mock_dynamodb_resource)
    response = service.query_by_tenant("tenant", page_size=1)
    assert [item.invocation_id for item in response.items] == ["visible"]
    assert response.count == 1 and _decode_cursor(response.last_key) == final_key
    assert mock_dynamodb_table.query.call_count == 3
    assert mock_dynamodb_table.query.call_args_list[1].kwargs["ExclusiveStartKey"] == first_key


@pytest.mark.parametrize("reader", ["list", "stats", "chain", "descendants", "backfill"])
def test_all_internal_pages_are_bounded(reader, mock_dynamodb_resource, mock_dynamodb_table):
    mock_dynamodb_table.query.return_value = {"Items": [row("crew-model#1")], "ScannedCount": 1, "LastEvaluatedKey": {"event_id": "next"}}
    service = ActivityService(table_name="test", dynamodb_resource=mock_dynamodb_resource)
    if reader == "list":
        response = service.query_by_tenant("tenant", page_size=1)
        assert response.items == [] and response.count == 0 and response.last_key
    elif reader == "stats":
        stats = StatsService(table_name="test", dynamodb_resource=mock_dynamodb_resource).get_stats_by_tenant("tenant", days=7)
        assert sum(day.total for day in stats.daily) == 0
    elif reader == "chain":
        response = service.get_chain("chain", tenant_id="tenant")
        assert response.items == [] and response.depth_capped
    elif reader == "descendants":
        assert service._fetch_chain_descendants("chain", "root", tenant_id="tenant") == []
    else:
        assert service._backfill_chain_root("chain", tenant_id="tenant") is None
    assert mock_dynamodb_table.query.call_count == 20


@pytest.mark.parametrize("reader", ["chain", "descendants", "backfill"])
def test_chain_readers_follow_empty_filtered_pages_to_visible_runs(reader, mock_dynamodb_resource, mock_dynamodb_table):
    mock_dynamodb_table.query.side_effect = [
        {"Items": [row("crew-model#1"), row("devbox", kind="crew", target_kind="ec2-instance")], "LastEvaluatedKey": {"event_id": "next"}},
        {"Items": [row("visible")]},
    ]
    service = ActivityService(table_name="test", dynamodb_resource=mock_dynamodb_resource)
    if reader == "chain":
        found = service.get_chain("chain", tenant_id="tenant", depth_cap=1).items
    elif reader == "descendants":
        found = service._fetch_chain_descendants("chain", "root", tenant_id="tenant", depth_cap=1)
    else:
        found = [service._backfill_chain_root("chain", tenant_id="tenant")]
    assert [item.invocation_id for item in found] == ["visible"]
    assert mock_dynamodb_table.query.call_count == 2
