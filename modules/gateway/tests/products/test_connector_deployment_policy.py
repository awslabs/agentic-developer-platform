import base64
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.internal.connector_deployment_policy import deployment_identities, register_deployment_page
from src.products.connector_policy import descriptor_digest


def fixture(provider="gitlab"):
    source = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id="source",
        record_type="repository",
        record_id="42",
        record_revision="source-revision",
    )
    current = dict(provider=provider, source_selections=[source], tenant_id="tenant", project_id="project", cell_id="cell", attempt_id="attempt")
    detail = {"id": 91, "project_id": 42, "status": "success", "name": "é <&"}
    result = dict(payload=base64.b64encode(json.dumps(detail, ensure_ascii=False).encode()).decode(), complete=True, source_native_id="42")
    return current, result


def test_gitlab_policy_matches_collector_native_bytes():
    current, result = fixture()
    candidates = deployment_identities(current, "deployment_detail", result, 10)
    raw = (
        '{"provider":"gitlab","source_native_id":"42","source_repository_url":null,'
        '"deployment":{"id":91,"project_id":42,"status":"success","name":"é \\u003c\\u0026"},'
        '"status":{"id":91,"project_id":42,"status":"success","name":"é \\u003c\\u0026"}}'
    ).encode()
    revision = hashlib.sha256(raw).hexdigest()
    identity, parents = candidates[1]
    assert identity["record_revision"] == revision
    assert identity["record_id"] == f"91:91:{revision[:16]}"
    assert parents == current["source_selections"]
    assert result["payload"] == result["deployment"]
    foreign = fixture()[1]
    foreign["source_native_id"] = "43"
    with pytest.raises(ValueError, match="foreign deployment"):
        deployment_identities(current, "deployment_detail", foreign, 10)


def test_github_status_revisions_remain_distinct_and_foreign_status_is_rejected():
    current, result = fixture("github")
    url = "https://api.github.com/repos/example/repo"
    detail = dict(id=91, repository_url=url)
    statuses = [
        dict(id=101, deployment_url=url + "/deployments/91", state="failure"),
        dict(id=102, deployment_url=url + "/deployments/91", state="success"),
    ]
    result.update(
        deployment=base64.b64encode(json.dumps(detail, ensure_ascii=False).encode()).decode(),
        payload=base64.b64encode(json.dumps(statuses).encode()).decode(),
        source_repository_url=url,
    )
    candidates = deployment_identities(current, "deployment_status", result, 10)
    assert len(candidates) == 3 and candidates[1][0]["record_revision"] != candidates[2][0]["record_revision"]
    statuses[0]["deployment_url"] = url + "/deployments/92"
    result["payload"] = base64.b64encode(json.dumps(statuses).encode()).decode()
    with pytest.raises(ValueError, match="foreign deployment status"):
        deployment_identities(current, "deployment_status", result, 10)


@pytest.mark.asyncio
async def test_registration_rechecks_live_attempt_and_does_not_restore_revoked_policy(monkeypatch):
    current, result = fixture()
    operation = SimpleNamespace(operation="collectConnectorSource", state="running", lease_owner="attempt")
    db = MagicMock()
    db.get = AsyncMock(return_value=operation)
    db.commit = AsyncMock()
    candidates = deployment_identities(current, "deployment_detail", copy.deepcopy(result), 10)
    lookup = AsyncMock(return_value={descriptor_digest(candidates[1][0]): SimpleNamespace(state="revoked")})
    monkeypatch.setattr("src.internal.connector_context_routes._latest_dependencies", lookup)
    with pytest.raises(HTTPException) as error:
        await register_deployment_page(db, current, "operation", "deployment_detail", result, 10)
    assert error.value.detail == {"code": "policy_denied"}
    db.commit.assert_not_called()
    operation.lease_owner = "other-attempt"
    lookup.reset_mock()
    with pytest.raises(HTTPException) as error:
        await register_deployment_page(db, current, "operation", "deployment_detail", result, 10)
    assert error.value.detail == {"code": "stale_connector_context"}
    lookup.assert_not_called()
