"""Code-only delivery is decided by deployment authority, not by an action whitelist (#7457)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orchestration.execution_policy import Action
from src.orchestration.merge_controller import code_only_delivery
from src.orchestration.policy_admission import AdmissionInputs
from tests.orchestration.test_execution_policy import _policy

CODE = [Action.DEVELOP, Action.REVIEW, Action.REPAIR, Action.MERGE]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"allowed_actions": CODE}, True),
        # `operate` and `evaluate` are not deployment permissions: a policy that
        # grants them but no deploy authority still delivers code only, and the
        # repository's own pipelines own what happens after the merge.
        ({"allowed_actions": [*CODE, Action.OPERATE]}, True),
        ({"allowed_actions": [*CODE, Action.EVALUATE, Action.OPERATE]}, True),
        ({"allowed_actions": [*CODE, Action.DEPLOY]}, False),
        ({"allowed_actions": [*CODE, Action.DEPLOY], "human_gates": [Action.DEPLOY]}, False),
        ({"allowed_actions": CODE, "environment_connection_ids": ["env-a"]}, False),
        ({"allowed_actions": [Action.DEVELOP, Action.REVIEW, Action.REPAIR]}, False),
    ],
)
async def test_delivery_ends_at_merge_without_deploy_authority(monkeypatch, overrides, expected):
    policy = _policy(**{"environment_connection_ids": [], "human_gates": [], **overrides})
    monkeypatch.setattr("src.orchestration.policy_admission.load_in_force_policy", AsyncMock(return_value=AdmissionInputs(policy, 3)))
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))  # no execution_continuation marker
    context = SimpleNamespace(identity=SimpleNamespace(accepted_plan_version=3))
    node = SimpleNamespace(org_id=policy.org_id, flow_id="flow", id="node")
    assert await code_only_delivery(session, context, node) is expected
