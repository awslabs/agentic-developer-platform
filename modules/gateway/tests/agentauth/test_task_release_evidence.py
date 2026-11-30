from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from src.agentauth.task_release_evidence import retain_failure_evidence, retain_workflow_evidence
from src.orchestration.delivery_contract import DeliveryContract
from src.tasks.records import task_ops_partition
from src.tasks.store import TaskStoreError, _deserialize
from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT, SOURCE_SHA

TASK_ID = "tsk_00000000-0000-4000-8000-000000000001"
ATTEMPT = "00000000-0000-4000-8000-000000000002"


class Repository:
    table_name = "task-records"

    def __init__(self):
        self.rows = {}
        self._client = self
        self.transactions = []
        self.lost_ack = False

    def _get(self, partition, sort_key):
        return self.rows.get((partition, sort_key))

    def _clock(self):
        return datetime.now(UTC)

    def _authority_condition_checks(self, **kwargs):
        assert kwargs["runtime_attempt_id"] == ATTEMPT
        return [{"ConditionCheck": {"TableName": "authority", "Key": {"pk": {"S": "tenant"}}}}]

    def transact_write_items(self, **kwargs):
        transaction = kwargs["TransactItems"]
        self.transactions.append(transaction)
        row = _deserialize(transaction[0]["Put"]["Item"])
        assert transaction[1]["ConditionCheck"]["ExpressionAttributeNames"]["#state"] == "state"
        assert transaction[2]["ConditionCheck"]["TableName"] == "authority"
        key = row["event_id"], row["arrived_at"]
        assert key not in self.rows
        self.rows[key] = row
        if self.lost_ack:
            raise ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "lost acknowledgment"}}, "TransactWriteItems")


@pytest.fixture
def receipt():
    repository = Repository()
    identity = SimpleNamespace(task_id=TASK_ID, invocation_id="invocation", generation=1, runtime_attempt_id=ATTEMPT)
    task = {
        "scope": {"tenant": "tenant", "canonical_principal": "human:owner"},
        "state": "running",
        "version": 3,
        "grant_digest": "a" * 64,
    }
    frozen = {
        "pipeline": {"workflow_id": "release.yml", "release_contract": RELEASE_CONTRACT},
        "configuration": {
            "sources": [{"record_type": "repository_commit", "record_id": "123", "record_revision": SOURCE_SHA}],
            "critical_suites": [{"record_id": "integration"}],
        },
    }
    observation = {
        "physical_identity": {
            "status": "verified",
            "target_key": "v1:" + "f" * 64,
            "verified_at": "2026-11-30T00:00:00Z",
            "account_id": "000000000000",
            "region": "us-east-1",
            "resource_kind": RELEASE_CONTRACT["resource_kind"],
            "resource_id": RELEASE_CONTRACT["resource_id"],
        },
        "repository_id": "123",
        "source_revision": SOURCE_SHA,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_blob": "b" * 40,
        "dispatch_revision": "c" * 40,
        "contract_digest": DeliveryContract.model_validate(RELEASE_CONTRACT).digest,
        "observed_run": {
            "run_id": 456,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "target_binding": "verified",
            "verification": "verified",
            "revision_evidence": {
                "status": "verified",
                "source_revision": SOURCE_SHA,
                "workflow_revision": "c" * 40,
                "artifact_id": 88,
                "archive_sha256": "d" * 64,
            },
            "critical_suite_reports": [{"suite_id": "integration", "status": "verified", "evidence_ref": "github/check/integration"}],
            "delivery_evidence": {
                "status": "workflow_verified",
                "artifact_sha256": "e" * 64,
                "evidence_ref": "github/actions/runs/456/artifacts/89",
                "actual_revision": SOURCE_SHA,
                "account_id": "000000000000",
                "region": "us-east-1",
                "target_resource_kind": RELEASE_CONTRACT["resource_kind"],
                "target_resource_id": RELEASE_CONTRACT["resource_id"],
            },
        },
    }
    repository.rows[(task_ops_partition(TASK_ID), "RELEASE#DISPATCH#" + SOURCE_SHA)] = {
        "binding": {
            "task_id": identity.task_id,
            "invocation_id": identity.invocation_id,
            "grant_digest": task["grant_digest"],
            "source_revision": SOURCE_SHA,
            "workflow_path": observation["workflow_path"],
            "workflow_blob": observation["workflow_blob"],
            "dispatch_revision": observation["dispatch_revision"],
            "contract_digest": observation["contract_digest"],
            "target_key": observation["physical_identity"]["target_key"],
            "repair_attempt": 0,
        },
    }
    return repository, identity, task, frozen, observation


def test_verified_workflow_observation_is_retained_once_with_task_and_grant_fences(receipt):
    repository, identity, task, frozen, observation = receipt
    row = retain_workflow_evidence(repository, identity, task, frozen, observation)
    assert row["binding"]["grant_digest"] == task["grant_digest"]
    assert row["observation"]["physical_identity"]["target_key"] == "v1:" + "f" * 64
    assert row["observation"] == observation
    assert retain_workflow_evidence(repository, identity, task, frozen, observation) == row
    assert len(repository.transactions) == 1
    with pytest.raises(TaskStoreError, match="changed"):
        retain_workflow_evidence(repository, identity, task, frozen, observation | {"observed_run": observation["observed_run"] | {"url": "other"}})


