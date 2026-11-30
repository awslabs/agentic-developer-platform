# ruff: noqa: F811
from types import SimpleNamespace

import pytest

from src.agentauth.task_release_dispatch import reconcile_release_dispatch, reserve_release_dispatch
from src.orchestration.delivery_contract import DeliveryContract
from src.tasks.records import task_ops_partition
from src.tasks.store import TaskStoreError
from tests.agentauth.test_task_release_evidence import Repository, receipt  # noqa: F401


@pytest.fixture
def reservation(receipt):
    repository, identity, task, frozen, observation = receipt
    del repository.rows[(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + observation["source_revision"])]
    identity.tenant = "tenant"
    preflight = {key: value for key, value in observation.items() if key != "observed_run"}
    lease = SimpleNamespace(
        canonical_target_key=observation["physical_identity"]["target_key"],
        held=True,
        owner_org_id="tenant",
        owner_action_id="task:" + identity.task_id,
        owner_generation=identity.generation,
    )
    assert isinstance(repository, Repository)
    return repository, identity, task, frozen, preflight, lease


def test_dispatch_intent_is_fenced_and_prevents_replay(reservation):
    repository, identity, task, frozen, preflight, lease = reservation
    row, created = reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert created is True
    assert row["binding"]["target_key"] == lease.canonical_target_key
    assert row["binding"]["source_revision"] == preflight["source_revision"]
    assert row["binding"]["repair_attempt"] == 0
    assert row["operation_status"] == "unknown"
    assert row["automatic_replay_permitted"] is False
    same, created = reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert same == row and created is False
    assert len(repository.transactions) == 1


def test_lost_ack_reconciles_intent_without_repeating_dispatch(reservation):
    repository, identity, task, frozen, preflight, lease = reservation
    repository.lost_ack = True
    row, created = reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert created is False
    assert row["binding"]["source_revision"] == preflight["source_revision"]
    assert len(repository.transactions) == 1


@pytest.mark.parametrize("change", ["source", "contract", "lease", "owner", "held", "run", "state"])
def test_dispatch_intent_requires_current_workflow_and_lease(reservation, change):
    repository, identity, task, frozen, preflight, lease = reservation
    if change == "source":
        preflight["source_revision"] = "0" * 40
    elif change == "contract":
        preflight["contract_digest"] = DeliveryContract.model_validate(frozen["pipeline"]["release_contract"]).digest[:-1] + "0"
    elif change == "lease":
        lease.canonical_target_key = "v1:" + "0" * 64
    elif change == "owner":
        lease.owner_action_id = "task:other"
    elif change == "held":
        lease.held = False
    elif change == "run":
        preflight["observed_run"] = {"status": "queued"}
    elif change == "state":
        task["state"] = "cancel_requested"
    with pytest.raises(TaskStoreError, match="preflight or target lease"):
        reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert repository.transactions == []


def test_changed_dispatch_revision_is_never_replayed(reservation):
    repository, identity, task, frozen, preflight, lease = reservation
    reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    preflight["dispatch_revision"] = "f" * 40
    with pytest.raises(TaskStoreError, match="intent changed"):
        reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert len(repository.transactions) == 1


def test_repair_dispatch_counts_one_attempt_and_refuses_exhaustion(reservation):
    repository, identity, task, frozen, preflight, lease = reservation
    frozen["configuration"].update(allow_repair=True, max_repair_attempts=1)
    row, created = reserve_release_dispatch(repository, identity, task, frozen, preflight, lease, repair_attempt=1)
    assert created and row["binding"]["repair_attempt"] == 1
    with pytest.raises(TaskStoreError, match="intent changed"):
        reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    with pytest.raises(TaskStoreError, match="preflight or target lease"):
        reserve_release_dispatch(repository, identity, task, frozen, preflight, lease, repair_attempt=2)
    assert len(repository.transactions) == 1


def test_repair_dispatch_refuses_zero_attempt_budget(reservation):
    repository, identity, task, frozen, preflight, lease = reservation
    frozen["configuration"].update(allow_repair=True, max_repair_attempts=0)
    with pytest.raises(TaskStoreError, match="preflight or target lease"):
        reserve_release_dispatch(repository, identity, task, frozen, preflight, lease, repair_attempt=1)
    assert not repository.transactions


def test_unknown_dispatch_requires_observation_not_replay(reservation):
    repository, identity, task, frozen, preflight, lease = reservation
    reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert reconcile_release_dispatch(repository, identity, task, frozen, preflight) == {"status": "unknown", "automatic_replay_permitted": False}
    _, created = reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert not created and len(repository.transactions) == 1


def test_provider_run_reconciles_lost_dispatch_ack_without_replay(reservation, receipt):
    repository, identity, task, frozen, preflight, lease = reservation
    repository.lost_ack = True
    _, created = reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    assert not created
    observation = receipt[4]
    result = reconcile_release_dispatch(repository, identity, task, frozen, observation)
    assert result == {"status": "observed", "run_id": 456, "run_attempt": 1, "automatic_replay_permitted": False}
    assert reconcile_release_dispatch(repository, identity, task, frozen, observation) == result
    assert len(repository.transactions) == 2
    assert not reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)[1]


@pytest.mark.parametrize("change", ["target", "revision", "run", "source", "grant"])
def test_reconciliation_refuses_unbound_or_ambiguous_observation(reservation, receipt, change):
    repository, identity, task, frozen, preflight, lease = reservation
    reserve_release_dispatch(repository, identity, task, frozen, preflight, lease)
    observation = {**receipt[4], "physical_identity": dict(receipt[4]["physical_identity"]), "observed_run": dict(receipt[4]["observed_run"])}
    if change == "target":
        observation["physical_identity"]["target_key"] = "v1:" + "0" * 64
    elif change == "revision":
        observation["dispatch_revision"] = "0" * 40
    elif change == "run":
        observation["observed_run"]["run_id"] = 0
    elif change == "source":
        observation["source_revision"] = "0" * 40
    else:
        task["grant_digest"] = "0" * 64
    if change == "source":
        assert reconcile_release_dispatch(repository, identity, task, frozen, observation) is None
    else:
        with pytest.raises(TaskStoreError, match="reconcil"):
            reconcile_release_dispatch(repository, identity, task, frozen, observation)
    assert len(repository.transactions) == 1
