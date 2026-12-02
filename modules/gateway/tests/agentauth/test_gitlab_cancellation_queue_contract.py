"""Canonical native envelope, real admission, SQS serialization and retirement."""

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

import boto3
import pytest

from src.agentauth.bootstrap import envelope_digest
from src.agentauth.gitlab_pending_cancellation import GitlabExitedCancellation, GitlabPendingCancellation
from src.agentauth.workload import VerifiedPod
from tests.agentauth.test_external_roots import post
from tests.agentauth.test_gitlab_product_execution import product_root as product_root_fixture
from tests.agentauth.test_gitlab_product_execution import root_client as root_client_fixture
from tests.agentauth.test_gitlab_product_execution import store as store_fixture
from tests.agentauth.test_gitlab_product_execution import sts as sts_fixture

product_root = product_root_fixture
root_client = root_client_fixture
store = store_fixture
sts = sts_fixture


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("exited", [False, True])
async def test_real_admitted_message_without_note_id_can_be_retired(product_root, root_client, store, monkeypatch, exited):
    modules = Path(__file__).resolve().parents[3]
    handler = load("native_gitlab_handler_contract", modules / "agent-factory/webhook-ingress/lambda/gitlab/handler.py")
    publisher = load("native_sqs_publisher_contract", modules / "agent-factory/webhook-ingress/lambda/common/sqs_publisher.py")
    lifecycle = load("native_qualification_contract", modules / "source-control/gitlab/qualification/producer.py")
    nonce = "0123456789abcdef"
    note = "@agent-developer append one sentence\n<!-- adp-qualification:" + nonce + " -->"
    parsed = SimpleNamespace(
        project_id=7,
        project_path="group/repo",
        mention_target="developer",
        author_username="ordinary-human",
        author_name="Human",
        issue_iid=12,
        merge_request_iid=None,
        note_id=3,
        body=note,
    )
    original = handler._build_sqs_message(
        parsed,
        instance="https://gitlab.example",
        payload={"object_kind": "note", "object_attributes": {"id": 3, "created_at": datetime.now(UTC).isoformat()}},
    )
    original["message_id"] = original["correlation"]["correlation_id"]
    original["persona"] = "agent-codex-developer"
    document, table = product_root
    document["envelope"] = original
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    final = response.json()
    assert "note_id" not in final["envelope"]["payload"]["source"]
    client = boto3.client("sqs", region_name="us-east-1")
    url = client.create_queue(QueueName="canonical-contract.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    monkeypatch.setattr(publisher, "SUBMIT_QUEUE_URL", url)
    monkeypatch.setattr(publisher, "_get_sqs", lambda: client)
    # HTTP transport returns the bytes from the real authenticated admission
    # above. The publisher still executes its actual serialization/send path.
    root_transport = ModuleType("common.model_root_client")
    root_transport.RootRegistrationRefusedError = RuntimeError
    root_transport.register_model_root = lambda *args, **kwargs: final["envelope_json"]
    monkeypatch.setitem(sys.modules, "common.model_root_client", root_transport)
    message_id = publisher.publish_envelope(original, model_root={"source": "gitlab"})
    assert message_id
    if exited:
        pod = VerifiedPod("retained-pod-uid", "retained-worker", "adp-agents", "agent-authority-worker-sa", "10.1.1.1")
        store.bind(invocation_id=original["message_id"], digest=envelope_digest(final["envelope"]), pod=pod, now=datetime.now(UTC))

        def has_exited(*, name, uid):
            assert (name, uid) == (pod.name, pod.uid)
            return True

        service = GitlabExitedCancellation(store, table.name, SimpleNamespace(has_exited=has_exited))
    else:
        service = GitlabPendingCancellation(store, table.name)
    captured = service.capture("tenant", original["message_id"], "human")
    command = "d74a0f6a-f587-45cd-bd9c-303f0a6b2176"
    receipt = service.cancel(captured, {"command_id": command, "reason": "owned test stop"}, before_commit=lambda: None)
    message = client.receive_message(QueueUrl=url, AttributeNames=["All"])["Messages"][0]
    binding = {
        "instance": "https://gitlab.example",
        "project_id": 7,
        "human_id": 42,
        "tenant_id": "tenant",
        "product_id": "product",
        "adp_project_id": "project",
        "repo": "group/repo",
        "issue_iid": 12,
        "run_nonce": nonce,
    }
    lifecycle.check_cancellation_receipt(binding, receipt, invocation=original["message_id"], command_id=command, note_id=3)
    lifecycle.check_retirement_envelope(binding, receipt, message, note_id=3, note_body=note)
    assert receipt["runtime_authority_issued"] is (None if exited else False)
