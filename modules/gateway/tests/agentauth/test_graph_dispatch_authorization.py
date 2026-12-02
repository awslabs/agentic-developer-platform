"""Refuse monitor-only callers before SQL, provider reads or child reservation."""

from unittest.mock import Mock

import pytest

from src.agentauth.graph_dispatch import dispatch_graph
from src.agentauth.policy import PolicyError
from tests.agentauth.test_human_dispatch import child_dispatch as child_dispatch_fixture
from tests.agentauth.test_human_dispatch import store as store_fixture

store = store_fixture
child_dispatch = child_dispatch_fixture


@pytest.mark.parametrize("provider", ["github", "gitlab"])
async def test_monitor_only_dispatch_does_not_read_graph_or_change_durable_state(store, child_dispatch, provider):
    invocation = child_dispatch.invocation
    parent = store._read("TENANT#tenant", f"EXEC#{invocation}")
    parent["provider"] = {"S": provider}
    parent["provider_repository_id"] = {"N": "987"}
    if provider == "gitlab":
        parent["provider_instance"] = {"S": "https://gitlab.example.test"}
        parent.pop("installation_id", None)
    store.client.put_item(TableName=store.table, Item=parent)
    grant = store._read("TENANT#tenant", f"GRANT#{invocation}#1")
    grant["allowed_actions"] = {"SS": ["monitor"]}
    grant["delegable_actions"] = {"SS": ["monitor"]}
    grant.pop("dispatch_personas", None)
    store.client.put_item(TableName=store.table, Item=grant)
    before = store.client.scan(TableName=store.table)["Items"]
    sessions = Mock(side_effect=AssertionError("unauthorized request reached graph/provider processing"))
    body = child_dispatch.body.model_copy(update={"persona": "reviewer"})

    with pytest.raises(PolicyError) as failure:
        await dispatch_graph(
            service=child_dispatch.service,
            session_factory=sessions,
            body=body,
            credential_token=child_dispatch.credential,
            workload_binding="pod-a",
        )

    assert failure.value.status_code == 404
    assert failure.value.detail == "not found"
    sessions.assert_not_called()
    # This covers child execution, claim, intent and dispatch-reservation records.
    assert store.client.scan(TableName=store.table)["Items"] == before
    assert store.client.scan(TableName="events")["Count"] == 0
    assert child_dispatch.sqs.receive_message(QueueUrl=child_dispatch.queue).get("Messages", []) == []
