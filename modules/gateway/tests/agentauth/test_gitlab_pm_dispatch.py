"""Product-owned PM dispatch reaches real authority, SQL, SQS and Activity stores."""

import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import boto3
import httpx
import pytest
from sqlalchemy import delete

from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest, issue_bound_credential
from src.agentauth.composition import build_authorization_service
from src.agentauth.dispatch import DispatchRequest, DispatchService
from src.agentauth.gitlab_dispatch import dispatch_gitlab, eligible_child
from src.agentauth.gitlab_execution import validate_execution
from src.agentauth.policy import PolicyError
from src.agentauth.run_credential import CREDENTIAL_KEY_ENV
from src.agentauth.workload import VerifiedPod
from src.products.models import ProjectRun
from src.proxy.bedrock_principal import resolve_routing_principal
from src.shared.models.organization import TeamMembership
from src.shared.schemas.auth import TokenContext
from tests.agentauth import test_gitlab_product_execution as fixtures
from tests.agentauth.test_external_roots import post

product_root, root_client, store, sts = fixtures.product_root, fixtures.root_client, fixtures.store, fixtures.sts


@pytest.mark.parametrize("product_root", ["agent-codex-pm"], indirect=True)
async def test_pm_child_retains_authority_product_and_deduplicates_then_revokes(product_root, root_client, store, db_session, monkeypatch):
    document, events = product_root
    bindings = json.loads(os.environ["ADP_MODEL_ROOT_BINDINGS"])
    bindings[1]["personas"].append("agent-codex-developer")
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS", json.dumps(bindings))
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    envelope = response.json()["envelope"]
    pod = VerifiedPod("pm-pod", "pm-worker", "adp-agents", "agent-scaledjob-sa", "10.0.1.2")
    record = store.bind(invocation_id="root-a", digest=envelope_digest(envelope), pod=pod, now=datetime.now(UTC))
    env = {CREDENTIAL_KEY_ENV: "fixture-only-key-not-shared-with-worker"}
    credential = issue_bound_credential(record, now=datetime.now(UTC), env=env)["credential"]
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert {str(a) for a in grant.allowed_actions} == {"monitor", "dispatch"}
    assert grant.max_dispatch_concurrency == 2 and grant.max_chain_depth == 1
    sqs = boto3.client("sqs", region_name="us-east-1")
    queue = sqs.create_queue(QueueName="pm.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    policy = build_authorization_service(
        authority_table=store.table,
        events_table=events.name,
        dynamodb_client=store.client,
        dynamodb_resource=boto3.resource("dynamodb", region_name="us-east-1"),
        env=env,
    )
    service = DispatchService(store=store, policy=policy, queue_url=queue, events_table=events.name, sqs=sqs)
    runtime = SimpleNamespace(store=store, dispatcher=service)
    context = (pod, None, record, grant)

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr("src.agentauth.gitlab_dispatch.get_session_factory", lambda: session)
    evidence = []
    monkeypatch.setattr("src.agentauth.gitlab_dispatch.eligible_child", lambda bound, issue: evidence.append((bound["product_id"], issue)))
    body = DispatchRequest(
        persona="agent-codex-developer", target={"repo": "group/repo", "issue": 13}, reason="Implement linked story", request_id="story-13"
    )
    # The shared service refuses GitLab without the separately verified assignment.
    with pytest.raises(BootstrapRefusedError, match="verified Product"):
        service.prepare(body=body, credential_token=credential, workload_binding=pod.uid)
    first = await dispatch_gitlab(runtime, body, credential, context)
    assert await dispatch_gitlab(runtime, body, credential, context) == first
    assert evidence == [("product", 13)]
    messages = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10)["Messages"]
    assert len(messages) == 1
    child_envelope = json.loads(messages[0]["Body"])
    assert child_envelope["channel"] == "gitlab" and child_envelope["payload"]["provider"] == "gitlab"
    assert child_envelope["source_ref"]["installation_id"] == 0
    assert child_envelope["correlation"]["root_human_id"] == "human"
    assert (child_envelope["product_id"], child_envelope["project_id"]) == ("product", "project")
    child_id = first["invocation_id"]
    child = store._read("TENANT#tenant", f"EXEC#{child_id}")
    child_grant = store.live_grant(invocation_id=child_id, tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert {str(a) for a in child_grant.allowed_actions} == {"monitor"}
    assert child_grant.expires_at == grant.expires_at and child_grant.authority == grant.authority
    assert (await validate_execution(db_session, child, child_grant))["issue"] == 13
    assert (await db_session.get(ProjectRun, ("tenant", child_id))).product_id == "product"
    activity = next(row for row in events.scan()["Items"] if row["event_id"] == child_id)
    assert (activity["product_id"], activity["project_id"], activity["root_human_id"], activity["channel"]) == (
        "product",
        "project",
        "human",
        "gitlab",
    )
    # Model routing reads the persisted Activity row, not the queue envelope.
    # The child must retain the trusted human-rooted flag at that actual seam.
    monkeypatch.setattr("src.proxy.bedrock_principal.get_settings", lambda: SimpleNamespace(webhook_events_table=events.name, aws_region="us-east-1"))
    worker = TokenContext(
        user_id="child-worker",
        org_id="__platform__",
        team_id="__agents__",
        department_id="",
        account_type="service",
        auth_source="iam",
        scope="internal",
        attributed_org_id="tenant",
        expires_at=grant.expires_at,
    )
    routed, owner = await resolve_routing_principal(db_session, worker, agent_run_id=child_id)
    assert (routed.user_id, routed.org_id, owner) == ("human", "tenant", "human")
    assert worker.user_id == "child-worker" and worker.org_id == "__platform__"
    # Another request ID cannot create a second owner for this same child.
    with pytest.raises(PolicyError, match="reservation refused"):
        await dispatch_gitlab(runtime, body.model_copy(update={"request_id": "duplicate"}), credential, context)
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == "human"))
    await db_session.commit()
    with pytest.raises(BootstrapRefusedError):
        await dispatch_gitlab(runtime, body, credential, context)
    with pytest.raises(BootstrapRefusedError):
        await validate_execution(db_session, child, child_grant)


