# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Initial pod publication may lag the process; queue custody must wait."""

import json
from unittest.mock import Mock

import pytest

from src.agentauth.bootstrap import envelope_digest
from src.agentauth.workload import WorkloadUnavailableError
from src.internal import domain_operation_routes as routes
from tests.internal.test_paid_domain_operation_postgres import DIGEST, kubernetes, paid, pg_server, pg_url, store  # noqa: F401


async def dispatch(paid):
    result = await paid.post("/dispatch", paid.body, role="producer")
    assert result.status_code == 200, result.text
    return result.json()["invocation_id"]


def unassigned(paid):
    assert paid.store._read("PODTASK#pod-a", "DELIVERY") is None
    assert paid.store._read("POD#pod-a", "BINDING") is None
    attributes = paid.sqs.get_queue_attributes(QueueUrl=paid.queue, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]
    assert attributes["ApproximateNumberOfMessages"] == "1"


async def test_initial_pending_pod_waits_for_full_verification_before_assignment(paid, monkeypatch):
    invocation = await dispatch(paid)
    state, seen = paid.kubernetes[1], paid.kubernetes[3]
    state.update(phase="Pending", digest="")
    sleeps = []

    async def published(delay):
        unassigned(paid)
        sleeps.append(delay)
        state.update(phase="Running", digest=DIGEST)

    monkeypatch.setattr(routes, "sleep", published)
    response = await paid.post("/task/acquire")
    assert response.status_code == 200, response.text
    assert json.loads(response.json()["body"])["message_id"] == invocation
    assert sleeps == [0.5]
    assert len([request for request in seen if request.method == "POST"]) == 3
    assert paid.store._read("POD#pod-a", "BINDING") is None
    async with paid.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operation_leases") == 0


@pytest.mark.parametrize("fault", ["pending", "failed", "image", "uid", "audience", "deleted", "command", "authority-flag"])
async def test_initial_rechecks_never_accept_an_unverified_workload(paid, monkeypatch, fault):
    await dispatch(paid)
    state = paid.kubernetes[1]
    if fault in {"pending", "failed"}:
        state["phase"] = fault.title()
    elif fault == "image":
        state["digest"] = "sha256:" + "f" * 64
    elif fault == "uid":
        state["uid"] = "replacement-pod"
    elif fault == "audience":
        state["audiences"] = ["other-audience"]
    elif fault == "deleted":
        state["deleted"] = True
    else:
        worker = {"name": "agent-worker", "env": [{"name": "ADP_AGENT_AUTHORITY_ENABLED", "value": "true"}]}
        if fault == "command":
            worker["command"] = ["sh"]
        else:
            worker["env"] = []
        state["spec"] = {"containers": [worker]}
    sleeps = []

    async def unchanged(delay):
        unassigned(paid)
        sleeps.append(delay)

    monkeypatch.setattr(routes, "sleep", unchanged)
    response = await paid.post("/task/acquire")
    assert response.status_code == 403
    assert sleeps == [0.5, 0.5]
    assert len([request for request in paid.kubernetes[3] if request.method == "POST"]) == 3
    unassigned(paid)


async def test_unavailable_workload_service_is_not_retried(paid, monkeypatch):
    await dispatch(paid)
    verify = Mock(side_effect=WorkloadUnavailableError("unavailable"))
    monkeypatch.setattr(paid.runtime.workloads, "verify", verify)
    sleep = Mock(side_effect=AssertionError("dependency failures must not retry"))
    monkeypatch.setattr(routes, "sleep", sleep)
    assert (await paid.post("/task/acquire")).status_code == 403
    verify.assert_called_once_with("pod-token")
    sleep.assert_not_called()
    unassigned(paid)


async def test_bootstrap_verification_after_assignment_is_not_retried(paid, monkeypatch):
    invocation = await dispatch(paid)
    response = await paid.post("/task/acquire")
    assert response.status_code == 200
    envelope = json.loads(response.json()["body"])
    paid.kubernetes[1]["phase"] = "Pending"
    sleep = Mock(side_effect=AssertionError("assigned work must not retry"))
    monkeypatch.setattr(routes, "sleep", sleep)
    result = await paid.post("/bootstrap", {"invocation_id": invocation, "envelope_digest": envelope_digest(envelope)})
    assert result.status_code == 403
    sleep.assert_not_called()
    assert paid.store._read("PODTASK#pod-a", "DELIVERY") is not None
    assert paid.store._read("POD#pod-a", "BINDING") is None
