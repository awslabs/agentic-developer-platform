"""Observation-only recovery requires previously captured inference evidence."""

import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from harness_jobs.execution_descriptors import parse_execution_steps
from harness_jobs.execution_plan import step_key
from superplane_executor.deployment_plan import document_digest, execution_steps
from superplane_executor.recovery_workload import observe
from superplane_executor.serving_inference import placement_document
from superplane_executor.workspace import Workspace
from test_workload_boundaries import serving_plan


@pytest.mark.parametrize(
    "fault",
    ["before_capture", "after_capture", "pod", "placement", "model", "digest", "run"],
)
async def test_serving_recovery_never_infers_from_health(monkeypatch, fault):
    lease = SimpleNamespace(
        operation_id="operation", org_id="org", workspace_id="workspace"
    )
    document = {"model_name": "fixture/model"}
    parameters = dict(
        controller_deployment_id="deployment",
        allocation_id="allocation",
        registered_spot="true",
        product_run_id="run",
        controller_request_sha256=document_digest(document),
    )
    parameters["execution_steps"] = execution_steps(
        "org", "workspace", "allocation", "provision", node_bootstrap=True
    )
    operation = SimpleNamespace(
        grant=SimpleNamespace(lease=lease),
        request=SimpleNamespace(
            action="provision", parameters=parameters, idempotency_key="request"
        ),
        job_id="job",
        plan_digest="a" * 64,
    )
    record = SimpleNamespace(**vars(lease), plan_digest=operation.plan_digest)
    steps = parse_execution_steps(parameters["execution_steps"])
    plan = serving_plan()
    plan.cluster_name = steps[0].target
    plan.node_bootstrap = {"version": 1}
    target = {"namespace": "fixture"}
    workspace = Workspace("/unused", "https://fixture.invalid")
    objects = workspace.objects(operation, target, plan)
    calls = [
        dict(
            operation_id="operation",
            org_id="org",
            workspace_id="workspace",
            job_id="job",
            allocation_id="allocation",
            provider="aws",
            operation_kind=step.operation_kind,
            target=step.target,
            idempotency_key=step_key(record, step),
            attempt_id="attempt",
            fence_token=1,
        )
        for step in steps
    ]
    creating = calls[4]
    observed = [
        {**obj, "metadata": {**obj["metadata"], "uid": "uid-" + obj["kind"]}}
        for obj in objects
    ]
    references = [
        {"provider_reference": workspace.reference(obj["kind"], obj)}
        for obj in observed
    ]
    submissions = []
    for obj in objects:
        body = json.dumps(obj, sort_keys=True, separators=(",", ":"))
        submissions.append(
            dict(
                allocation_id="allocation",
                plan_digest=operation.plan_digest,
                step_key=creating["idempotency_key"],
                attempt_id="attempt",
                fence_token=1,
                kind=obj["kind"],
                namespace=target["namespace"],
                name=obj["metadata"]["name"],
                body=body,
                body_sha256=hashlib.sha256(body.encode()).hexdigest(),
            )
        )
    placement = (
        "cluster",
        "pod-uid",
        "node",
        "node-uid",
        "provider",
        "account",
        "region",
        "zone",
        "instance",
    )
    result = dict(
        pod_uid="pod-uid",
        placement_json=placement_document(placement),
        product_run_id="run",
        model_name="fixture/model",
        content="answer",
        sha256=hashlib.sha256(b"answer").hexdigest(),
    )
    if fault in {"pod", "placement", "model", "digest", "run"}:
        result[
            {
                "pod": "pod_uid",
                "placement": "placement_json",
                "model": "model_name",
                "digest": "sha256",
                "run": "product_run_id",
            }[fault]
        ] = "changed"
    reads = []

    class Connection:
        async def fetchrow(self, query, *args):
            if "harness_provider_call_intent" in query:
                return creating
            assert "controller_serving_results" in query
            assert args == (
                "operation",
                "org",
                "workspace",
                "allocation",
                "a" * 64,
                "deployment",
                "uid-Deployment",
            )
            reads.append(args)
            return None if fault == "before_capture" else result

        async def fetch(self, query, *args):
            if "harness_allocation_resource" in query:
                return references
            assert "controller_workload_submissions" in query
            return submissions

        async def fetchval(self, query, *args):
            assert "FROM deployments" in query
            assert args == ("deployment", "org", "workspace", "request")
            return json.dumps(document)

    @asynccontextmanager
    async def acquire():
        yield Connection()

    async def request(operation, target, method, path):
        assert method == "GET"
        matches = [
            obj
            for obj in observed
            if workspace.path(target, obj["kind"], obj["metadata"]["name"]) == path
        ]
        assert len(matches) == 1
        return httpx.Response(200, json=matches[0])

    async def ready(*args, verify_placement, **kwargs):
        for _ in range(2):
            await verify_placement({"metadata": {"uid": "pod-uid"}})
        return True

    workspace.request = request
    workspace.workload_ready = ready
    provider = SimpleNamespace(
        workspace=workspace,
        execution_pool=SimpleNamespace(acquire=acquire),
        domain_pool=SimpleNamespace(acquire=acquire),
        verify_pod_allocation=AsyncMock(return_value=placement),
    )
    monkeypatch.setattr(
        "superplane_executor.node_command_inventory.require_completed", AsyncMock()
    )
    actual = await observe(provider, operation, target, plan, calls[5], AsyncMock())
    assert actual == ("succeeded" if fault == "after_capture" else "unknown", None)
    assert len(reads) == 1
