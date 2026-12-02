from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from moto import mock_aws

from src.admin.persona_models import human_task_routes
from src.admin.persona_models.schemas import TaskPolicyResponse
from src.agentauth.task_repository_policy import freeze_repository, require_current_repository
from src.agentauth.task_service_policy import TaskServicePolicyError, TaskServicePolicyStore

TENANT = "tenant-1"
PRINCIPAL = "principal-1"
NOW = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)


def policy(**overrides):
    value = {
        "status": "active",
        "allowed_personas": ["agent-task-investigator"],
        "task_scopes": ["submit", "read", "input", "cancel", "artifacts"],
        "model_policy_version": "models-v1",
        "limits": {
            "max_duration_minutes": 30,
            "max_turns": 8,
            "max_output_tokens_per_turn": 4096,
            "max_usd_per_task": Decimal("1"),
        },
    }
    value.update(overrides)
    return value


@pytest.fixture
def store():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="authority",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
            ProvisionedThroughput={"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
        )
        yield TaskServicePolicyStore(table_name="authority", client=client, clock=lambda: NOW), client


def test_policy_is_absent_by_default_and_services_cannot_inherit_authority(store):
    repository, _ = store
    assert repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limits",
    [
        {"timeout_seconds": 120, "memory_mb": 2048, "cpus": 1, "max_output_bytes": 16384},
        {"timeout_seconds": 1, "memory_mb": 64, "cpus": 1, "max_output_bytes": 1},
        {"timeout_seconds": 3600, "memory_mb": 8192, "cpus": 8, "max_output_bytes": 16384},
    ],
)
async def test_persisted_validation_limits_support_policy_get_and_repository_admission(store, monkeypatch, limits):
    repository, _ = store
    check = {"name": "unit", "image": "registry.example/checks@sha256:" + "a" * 64, "argv": ["python", "-m", "pytest"], **limits}
    document = policy(
        repositories={
            "application": {
                "provider": "github",
                "connection_id": "installation:123",
                "repository_id": "42",
                "repository": "owner/repo",
                "base_branch": "main",
                "source_revision": "b" * 40,
                "path_prefixes": ["src"],
                "validation_checks": [check],
            }
        },
        repository_scopes=[],
    )
    created = repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=document, updated_by="human-admin-1")
    loaded = repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)
    assert all(type(loaded["repositories"]["application"]["validation_checks"][0][key]) is Decimal for key in limits)
    monkeypatch.setattr(human_task_routes, "enrolled_target", AsyncMock(return_value=(SimpleNamespace(tenant_id=TENANT), PRINCIPAL)))
    response = await human_task_routes.get_policy("human-admin-1", object(), object(), repository)
    assert response.repositories["application"].validation_checks[0].model_dump() == check
    frozen = freeze_repository({"repository_binding": "application"}, loaded)
    assert frozen == freeze_repository({"repository_binding": "application"}, created)
    assert all(type(frozen["binding"]["validation_checks"][0][key]) is int for key in limits)
    require_current_repository(frozen, loaded)
    loaded["repositories"]["application"]["validation_checks"][0]["argv"] = ["different"]
    with pytest.raises(ValueError, match="revoked or changed"):
        require_current_repository(frozen, loaded)


def test_human_admin_write_is_version_fenced_and_audited_atomically(store):
    repository, client = store
    created = repository.put(
        tenant_id=TENANT,
        canonical_principal_id=PRINCIPAL,
        expected_version=0,
        policy=policy(),
        updated_by="human-admin-1",
    )
    assert created["version"] == 1
    assert repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL) == created
    assert TaskPolicyResponse.model_validate(created).canonical_principal_id == PRINCIPAL
    audit = client.get_item(
        TableName="authority",
        Key={
            "pk": {"S": f"TENANT#{TENANT}"},
            "sk": {"S": f"TASK_POLICY_AUDIT#{PRINCIPAL}#VERSION#0000000001"},
        },
        ConsistentRead=True,
    )["Item"]
    assert audit["updated_by"] == {"S": "human-admin-1"}
    assert len(audit["policy_digest"]["S"]) == 64


