"""Retained checks authorize only a separate publication phase, never a Task replay."""

# ruff: noqa: F811

import base64
import copy
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
import rfc8785

from src.agentauth import task_publication_continuation as phase
from src.agentauth import task_repository_publication as provider
from src.agentauth.task_repository_policy import TaskValidationCheck
from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import payload_digest, task_ops_partition, task_turns_partition, turn_sort_key
from src.tasks.store import TaskStoreError, _protected_grant_digest, _serialize, _serialize_authority
from tests.agentauth.test_task_publication_recovery import AUDIT_KEY, TASK, apply, recovery, stored, uid  # noqa: F401
from tests.agentauth.test_task_repository_policy import BINDING
from tests.agentauth.test_task_repository_publication import LOCAL, MANIFEST, REMOTE, SOURCE, TREE, scope  # noqa: F401

OPERATION = "20000000-0000-4000-8000-000000000001"


class Artifacts:
    def __init__(self):
        self.records, self.contents = {}, {}

    def add(self, artifact_id, content, *, task_id=TASK):
        raw = rfc8785.dumps(content)
        self.contents[artifact_id] = raw
        self.records[artifact_id] = SimpleNamespace(
            artifact_id=artifact_id,
            task_id=task_id,
            tenant_id="fixture",
            owner_principal_id="human:owner",
            version=1,
            content_type="application/json",
            content_sha256=hashlib.sha256(raw).hexdigest(),
        )
        return {"artifact_id": artifact_id, "content_sha256": hashlib.sha256(raw).hexdigest(), "byte_length": len(raw)}

    def load_artifact(self, *, artifact_id):
        return self.records.get(artifact_id)

    def read_artifact(self, *, record):
        return self.contents[record.artifact_id]


