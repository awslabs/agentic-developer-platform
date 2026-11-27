"""Owner cancellation preserves sealed optional context and rejects its mutation."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest
from src.agentauth.gitlab_pending_cancellation import GitlabExitedCancellation
from tests.agentauth.test_gitlab_pending_cancellation import BODY, POD
from tests.agentauth.test_gitlab_pending_cancellation import pending as pending_fixture
from tests.agentauth.test_gitlab_pending_cancellation import store as store_fixture

pending = pending_fixture
store = store_fixture

SOURCE = {"provider": "gitlab", "instance": "https://gitlab.example.test", "repository_id": 2, "repository": "group/repo", "issue": 1}
UNAVAILABLE = {"schema_version": 1, "status": "unavailable", "source": SOURCE, "choices": []}
RESOLVED = {**UNAVAILABLE, "status": "resolved", "product": {"id": "product"}, "project": {"id": "project"}}


@pytest.fixture(params=[False, True], ids=["pending", "exited"])
def cancellation(pending, request):
    if not request.param:
        return pending.service
    pending.store.bind(invocation_id="native-run", digest=envelope_digest(pending.envelope), pod=POD, now=datetime.now(UTC))

    def has_exited(*, name, uid):
        assert (name, uid) == (POD.name, POD.uid)
        return True

    return GitlabExitedCancellation(pending.store, "events-test", SimpleNamespace(has_exited=has_exited))


@pytest.mark.parametrize("pending", [None, RESOLVED, UNAVAILABLE], indirect=True, ids=["legacy", "resolved", "unavailable"])
def test_cancellation_preserves_sealed_context_and_replays(pending, cancellation):
    captured = cancellation.capture("tenant", "native-run", "human")
    if "repository_context" in pending.envelope:
        assert json.loads(captured["execution"]["repository_context"]["S"]) == pending.envelope["repository_context"]
    else:
        assert "repository_context" not in captured["execution"]
    receipt = cancellation.cancel(captured, BODY, before_commit=lambda: None)
    after = cancellation.capture("tenant", "native-run", "human")
    assert after["execution"]["status"] == {"S": "cancelled"}
    assert after["execution"].get("repository_context") == captured["execution"].get("repository_context")
    assert after["dispatch"] == captured["dispatch"]
    assert cancellation.cancel(after, BODY, before_commit=lambda: None) == receipt


@pytest.mark.parametrize("pending,change", [(None, "add"), (RESOLVED, "replace"), (RESOLVED, "remove")], indirect=["pending"])
@pytest.mark.parametrize("timing", ["before_capture", "before_commit"])
def test_context_mutation_cannot_be_retired(pending, cancellation, change, timing):
    captured = cancellation.capture("tenant", "native-run", "human")

    def mutate():
        execution = deepcopy(captured["execution"])
        if change == "remove":
            del execution["repository_context"]
        else:
            execution["repository_context"] = {"S": json.dumps(UNAVAILABLE)}
        pending.store.client.put_item(TableName=pending.store.table, Item=execution)

    with pytest.raises(BootstrapRefusedError):
        if timing == "before_capture":
            mutate()
            cancellation.capture("tenant", "native-run", "human")
        else:
            cancellation.cancel(captured, BODY, before_commit=mutate)
    execution = pending.store._read("TENANT#tenant", "EXEC#native-run")
    assert execution["status"] == captured["execution"]["status"]
    assert "abort_command_id" not in execution
    event = pending.store.client.get_item(TableName="events-test", Key={key: captured["event"][key] for key in ("event_id", "arrived_at")})["Item"]
    assert event == captured["event"]
