import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lib import gitlab_flow_delivery as delivery
from lib import handoff_client

HEAD = "a" * 40


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setenv("ADP_GITLAB_INSTANCE", "https://gitlab.example.test")
    envelope = {"version": "1.0", "channel": "orchestration", "persona": "agent-codex-developer", "message_id": "run-a",
                "tenant_id": "tenant", "product_id": "product-a", "project_id": "project-a", "pr_binding_required": True,
                "handoff_required": True, "handoff_expect": {"execution_id": "exec-a"},
                "source_ref": {"provider": "gitlab", "repo": "acme/product/service", "issue": 7},
                "orchestration": {"flow_id": "flow-a", "node_id": "node-a", "graph_address": "flow/epic/wave/story",
                                  "developer_node_context": {"title": "Accepted task"}}}
    register = Mock(return_value={"bound": True, "head_sha": HEAD})
    monkeypatch.setattr(delivery.pr_binding, "register_pull_request", register)
    receipt = Mock(return_value=SimpleNamespace(accepted=True))
    monkeypatch.setattr(handoff_client, "report_handoff", receipt)
    monkeypatch.setattr(delivery.run_report, "enabled", lambda: False)
    return SimpleNamespace(envelope=envelope, register=register, handoff=receipt,
                           link="https://gitlab.example.test/acme/product/service/-/merge_requests/9")


def finish(flow, *, head=HEAD):
    return delivery.finish(flow.envelope, {"cycle": None, "review": None}, output="", link=flow.link,
                           run=lambda *a, **kw: SimpleNamespace(stdout=head), cwd="/workspace")


def test_actual_mr_binding_and_acknowledged_handoff_precede_success(flow):
    assert "MR registered" in finish(flow)
    flow.register.assert_called_once_with(repo="acme/product/service", pr_number=9)
    flow.handoff.assert_called_once()


def test_wrong_instance_cannot_supply_a_candidate(flow):
    flow.link = "https://other.example.test/acme/product/service/-/merge_requests/9"
    with pytest.raises(RuntimeError, match="no implementation MR"):
        finish(flow)
    flow.register.assert_not_called()


def test_missing_receipt_or_changed_head_cannot_complete(flow):
    flow.handoff.return_value = SimpleNamespace(accepted=False)
    with pytest.raises(RuntimeError, match="not acknowledged"):
        finish(flow)
    flow.handoff.reset_mock()
    with pytest.raises(RuntimeError, match="checkout"):
        finish(flow, head="b" * 40)
    flow.handoff.assert_not_called()


def test_prepare_carries_accepted_story_scope_and_is_inert_for_native_runs(flow, monkeypatch):
    import os
    configured = Mock()
    monkeypatch.setattr(delivery.run_report, "configure", configured)
    assert delivery.prepare({"channel": "gitlab"}) is None
    assert delivery.prepare(flow.envelope)["cycle"] is None
    configured.assert_called_once_with(flow.envelope)
    assert os.environ["ADP_BOARD_FLOW_ID"] == "flow-a"
    assert json.loads(os.environ["ADP_DEVELOPER_NODE_CONTEXT"])["title"] == "Accepted task"
    assert os.environ[handoff_client.HANDOFF_REQUIRED_ENV] == "true"