@pytest.fixture
async def retained(recovery):
    s = recovery
    check = TaskValidationCheck(name="acceptance", image="sha256:" + "a" * 64, argv=["/opt/adp-checks/acceptance"]).model_dump()
    criterion = "Preserve the repaired behavior"
    criterion_id = hashlib.sha256(("0\0" + criterion).encode()).hexdigest()
    s.binding.update(validation_checks=[check], acceptance_checks={criterion_id: check["name"]})
    s.task.update(product_id="product", project_id="project", input_payload={"acceptance_criteria": [criterion]})
    s.grant["limits"]["max_turns"] = 128
    s.grant["harness"]["snapshot"] = {"definition": json.dumps({"completionPolicy": "validated-change"})}
    s.task["grant_digest"] = _protected_grant_digest(s.grant)
    artifacts = Artifacts()
    manifest = {
        **MANIFEST,
        "repository": s.binding["repository"],
        "repository_id": s.binding["repository_id"],
        "local_head": s.intent["commit"],
        "source_revision": s.binding["source_revision"],
        "changes": [{"path": "src/main.py", "mode": "100644", "deleted": False, "content_base64": base64.b64encode(b"repaired").decode()}],
    }
    content = artifacts.add(s.intent["artifact_id"], manifest)
    s.intent["artifact_digest"] = content["content_sha256"]
    s.artifact.update(content_sha256=content["content_sha256"], size_bytes=content["byte_length"])
    s.publication["request_digest"] = payload_digest(s.intent)
    s.client.delete_item(TableName="requests", Key=_serialize({key: s.source[key] for key in ("event_id", "arrived_at")}))
    s.source["arrived_at"] = "SOURCE#" + payload_digest(s.source["binding"])
    result = {
        "check": check["name"],
        "commit": manifest["local_head"],
        "tree": manifest["tree"],
        "sourceRevision": manifest["source_revision"],
        "status": "passed",
        "exitCode": 0,
        "reason": "completed",
        "specificationDigest": hashlib.sha256(rfc8785.dumps(check)).hexdigest(),
        "environmentDigest": "d" * 64,
        "archiveSha256": "e" * 64,
    }
    evidence = artifacts.add("art_" + uid(21), result)
    tool = copy.deepcopy(s.tool)
    tool.update(
        record_type="TASK_OPS",
        turn_id=uid(20),
        call_id="call_validation",
        tool="validation.run",
        operation_status="confirmed",
        claimed_at="2026-01-01T10:00:01Z",
        completed_at="2026-01-01T10:00:02Z",
        arguments_json=rfc8785.dumps({"check": check["name"], "commit": manifest["local_head"]}).decode(),
        content=rfc8785.dumps({"result": result, "artifact": evidence}).decode(),
    )
    tool["arrived_at"] = "TOOL#" + hashlib.sha256(tool["call_id"].encode()).hexdigest()
    tool["request_digest"] = payload_digest(
        {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    model = copy.deepcopy(s.model)
    model.update(
        record_type="TASK_OPS",
        automatic_replay_permitted=False,
        turn_id=tool["turn_id"],
        arrived_at="MODEL#" + tool["turn_id"],
        responses_response={
            "output": [
                {
                    "type": "function_call",
                    "namespace": "mcp__adp",
                    "name": codex_tool_name("validation.run"),
                    "call_id": tool["call_id"],
                    "arguments": tool["arguments_json"],
                }
            ]
        },
    )
    s.job.update(result=result, result_digest=payload_digest(result), request={"check": check["name"], "commit": manifest["local_head"]})
    s.job["request_digest"] = payload_digest({"identity": s.flat, "request": s.job["request"]})
    for number, turn_id in enumerate((tool["turn_id"], s.model["turn_id"]), 1):
        turn = {
            **s.identity,
            "event_id": task_turns_partition(TASK),
            "arrived_at": turn_sort_key(number),
            "record_type": "TASK_TURNS",
            "turn_id": turn_id,
            "turn_number": number,
            "transcript_version": number + 1,
        }
        s.client.put_item(TableName="requests", Item=_serialize(turn))
    for row in (s.task, s.publication, s.artifact, s.source, tool, model):
        s.client.put_item(TableName="requests", Item=_serialize(row))
    s.client.put_item(TableName="authority", Item=_serialize_authority(s.grant))
    s.client.put_item(TableName="validation", Item=_serialize(s.job))
    audit = await apply(s)
    args = dict(
        artifacts=artifacts,
        task_id=TASK,
        tenant="fixture",
        principal="human:owner",
        product_id="product",
        project_id="project",
        audit_snapshot=audit["snapshot"],
        validation_table="validation",
    )
    return SimpleNamespace(state=s, artifacts=artifacts, manifest=manifest, result=result, tool=tool, model=model, args=args, audit=audit)


def test_prepare_reuses_original_artifact_checks_and_failed_task_without_writes(retained):
    s = retained
    before = stored(s.state)
    plan = phase.prepare(s.state.repo, **s.args)
    assert plan["manifest"] == s.manifest
    assert plan["audit_snapshot"] == s.audit["snapshot"]
    assert plan["validation_receipts"][0]["artifact_id"] == json.loads(s.tool["content"])["artifact"]["artifact_id"]
    assert plan["requirements"] == s.state.binding["acceptance_checks"]
    assert stored(s.state) == before
    assert s.state.repo.read_task(TASK)["state"] == "failed"
    assert s.state.repo._get(task_ops_partition(TASK), "PUBLICATION#v1")["operation_status"] == "unknown"


@pytest.mark.parametrize("fault", ["owner", "product", "audit", "manifest_bytes", "validation_bytes", "validation_owner", "task_drift", "turn_gap"])
def test_untrusted_or_changed_original_evidence_cannot_prepare(retained, fault):
    s = retained
    if fault == "owner":
        s.args["principal"] = "human:other"
    elif fault == "product":
        s.args["product_id"] = "other"
    elif fault == "audit":
        s.args["audit_snapshot"] = "0" * 64
    elif fault == "manifest_bytes":
        s.artifacts.contents[s.state.intent["artifact_id"]] += b" "
    elif fault in {"validation_bytes", "validation_owner"}:
        artifact = json.loads(s.tool["content"])["artifact"]["artifact_id"]
        if fault == "validation_bytes":
            s.artifacts.contents[artifact] += b" "
        else:
            s.artifacts.records[artifact].owner_principal_id = "human:other"
    elif fault == "task_drift":
        s.state.task["input_payload"]["acceptance_criteria"] = ["Changed requirements"]
        s.state.client.put_item(TableName="requests", Item=_serialize(s.state.task))
    else:
        s.state.client.delete_item(TableName="requests", Key=_serialize({"event_id": task_turns_partition(TASK), "arrived_at": turn_sort_key(1)}))
    with pytest.raises((TaskStoreError, ValueError)):
        phase.prepare(s.state.repo, **s.args)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["failed", "tree", "source", "specification", "closed_job"])
async def test_even_a_valid_stopped_audit_cannot_promote_wrong_or_failed_validation(retained, fault):
    s = retained
    result = copy.deepcopy(s.result)
    if fault == "failed":
        result.update(status="failed", exitCode=1)
    elif fault == "tree":
        result["tree"] = "f" * 40
    elif fault == "source":
        result["sourceRevision"] = "f" * 40
    elif fault == "specification":
        result["specificationDigest"] = "f" * 64
    else:
        result["archiveSha256"] = "f" * 64
    identifier = json.loads(s.tool["content"])["artifact"]["artifact_id"]
    artifact = s.artifacts.add(identifier, result)
    s.tool["content"] = rfc8785.dumps({"result": result, "artifact": artifact}).decode()
    if fault != "closed_job":
        s.state.job.update(result=result, result_digest=payload_digest(result))
    s.state.client.put_item(TableName="requests", Item=_serialize(s.tool))
    s.state.client.put_item(TableName="validation", Item=_serialize(s.state.job))
    s.state.client.delete_item(TableName="requests", Key=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": AUDIT_KEY}))
    s.args["audit_snapshot"] = (await apply(s.state))["snapshot"]
    with pytest.raises(TaskStoreError):
        phase.prepare(s.state.repo, **s.args)


def plan_for_provider():
    from tests.agentauth.test_task_repository_publication import TASK as PROVIDER_TASK

    return {
        "schema": phase.PLAN,
        "source_task_id": PROVIDER_TASK,
        "scope": {"tenant": "tenant"},
        "frozen": {"alias": "application", "binding": BINDING},
        "manifest": MANIFEST,
        "audit_snapshot": "a" * 64,
        "manifest_sha256": "b" * 64,
        "validation_receipts": [{"artifact_id": "original-check"}],
        "requirements": {"criterion": "acceptance"},
        "title": "Retained repair",
        "body": "Original checks passed.",
    }


@pytest.mark.asyncio
async def test_separate_branch_and_phase_receipt_preserve_original_task_identity(scope):
    plan = plan_for_provider()
    scope.branch_name = provider.task_publication_branch(plan["source_task_id"], OPERATION)
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(scope.handle)) as client:
        receipt = await phase.publish(
            db=None, tenant="tenant", operation_id=OPERATION, plan=plan, reauthorize=scope.authorize, provider_client=client
        )
        writes = [entry for entry in scope.requests if entry[0] != "GET"]
        result = await phase.observe(
            db=None, tenant="tenant", operation_id=OPERATION, plan=plan, receipt=receipt, reauthorize=scope.authorize, provider_client=client
        )
    assert [entry for entry in scope.requests if entry[0] != "GET"] == writes
    assert receipt["task_state"] == result["observed"]["state"] == "failed"
    assert result["observed"]["publication_phase"] == "completed"
    assert result["observed"]["validated_commit"] == REMOTE
    assert result["observed"]["validated_local_commit"] == LOCAL
    assert result["observed"]["publication"]["publication_operation_id"] == OPERATION
    assert receipt["publication"]["task_id"] == plan["source_task_id"]
    assert scope.branch_name != provider.task_publication_branch(plan["source_task_id"])
    assert scope.commit["message"].endswith("ADP-Publication-Operation: " + OPERATION)
    assert scope.authorize.await_count >= len(scope.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["operation", "plan", "tree", "branch", "requirements", "status"])
async def test_phase_receipt_tampering_never_reaches_provider(scope, fault):
    plan = plan_for_provider()
    scope.branch_name = provider.task_publication_branch(plan["source_task_id"], OPERATION)
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(scope.handle)) as client:
        receipt = await phase.publish(
            db=None, tenant="tenant", operation_id=OPERATION, plan=plan, reauthorize=scope.authorize, provider_client=client
        )
        before = len(scope.requests)
        if fault == "operation":
            receipt["operation_id"] = uid(88)
        elif fault == "plan":
            receipt["plan_sha256"] = "f" * 64
        elif fault in {"tree", "branch"}:
            receipt["publication"][fault] = "f" * 40
        elif fault == "requirements":
            receipt["requirements"] = {}
        else:
            receipt["status"] = "unconfirmed"
        with pytest.raises(TaskStoreError):
            await phase.observe(
                db=None, tenant="tenant", operation_id=OPERATION, plan=plan, receipt=receipt, reauthorize=scope.authorize, provider_client=client
            )
        assert len(scope.requests) == before