def test_stale_expected_version_cannot_overwrite_current_policy(store):
    repository, _ = store
    repository.put(
        tenant_id=TENANT,
        canonical_principal_id=PRINCIPAL,
        expected_version=0,
        policy=policy(),
        updated_by="human-admin-1",
    )
    with pytest.raises(TaskServicePolicyError, match="version_conflict"):
        repository.put(
            tenant_id=TENANT,
            canonical_principal_id=PRINCIPAL,
            expected_version=0,
            policy=policy(status="disabled"),
            updated_by="human-admin-2",
        )
    assert repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)["status"] == "active"


@pytest.mark.parametrize(
    "invalid",
    [
        policy(allowed_personas=[]),
        policy(task_scopes=["admin"]),
        policy(
            limits={
                "max_duration_minutes": 361,
                "max_turns": 8,
                "max_output_tokens_per_turn": 4096,
                "max_usd_per_task": Decimal("1"),
            }
        ),
        policy(
            limits={
                "max_duration_minutes": 30,
                "max_turns": 1001,
                "max_output_tokens_per_turn": 4096,
                "max_usd_per_task": Decimal("1"),
            }
        ),
        policy(
            limits={
                "max_duration_minutes": 30,
                "max_turns": 8,
                "max_output_tokens_per_turn": 4096,
                "max_usd_per_task": Decimal("1000.01"),
            }
        ),
    ],
)
def test_platform_ceilings_fail_closed(store, invalid):
    repository, _ = store
    with pytest.raises(TaskServicePolicyError, match="invalid_policy"):
        repository.put(
            tenant_id=TENANT,
            canonical_principal_id=PRINCIPAL,
            expected_version=0,
            policy=invalid,
            updated_by="human-admin-1",
        )


def test_corrupt_policy_binding_fails_closed(store):
    repository, client = store
    repository.put(
        tenant_id=TENANT,
        canonical_principal_id=PRINCIPAL,
        expected_version=0,
        policy=policy(),
        updated_by="human-admin-1",
    )
    client.update_item(
        TableName="authority",
        Key=repository.key(TENANT, PRINCIPAL),
        UpdateExpression="SET canonical_principal_id = :other",
        ExpressionAttributeValues={":other": {"S": "other-principal"}},
    )
    with pytest.raises(TaskServicePolicyError, match="corrupt_policy"):
        repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)


@pytest.mark.parametrize("duration", [360, Decimal("360")])
def test_six_hour_duration_policy_roundtrips(store, duration):
    from src.admin.persona_models.schemas import TaskPolicyLimits

    repository, _ = store
    document = policy()
    document["limits"]["max_duration_minutes"] = duration
    repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=document, updated_by="admin")
    stored = repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)
    assert stored["limits"]["max_duration_minutes"] == 360
    assert TaskPolicyLimits.model_validate(stored["limits"]).max_duration_minutes == 360


@pytest.mark.parametrize("duration", [361, True, False, 30.5, Decimal("30.5"), "360", float("nan")])
def test_duration_is_bounded_integer_in_service_and_admin_schema(store, duration):
    from pydantic import ValidationError

    from src.admin.persona_models.schemas import TaskPolicyLimits

    repository, _ = store
    document = policy()
    document["limits"]["max_duration_minutes"] = duration
    with pytest.raises(TaskServicePolicyError):
        repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=document, updated_by="admin")
    with pytest.raises(ValidationError):
        TaskPolicyLimits.model_validate(document["limits"])


def test_fractional_persisted_duration_cannot_be_truncated_by_admission(store):
    repository, client = store
    repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=policy(), updated_by="admin")
    client.update_item(
        TableName="authority",
        Key=repository.key(TENANT, PRINCIPAL),
        UpdateExpression="SET limits.max_duration_minutes = :value",
        ExpressionAttributeValues={":value": {"N": "30.5"}},
    )
    with pytest.raises(TaskServicePolicyError, match="corrupt_policy"):
        repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)