@pytest.mark.parametrize("free", [False, True])
def test_native_scheduler_rechecks_dependencies_changes_and_membership(monkeypatch, free):
    from src.agentauth import gitlab_dispatch as module

    context = {"project_id": 7, "instance": "https://gitlab.example", "repo": "group/repo", "subject": "42", "issue": 12}
    state = {"blocked": False, "mr": False, "member": 30, "project": 7, "missing": False}

    def transport(request):
        path = request.url.path
        if path.endswith("/members/all/42"):
            value = {"id": 42, "access_level": state["member"]}
        elif path.endswith("/issues/12/links"):
            value = [{"iid": 13, "project_id": 7}]
        elif path.endswith("/issues/13/links"):
            value = [] if state["missing"] else [{"iid": 14, "project_id": state["project"], "link_type": "relates_to" if free else "is_blocked_by"}]
        elif path.endswith("/related_merge_requests"):
            value = [{"state": "opened"}] if state["mr"] else []
        else:
            iid = int(path.rsplit("/", 1)[-1])
            value = {
                "iid": iid,
                "project_id": 7,
                "state": "closed" if iid == 14 and not state["blocked"] else "opened",
                "description": "ADP parent: 12\nTask" + ("\n<!-- adp-blocked-by:14 -->" if free and iid == 13 else ""),
            }
        return httpx.Response(200, json=value)

    client = httpx.Client
    monkeypatch.setattr(module, "project_credential", lambda _: {"token": "fixture"})
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(transport), **kw))
    eligible_child(context, 13)
    for key, invalid in [("blocked", True), ("mr", True), ("member", 20), ("project", 8)] + ([("missing", True)] if free else []):
        old = state[key]
        state[key] = invalid
        with pytest.raises(BootstrapRefusedError):
            eligible_child(context, 13)
        state[key] = old