@pytest.mark.asyncio
async def test_current_revocation_before_first_write_prevents_publication(scope):
    plan = plan_for_provider()
    scope.branch_name = provider.task_publication_branch(plan["source_task_id"], OPERATION)

    async def revoked():
        if scope.requests:
            raise TaskStoreError("current operation expired")

    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(scope.handle)) as client:
        with pytest.raises(TaskStoreError, match="expired"):
            await phase.publish(db=None, tenant="tenant", operation_id=OPERATION, plan=plan, reauthorize=revoked, provider_client=client)
    assert not any(method != "GET" for method, _path in scope.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["branch", "closed_pull", "ambiguous_pull"])
async def test_new_phase_never_adopts_preexisting_provider_state(scope, prior):
    plan = plan_for_provider()
    scope.branch_name = provider.task_publication_branch(plan["source_task_id"], OPERATION)
    if prior == "branch":
        scope.branch = REMOTE
    elif prior == "closed_pull":
        scope.pull = {"number": 7, "state": "closed", "head": {"ref": scope.branch_name, "repo": {"id": 456}}, "base": {"ref": "main"}}
    else:
        scope.pull = {"number": 7, "state": "open", "head": {"ref": scope.branch_name, "repo": {"id": 987}}, "base": {"ref": "main"}}
    from src.agentauth.github_operations import OperationRefusedError

    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(scope.handle)) as client:
        with pytest.raises(OperationRefusedError):
            await phase.publish(db=None, tenant="tenant", operation_id=OPERATION, plan=plan, reauthorize=scope.authorize, provider_client=client)
    assert not any(method != "GET" for method, _path in scope.requests)