def test_lost_ack_reconciles_existing_receipt_without_repeating_the_write(receipt):
    repository, identity, task, frozen, observation = receipt
    repository.lost_ack = True
    assert retain_workflow_evidence(repository, identity, task, frozen, observation)["observation"] == observation
    assert len(repository.transactions) == 1


@pytest.mark.parametrize("change", ["missing", "revision", "target", "grant", "workflow", "attempt"])
def test_successful_report_requires_this_task_dispatch(receipt, change):
    repository, identity, task, frozen, observation = receipt
    dispatch_key = task_ops_partition(TASK_ID), "RELEASE#DISPATCH#" + SOURCE_SHA
    if change == "missing":
        del repository.rows[dispatch_key]
    else:
        field = {
            "revision": "source_revision",
            "target": "target_key",
            "grant": "grant_digest",
            "workflow": "workflow_blob",
            "attempt": "repair_attempt",
        }[change]
        repository.rows[dispatch_key]["binding"][field] = "other"
    with pytest.raises(TaskStoreError, match="matching Task dispatch"):
        retain_workflow_evidence(repository, identity, task, frozen, observation)
    assert repository.transactions == []


@pytest.mark.parametrize(
    "change",
    [
        lambda result: result.update(source_revision="b" * 40),
        lambda result: result.pop("physical_identity"),
        lambda result: result.update(physical_identity=None),
        lambda result: result["physical_identity"].update(status="unverified"),
        lambda result: result["physical_identity"].update(target_key="invalid"),
        lambda result: result["physical_identity"].update(account_id="999999999999"),
        lambda result: result["physical_identity"].update(resource_id="other"),
        lambda result: result.update(contract_digest="0" * 64),
        lambda result: result["observed_run"]["delivery_evidence"].update(target_resource_id="other"),
        lambda result: result["observed_run"].pop("target_binding"),
        lambda result: result["observed_run"].pop("run_id"),
        lambda result: result["observed_run"]["revision_evidence"].update(artifact_id=0),
        lambda result: result["observed_run"]["delivery_evidence"].update(artifact_sha256="bad"),
        lambda result: result["observed_run"]["critical_suite_reports"].append({"suite_id": "smoke", "status": "verified"}),
    ],
)
def test_unsupported_or_mismatched_observation_is_not_retained(receipt, change):
    repository, identity, task, frozen, observation = receipt
    change(observation)
    with pytest.raises(TaskStoreError):
        retain_workflow_evidence(repository, identity, task, frozen, observation)
    assert repository.transactions == []


def test_missing_or_failed_reports_do_not_write_a_success_receipt(receipt):
    repository, identity, task, frozen, observation = receipt
    observation["observed_run"]["delivery_evidence"]["status"] = "checks_failed"
    assert retain_workflow_evidence(repository, identity, task, frozen, observation) is None
    assert repository.transactions == []


def test_failed_run_diagnostics_are_retained_once_for_the_dispatch(receipt):
    repository, identity, task, frozen, observation = receipt
    observation["observed_run"].update(
        conclusion="failure",
        verification="unverified",
        delivery_evidence={"status": "missing_report"},
        diagnostics={"status": "observed", "excerpt": "##[error] failed", "truncated": False},
    )
    repository.lost_ack = True
    retained = retain_failure_evidence(repository, identity, task, frozen, observation)
    assert retained["binding"] == {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "grant_digest": task["grant_digest"],
        "source_revision": SOURCE_SHA,
    }
    assert retained["diagnostics"]["run_id"] == 456
    assert retain_failure_evidence(repository, identity, task, frozen, observation) == retained
    assert len(repository.transactions) == 1
    assert retain_workflow_evidence(repository, identity, task, frozen, observation) is None


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.update(source_revision="0" * 40),
        lambda value: value["observed_run"].update(run_id=0),
        lambda value: value["physical_identity"].update(target_key="other"),
        lambda value: value.update(contract_digest="0" * 64),
        lambda value: value["observed_run"]["diagnostics"].update(excerpt="a" * 8193),
    ],
)
def test_repair_receipt_refuses_unbound_or_oversized_failure(receipt, change):
    repository, identity, task, frozen, observation = receipt
    observation["observed_run"].update(
        conclusion="failure",
        verification="unverified",
        delivery_evidence={"status": "missing_report"},
        diagnostics={"status": "observed", "excerpt": "failed", "truncated": False},
    )
    change(observation)
    with pytest.raises(TaskStoreError):
        retain_failure_evidence(repository, identity, task, frozen, observation)
    assert repository.transactions == []


def test_missing_logs_do_not_authorize_repair(receipt):
    repository, identity, task, frozen, observation = receipt
    observation["observed_run"].update(
        conclusion="failure",
        verification="unverified",
        delivery_evidence={"status": "missing_report"},
        diagnostics={"status": "unavailable", "reason": "run_logs_unavailable"},
    )
    assert retain_failure_evidence(repository, identity, task, frozen, observation) is None
    assert repository.transactions == []


def test_repair_receipt_cannot_be_replaced_by_another_run(receipt):
    repository, identity, task, frozen, observation = receipt
    observation["observed_run"].update(
        conclusion="failure",
        verification="unverified",
        delivery_evidence={"status": "missing_report"},
        diagnostics={"status": "observed", "excerpt": "failed", "truncated": False},
    )
    retain_failure_evidence(repository, identity, task, frozen, observation)
    changed = deepcopy(observation)
    changed["observed_run"]["run_id"] = 457
    with pytest.raises(TaskStoreError, match="observation changed"):
        retain_failure_evidence(repository, identity, task, frozen, changed)