def test_repository_policy_round_trips_through_admin_schema_and_dynamo(store):
    from src.admin.persona_models.schemas import TaskPolicyPutRequest
    from tests.agentauth.test_task_repository_policy import BINDING

    repository, _ = store
    body = TaskPolicyPutRequest.model_validate({"expected_version": 0, **policy(repositories={"application": BINDING})})
    created = repository.put(
        tenant_id=TENANT,
        canonical_principal_id=PRINCIPAL,
        expected_version=body.expected_version,
        policy=body.model_dump(exclude={"expected_version"}),
        updated_by="human-admin-1",
    )
    loaded = repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)
    assert loaded == created
    from src.agentauth.task_repository_policy import repositories

    response = TaskPolicyResponse.model_validate(loaded)
    assert repositories({"repositories": {"application": response.repositories["application"].model_dump()}})["application"] == BINDING


def test_codex_turn_budget_is_optional_bounded_and_preserves_legacy_limit(store):
    repository, _ = store
    value = policy()
    value["limits"]["codex_max_turns"] = 20
    created = repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=value, updated_by="human-admin-1")
    response = TaskPolicyResponse.model_validate(created)
    assert response.limits.codex_max_turns == 20
    assert response.limits.max_turns == 8
    for invalid in (0, 1001, True, 1.5):
        value["limits"]["codex_max_turns"] = invalid
        with pytest.raises(TaskServicePolicyError):
            repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=1, policy=value, updated_by="human-admin-1")


@pytest.mark.parametrize("ceiling", [None, "20"])
def test_operator_ceiling_does_not_raise_existing_policy(store, monkeypatch, ceiling):
    repository, _ = store
    first = repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=policy(), updated_by="admin")
    monkeypatch.delenv("ADP_TASK_MAX_USD_PER_TASK", raising=False)
    assert repository.get(tenant_id=TENANT, canonical_principal_id=PRINCIPAL)["limits"]["max_usd_per_task"] == 1
    if ceiling is not None:
        monkeypatch.setenv("ADP_TASK_MAX_USD_PER_TASK", ceiling)
    amount = Decimal(ceiling or "1000")
    changed = policy(limits={**first["limits"], "max_usd_per_task": amount})
    result = repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=1, policy=changed, updated_by="admin")
    assert TaskPolicyResponse.model_validate(result).limits.max_usd_per_task == amount


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "0", "oops"])
def test_invalid_operator_ceiling_refuses_writes(store, monkeypatch, value):
    repository, _ = store
    monkeypatch.setenv("ADP_TASK_MAX_USD_PER_TASK", value)
    with pytest.raises(TaskServicePolicyError, match="platform_limit_unavailable"):
        repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=policy(), updated_by="admin")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), Decimal("NaN")])
def test_nonfinite_policy_never_reaches_dynamo(store, value):
    repository, _ = store
    with pytest.raises(TaskServicePolicyError, match="invalid_policy"):
        repository.put(
            tenant_id=TENANT,
            canonical_principal_id=PRINCIPAL,
            expected_version=0,
            policy=policy(limits={**policy()["limits"], "max_usd_per_task": value}),
            updated_by="admin",
        )


@pytest.mark.parametrize("field,ceiling", [("max_turns", 1000), ("max_duration_minutes", 360), ("max_output_tokens_per_turn", 10000)])
def test_execution_ceiling_is_accepted_and_excess_rejected(store, field, ceiling):
    repository, _ = store
    value = policy(limits={**policy()["limits"], field: ceiling})
    result = repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=0, policy=value, updated_by="admin")
    assert getattr(TaskPolicyResponse.model_validate(result).limits, field) == ceiling
    value["limits"][field] = ceiling + 1
    with pytest.raises(TaskServicePolicyError, match="invalid_policy"):
        repository.put(tenant_id=TENANT, canonical_principal_id=PRINCIPAL, expected_version=1, policy=value, updated_by="admin")
