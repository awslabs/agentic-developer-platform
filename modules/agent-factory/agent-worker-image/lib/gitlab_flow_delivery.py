"""Join GitLab execution to the shared story and review delivery protocols."""
from __future__ import annotations

import json
import os
import re

from lib import handoff_client, pr_binding, run_report
from lib.codex_review_delivery import finish_engine_review, require_delivery_success
from lib.review_cycle_input import prepare_cycle_input
from lib.review_delivery import prepare_review_delivery


def prepare(envelope):
    if envelope.get("channel") != "orchestration":
        return None
    scope = envelope.get("orchestration") or {}
    if ((envelope.get("source_ref") or {}).get("provider") != "gitlab" or not scope.get("node_id")
            or not scope.get("flow_id") or not scope.get("graph_address") or not envelope.get("product_id") or not envelope.get("project_id")):
        raise RuntimeError("GitLab delivery-flow assignment incomplete")
    run_report.configure(envelope)
    os.environ.update(
        ADP_PR_BINDING_REQUIRED="true" if envelope.get("pr_binding_required") is True else "false",
        ADP_HANDOFF_REQUIRED="true" if envelope.get("handoff_required") is True else "false",
        ADP_BOARD_FLOW_ID=scope["flow_id"], ADP_BOARD_NODE_ADDRESS=scope["graph_address"],
        ADP_DEVELOPER_NODE_CONTEXT=json.dumps(scope.get("developer_node_context")),
    )
    if envelope.get("handoff_required") is True:
        os.environ[handoff_client.HANDOFF_REQUIRED_ENV] = "true"
        os.environ[handoff_client.HANDOFF_EXPECT_ENV] = json.dumps(envelope["handoff_expect"], sort_keys=True)
    cycle = prepare_cycle_input(envelope)
    delivery = prepare_review_delivery(envelope)
    return {"cycle": cycle, "review": delivery}


def finish(envelope, context, *, output, link, run, cwd):
    if context["cycle"] is not None:
        note = finish_engine_review(output, envelope=envelope, delivery=context["review"], run=run, cwd=cwd)
        require_delivery_success(output, envelope)
    else:
        if envelope.get("pr_binding_required") is not True:
            raise RuntimeError("GitLab story completion requires an implementation binding")
        root = re.escape(os.environ["ADP_GITLAB_INSTANCE"] + "/" + envelope["source_ref"]["repo"] + "/-/merge_requests/")
        match = re.fullmatch(root + r"([1-9][0-9]*)", link or "")
        if match is None:
            raise RuntimeError("GitLab story has no implementation MR")
        receipt = pr_binding.register_pull_request(repo=envelope["source_ref"]["repo"], pr_number=int(match[1]))
        if run(["git", "rev-parse", "HEAD"], cwd=cwd).stdout.strip() != receipt.get("head_sha"):
            raise RuntimeError("GitLab implementation head differs from this checkout")
        note = f"Implementation MR registered: {link}"
        if envelope.get("handoff_required") is True:
            handoff = handoff_client.report_handoff(summary=note)
            if not handoff.accepted:
                raise RuntimeError("GitLab story continuation was not acknowledged")
    if run_report.enabled():
        run_report.terminal("complete")
    return note