@pytest.mark.asyncio
async def test_new_phase_never_edits_a_pull_created_after_its_preflight(scope):
    plan = plan_for_provider()
    scope.branch_name = provider.task_publication_branch(plan["source_task_id"], OPERATION)
    concurrent = {
        "number": 7,
        "state": "open",
        "title": "Concurrent pull request",
        "body": "Retain its original contents",
        "head": {"ref": scope.branch_name, "sha": REMOTE, "repo": {"id": 456}},
        "base": {"ref": "main"},
    }

    def handle(request):
        response = scope.handle(request)
        if request.method == "POST" and request.url.path == "/repos/org/repo/git/refs":
            scope.pull = copy.deepcopy(concurrent)
        return response

    from src.agentauth.github_operations import OperationRefusedError

    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(OperationRefusedError, match="cannot adopt"):
            await phase.publish(db=None, tenant="tenant", operation_id=OPERATION, plan=plan, reauthorize=scope.authorize, provider_client=client)
    assert scope.branch == REMOTE  # Earlier provider effects remain truthful.
    assert scope.pull == concurrent
    assert not any(method == "PATCH" or (method == "POST" and path == "/repos/org/repo/pulls") for method, path in scope.requests)


@pytest.mark.parametrize("operation", ["../escape", "tsk_" + OPERATION, OPERATION.upper(), "00000000-0000-0000-0000-000000000000", 1])
def test_phase_branch_requires_a_canonical_separate_operation_identity(operation):
    from src.agentauth.github_operations import OperationRefusedError

    # This fixture happens to contain no a-f letters; add a noncanonical case.
    if operation == OPERATION.upper():
        operation = "AAAAAAAA-0000-4000-8000-000000000001"
    with pytest.raises(OperationRefusedError):
        provider.task_publication_branch(TASK, operation)
