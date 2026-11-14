"""Replans select current enrollment; they cannot invent execution authority."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src.agentauth.task_repository_policy import freeze_repository, repository_digest
from src.l5_security_remediation import remediation_replan_policy
from tests.agentauth.test_task_repository_policy import remediation_binding


@pytest.mark.parametrize(
    "fault", [None, "owner", "inactive", "persona", "scope", "repository", "revision", "paths", "exclusion", "nested_exclusion", "checks", "merge"]
)
async def test_replan_requires_exact_source_current_scope_and_detached_acceptance(fault):
    binding = remediation_binding()
    criteria = binding["remediation_defaults"]["acceptance_criteria"]
    binding.update(source_revision="a" * 40, path_prefixes=["libs/python", "modules/receiver.py"])
    expected = {key: binding[key] for key in ("provider", "connection_id", "repository_id", "repository")}
    policy = {
        "status": "active",
        "allowed_personas": ["agent-task-gpt-developer"],
        "task_scopes": ["submit", "read", "artifacts"],
        "repositories": {"expanded": binding},
    }
    actor = SimpleNamespace(user_id="owner", org_id="tenant", account_type="human")
    run = SimpleNamespace(admission={"scope": {"owner_id": "owner"}}, input={"sources": [{"record_revision": "a" * 40}]})
    exclusions, delivery = ["docs"], "pull_request"
    if fault == "owner":
        actor.user_id = "another"
    elif fault == "inactive":
        policy["status"] = "inactive"
    elif fault == "persona":
        policy["allowed_personas"] = []
    elif fault == "scope":
        policy["task_scopes"].remove("artifacts")
    elif fault == "repository":
        binding["repository_id"] = "999"
    elif fault == "revision":
        binding["source_revision"] = "b" * 40
    elif fault == "paths":
        binding["path_prefixes"] = ["libs/python"]
    elif fault == "exclusion":
        exclusions = ["modules"]
    elif fault == "nested_exclusion":
        exclusions = ["libs/python/other.py"]
    elif fault == "checks":
        criteria = [*criteria, "Unenrolled criterion"]
    elif fault == "merge":
        delivery = "auto_merge"
    call = remediation_replan_policy(
        actor,
        run,
        "expanded",
        ["libs/python/main.py", "modules/receiver.py"],
        criteria,
        exclusions,
        delivery,
        db=None,
        policy_store=SimpleNamespace(get=Mock(return_value=policy)),
        repository_reader=AsyncMock(return_value=expected),
    )
    if fault:
        with pytest.raises(HTTPException):
            await call
    else:
        proof = await call
        frozen = freeze_repository({"repository_binding": "expanded"}, policy)
        assert proof["repository_binding_sha256"] == repository_digest(frozen)
        assert proof["path_prefixes"] == binding["path_prefixes"]
        assert proof["acceptance_checks"] == binding["acceptance_checks"]
        # The digest is independently recomputed from current normalized policy
        # during ordinary submission. A stale preparation cannot run new policy.
        inputs = {"repository_binding": "expanded", "expected_repository_binding_sha256": proof["repository_binding_sha256"]}
        assert freeze_repository(inputs, policy) == frozen
        changed = deepcopy(policy)
        changed["repositories"]["expanded"]["validation_checks"][0]["image"] = "sha256:" + "b" * 64
        with pytest.raises(ValueError, match="policy changed"):
            freeze_repository(inputs, changed)


@pytest.mark.parametrize("expected", [None, "wrong", [], True])
def test_repository_precondition_is_optional_but_never_ignored(expected):
    policy = {"repositories": {"expanded": remediation_binding()}}
    assert freeze_repository({"repository_binding": "expanded"}, policy)
    for inputs in (
        {"expected_repository_binding_sha256": expected},
        {"repository_binding": "expanded", "expected_repository_binding_sha256": expected},
    ):
        with pytest.raises(ValueError):
            freeze_repository(inputs, policy)
