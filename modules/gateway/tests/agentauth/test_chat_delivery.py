import asyncio
import importlib.util
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from fastapi import HTTPException

from src.agentauth import chat_delivery
from src.agentauth.chat_delivery import protected_delivery
from src.agentauth.chat_event_journal import ChatEventJournal
from src.agentauth.chat_stream_journal import append_stream_event
from tests.agentauth import test_chat_model_execution as execution_fixtures

client = execution_fixtures.client
model = execution_fixtures.model
retained_input_table = execution_fixtures.retained_input_table
runtime = execution_fixtures.runtime
store = execution_fixtures.store
sts = execution_fixtures.sts
OWNER = '["tenant","tenant","team","human","webchat"]'
GENERATION = 1_700_000_000
ROUTING = {
    "channel": "webchat",
    "org_id": "tenant",
    "team_id": "team",
    "user_id": "human",
    "task_id": "task-a",
    "thread_id": "thread-a",
    "owner_principal": OWNER,
    "session_generation": GENERATION,
}
TEXT = {"type": "text_delta", "index": 0, "text": "Owner-only reply 😀"}


@pytest.fixture(autouse=True)
def protected_root(monkeypatch):
    prepare = execution_fixtures.prepare
    monkeypatch.setattr(execution_fixtures, "prepare", lambda runtime, **changes: prepare(runtime, **{**ROUTING, **changes}))


@pytest.fixture
def transport(runtime, monkeypatch):
    sessions = boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="owner-delivery-sessions",
        KeySchema=[{"AttributeName": "session_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "session_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    row = {
        "session_id": "session-a",
        "owner_principal": OWNER,
        "created_at": GENERATION,
        "channel": "webchat",
        "expires_at": int(time.time()) + 300,
        "threads": {"thread-a": {"processing_task_id": "task-a"}},
        "connection_id": "owner-connection",
    }
    sessions.put_item(Item=row)
    queue = Mock()
    queue.send_message.return_value = {"MessageId": "accepted"}
    queue_url = "https://sqs.us-east-1.amazonaws.com/123456789012/responses.fifo"
    monkeypatch.setattr(chat_delivery, "response_transport", lambda: (queue, queue_url, sessions))
    return SimpleNamespace(client=queue, sessions=sessions, row=row, url=queue_url)


async def invoke(model, **changes):
    return await model.client.post(
        "/v1/chat/model/invoke",
        json={
            "run_id": "run-user",
            "session_id": "session-a",
            "operation_id": "call-1",
            "request": execution_fixtures.REQUEST,
            "deliver_response": True,
            **changes,
        },
    )


def streaming_provider(model):
    result = model.provider.return_value

    async def provider(**kwargs):
        await kwargs["on_event"](TEXT)
        return result

    model.provider.side_effect = provider


async def test_owner_turn_uses_registered_routing_and_existing_websocket_transport(model, transport):
    streaming_provider(model)
    result = await invoke(model)
    assert result.status_code == 200 and result.json()["reservation_status"] == "settled"
    calls = transport.client.send_message.call_args_list
    envelopes = [json.loads(call.kwargs["MessageBody"]) for call in calls]
    assert [value["event"]["event_type"] for value in envelopes] == ["RUN_STARTED", "TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT"]
    assert [value["event"]["stream_sequence"] for value in envelopes] == [0, 1, 2]
    assert all(
        value["task_id"] == "task-a" and value["owner_principal"] == OWNER and value["session_generation"] == GENERATION for value in envelopes
    )
    assert all(value["strict_delivery"] is True and "connection_id" not in value and "channel_metadata" not in value for value in envelopes)
    assert all(call.kwargs["QueueUrl"] == transport.url and call.kwargs["MessageGroupId"] == "session-a" for call in calls)
    assert len({call.kwargs["MessageDeduplicationId"] for call in calls}) == 3
    assert "RUN_FINISHED" not in json.dumps(envelopes)
    spec = importlib.util.spec_from_file_location(
        "scoped_chat_websocket_fixture",
        Path(__file__).resolve().parents[4] / "modules/agent-factory/gateway/lambdas/response/routers/websocket.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    router = module.WebSocketRouter("https://websocket.example.test", transport.sessions)
    router._client = Mock()
    for envelope in envelopes:
        metadata = {**envelope, "response_type": "ag_ui", "ag_ui_payload": envelope["event"]}
        assert router.route(json.dumps(envelope["event"]), metadata, envelope["task_id"])
    sent = router._client.post_to_connection.call_args_list
    assert all(call.kwargs["ConnectionId"] == "owner-connection" for call in sent)
    assert json.loads(sent[-1].kwargs["Data"])["event"]["delta"] == TEXT["text"]
    assert (await invoke(model)).json() == result.json()
    assert transport.client.send_message.call_count == 3
    model.provider.assert_awaited_once()
    model.service.usage_writer.assert_awaited_once()


async def test_summarization_stays_private(model, transport):
    streaming_provider(model)
    result = await invoke(model, deliver_response=False)
    assert result.status_code == 200 and result.json()["status"] == "confirmed"
    transport.client.send_message.assert_not_called()


@pytest.mark.parametrize(
    "changed",
    [{"owner_principal": "other"}, {"created_at": GENERATION + 1}, {"expires_at": 1}, {"threads": {"thread-a": {"processing_task_id": "other"}}}],
)
async def test_stale_or_foreign_owner_session_refused_before_inference(model, transport, changed):
    transport.sessions.put_item(Item={**transport.row, **changed})
    result = await invoke(model)
    assert result.status_code == 404
    model.provider.assert_not_awaited()
    transport.client.send_message.assert_not_called()


@pytest.mark.parametrize("changed", [{"owner_principal": "other"}, {"created_at": GENERATION + 1}])
async def test_rebinding_during_inference_never_redirects_output(model, transport, changed):
    async def provider(**kwargs):
        transport.sessions.put_item(Item={**transport.row, **changed})
        await kwargs["on_event"](TEXT)

    model.provider.side_effect = provider
    result = await invoke(model)
    assert result.json()["status"] == "unknown" and result.json()["reservation_status"] == "unknown"
    transport.client.send_message.assert_not_called()
    model.service.usage_writer.assert_not_awaited()


@pytest.mark.parametrize("key", ["connection_id", "owner_principal", "session_generation", "task_id", "principal"])
async def test_sandbox_cannot_choose_delivery_fields(model, transport, key):
    assert (await invoke(model, **{key: "forged"})).status_code == 422
    model.provider.assert_not_awaited()
    transport.client.send_message.assert_not_called()


async def test_mutated_protected_routing_fails_integrity_check(model, transport):
    store = model.runtime[1].store
    raw = store._read("TENANT#tenant", "EXEC#run-user")
    modified = json.loads(raw["chat_delivery"]["S"])
    modified["task_id"] = "forged"
    store.client.update_item(
        TableName=store.table,
        Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": "EXEC#run-user"}},
        UpdateExpression="SET chat_delivery = :delivery",
        ExpressionAttributeValues={":delivery": {"S": json.dumps(modified)}},
    )
    result = await invoke(model)
    assert result.status_code in {404, 503}
    model.provider.assert_not_awaited()
    transport.client.send_message.assert_not_called()


async def test_ambiguous_queue_handoff_is_not_retried_or_accounted_as_zero(model, transport):
    streaming_provider(model)
    transport.client.send_message.side_effect = RuntimeError("private transport detail")
    result = await invoke(model)
    receipt = result.json()
    assert receipt["status"] == "unknown" and receipt["reservation_status"] == "unknown"
    assert receipt["automatic_replay_permitted"] is False
    assert "private" not in result.text
    assert (await invoke(model)).json() == receipt
    transport.client.send_message.assert_called_once()
    model.provider.assert_awaited_once()
    replay = stream_replay(model)
    assert [event["sequence"] for event in replay["events"]] == [1]
    assert replay["events"][0]["payload"]["event"]["event_type"] == "RUN_STARTED"


def stream_replay(model):
    return ChatEventJournal(model.runtime[2]).replay(
        session_id="session-a",
        owner=("tenant", "team", "human"),
        generation=GENERATION,
        cursor=None,
        limit=100,
        now=int(time.time()),
    )


async def test_stream_commits_before_transport_and_survives_new_reader(model, transport):
    streaming_provider(model)

    def send(**kwargs):
        payload = json.loads(kwargs["MessageBody"])
        stored = stream_replay(model)["events"][-1]
        assert payload["event"].pop("event_cursor") == stored["cursor"]
        assert stored["payload"] == payload
        return {"MessageId": "accepted"}

    transport.client.send_message.side_effect = send
    assert (await invoke(model)).status_code == 200
    assert [event["sequence"] for event in stream_replay(model)["events"]] == [1, 2, 3]


async def test_lost_stream_storage_reply_preserves_event_without_replaying_model(model, transport, monkeypatch):
    streaming_provider(model)
    store = model.runtime[1].store
    transact = store.client.transact_write_items

    def lose_response(**kwargs):
        response = transact(**kwargs)
        if any(item.get("Put", {}).get("Item", {}).get("SK") == {"S": "output-state"} for item in kwargs["TransactItems"]):
            raise EndpointConnectionError(endpoint_url="https://storage.example.test")
        return response

    monkeypatch.setattr(store.client, "transact_write_items", lose_response)
    response = await invoke(model)
    assert response.json()["status"] == "unknown"
    assert len(stream_replay(model)["events"]) == 1
    assert (await invoke(model)).json() == response.json()
    model.provider.assert_awaited_once()
    transport.client.send_message.assert_not_called()


@pytest.mark.parametrize("field", ["tenant_id", "team_id", "user_id", "session_id", "run_id"])
async def test_foreign_stream_delivery_cannot_append_to_journal(model, field):
    authority = model.runtime[1]
    delivery = chat_delivery.load_delivery(authority, model.launch).model_copy(update={field: "other"})
    with pytest.raises(chat_delivery.ChatAuthorizationRefusedError):
        append_stream_event(authority, model.launch, delivery, "foreign", {}, now=int(time.time()))
    assert stream_replay(model)["reason"] == "journal_unavailable"


@pytest.mark.parametrize("race", ["lease", "abort_command_id", "chat_turn_sealed"])
async def test_changed_authority_during_journal_commit_cannot_persist_or_send(model, transport, monkeypatch, race):
    streaming_provider(model)
    store = model.runtime[1].store
    transact = store.client.transact_write_items
    raced = False

    def replace(**kwargs):
        nonlocal raced
        if not raced and any(item.get("Put", {}).get("Item", {}).get("SK") == {"S": "output-state"} for item in kwargs["TransactItems"]):
            raced = True
            if race == "lease":
                model.runtime[2].update_item(
                    Key={"PK": "session#session-a", "SK": "header"},
                    UpdateExpression="SET chatLease.generation = :new",
                    ExpressionAttributeValues={":new": 2},
                )
            else:
                store.client.update_item(
                    TableName=store.table,
                    Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": "EXEC#run-user"}},
                    UpdateExpression="SET #field = :value",
                    ExpressionAttributeNames={"#field": race},
                    ExpressionAttributeValues={":value": {"S": "changed"}},
                )
        return transact(**kwargs)

    monkeypatch.setattr(store.client, "transact_write_items", replace)
    response = await invoke(model)
    assert raced
    if race == "lease":
        assert response.status_code == 404
    else:
        assert response.json()["status"] == "unknown"
    assert stream_replay(model)["reason"] == "journal_unavailable"
    transport.client.send_message.assert_not_called()


async def test_ndjson_path_also_relays_before_returning_receipt(model, transport):
    async def provider(**kwargs):
        await kwargs["on_event"](TEXT)
        assert transport.client.send_message.call_count == 3
        model.service.usage_writer.assert_not_awaited()
        return model.provider.return_value

    model.provider.side_effect = provider
    model.client.headers["Accept"] = "application/x-ndjson"
    response = await invoke(model)
    frames = [json.loads(line) for line in response.text.splitlines()]
    assert frames[0]["type"] == "text_delta" and frames[-1]["receipt"]["reservation_status"] == "settled"
    assert transport.client.send_message.call_count == 3


def test_registration_rejects_inconsistent_owner_and_keeps_canonical_identity():
    envelope = {**ROUTING, "message_id": "run-a", "session_id": "session-a", "tenant_id": "tenant"}
    retained = json.loads(protected_delivery(envelope, "canonical-human", "")["S"])
    # The comparison fields are the canonical owner tuple admission binds; the
    # intake routing key the response Lambda needs is kept exactly as supplied.
    assert (retained["user_id"], retained["team_id"]) == ("canonical-human", "")
    assert retained["owner_principal"] == OWNER
    with pytest.raises(ValueError):
        protected_delivery({**envelope, "owner_principal": "forged"}, "human", "team")


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"team_id": "intake-team"}, "team_id"),
        ({"team_id": ""}, "team_id"),
        ({"user_id": "other"}, "user_id"),
        ({"user_id": "other", "team_id": "intake-team"}, "user_id,team_id"),
        ({"session_id": "other-session"}, "session_id"),
    ],
)
def test_owner_delivery_refusal_names_only_the_differing_fields(model, changes, named):
    launch = model.launch.model_copy(update=changes)
    with pytest.raises(chat_delivery.ChatAuthorizationRefusedError, match=rf"^chat owner delivery mismatch: {named}$"):
        chat_delivery.load_delivery(model.runtime[1], launch)
    registered = chat_delivery.load_delivery(model.runtime[1], model.launch)
    assert registered.team_id == "team"
    with pytest.raises(chat_delivery.ChatAuthorizationRefusedError, match=rf"^chat stream delivery changed: {named}$"):
        append_stream_event(model.runtime[1], launch, registered, "foreign", {}, now=int(time.time()))


async def test_large_text_is_split_into_bounded_browser_frames(model, transport):
    async def provider(**kwargs):
        await kwargs["on_event"]({**TEXT, "text": "😀" * 16_384})
        return model.provider.return_value

    model.provider.side_effect = provider
    assert (await invoke(model)).json()["status"] == "confirmed"
    payloads = [call.kwargs["MessageBody"] for call in transport.client.send_message.call_args_list]
    assert all(len(payload.encode()) < 24 * 1024 for payload in payloads)
    assert "".join(json.loads(payload)["event"].get("delta", "") for payload in payloads) == "😀" * 16_384


@pytest.mark.parametrize(
    "queue",
    [
        "",
        "__CHAT_RESPONSE_QUEUE_URL__",
        "http://sqs.us-east-1.amazonaws.com/123456789012/responses.fifo",
        "https://attacker.example.test/responses.fifo",
        "https://sqs.us-east-1.amazonaws.com/123456789012/tasks",
    ],
)
def test_transport_configuration_fails_closed_without_client_creation(monkeypatch, queue):
    chat_delivery.response_transport.cache_clear()
    monkeypatch.setenv("ADP_CHAT_RESPONSE_QUEUE_URL", queue)
    monkeypatch.setattr(chat_delivery, "_get_sessions_table", lambda: Mock())
    factory = Mock()
    monkeypatch.setattr(chat_delivery.boto3, "client", factory)
    with pytest.raises(chat_delivery.ChatAuthorizationUnavailableError, match="unconfigured"):
        chat_delivery.response_transport()
    factory.assert_not_called()


def test_transport_requires_session_store_and_has_no_automatic_queue_retry(monkeypatch):
    chat_delivery.response_transport.cache_clear()
    queue = "https://sqs.us-east-1.amazonaws.com/123456789012/responses.fifo"
    monkeypatch.setenv("ADP_CHAT_RESPONSE_QUEUE_URL", queue)
    monkeypatch.setattr(chat_delivery, "_get_sessions_table", lambda: None)
    factory = Mock()
    monkeypatch.setattr(chat_delivery.boto3, "client", factory)
    with pytest.raises(chat_delivery.ChatAuthorizationUnavailableError, match="unconfigured"):
        chat_delivery.response_transport()
    factory.assert_not_called()
    sessions = Mock()
    monkeypatch.setattr(chat_delivery, "_get_sessions_table", lambda: sessions)
    try:
        assert chat_delivery.response_transport() == (factory.return_value, queue, sessions)
        assert factory.call_args.kwargs["config"].retries == {"total_max_attempts": 1}
        assert factory.call_args.kwargs["region_name"] == "us-east-1"
    finally:
        chat_delivery.response_transport.cache_clear()


async def test_reported_evidence_is_attached_to_the_streamed_reply_as_an_ag_ui_custom_event(model, transport):
    """#8113: the sandbox's source coverage reaches the owner's screen with the message it describes."""
    evidence = {
        "status": "partial",
        "observed_at": "2026-10-04T12:00:00Z",
        "coverage": [{"source": "platform___my_work_items:github.work_items", "status": "partial", "reason": "repository_page_limit"}],
        "sources": [{"label": "acme/widgets#14", "url": "https://github.com/acme/widgets/issues/14"}],
        "has_more": True,
    }
    streaming_provider(model)
    assert (await invoke(model, evidence={**evidence, "status": "guessed"})).status_code == 422
    assert (await invoke(model, deliver_response=False, evidence=evidence)).status_code == 200
    transport.client.send_message.assert_not_called()
    result = await invoke(model, operation_id="call-2", evidence=evidence)
    assert result.status_code == 200, result.text
    envelopes = [json.loads(call.kwargs["MessageBody"]) for call in transport.client.send_message.call_args_list]
    assert [value["event"]["event_type"] for value in envelopes] == ["RUN_STARTED", "TEXT_MESSAGE_START", "CUSTOM", "TEXT_MESSAGE_CONTENT"]
    custom = envelopes[2]["event"]
    assert custom["name"] == "answer_evidence"
    assert custom["value"] == {"messageId": envelopes[1]["event"]["messageId"], "evidence": evidence}
    assert [value["event"]["stream_sequence"] for value in envelopes] == [0, 1, 2, 3]


async def test_product_claim_citations_are_bounded_and_delivered_with_the_answer(model, transport, monkeypatch):
    from src.agentauth import chat_model

    checked = []

    @asynccontextmanager
    async def release(_authority, _launch, _db, answer):
        checked.append(answer)
        yield

    monkeypatch.setattr(chat_model, "product_answer_release", release)
    answer = {
        "sections": [
            {
                "title": "Evidence",
                "claims": [
                    {
                        "text": "The guide requires a review.",
                        "citation_id": "a" * 64,
                        "source_id": "guide-one",
                        "kind": "guide",
                        "native_revision": "guide-rev-4",
                        "analyzed_revision": "guide-rev-4",
                        "evidence": [{"version_id": "guide-rev-4", "start": 0, "end": 20}],
                        "corrections": [{"revision": 2, "effective": {"correction": "Updated review"}, "conflicting_inference": True}],
                    }
                ],
            }
        ],
        "coverage": {"status": "partial", "missing_sources": ["service"], "unavailable_services": []},
        "mixed_revisions": [],
        "truncation": {"truncated": False},
    }
    evidence = {
        "status": "partial",
        "product_answer": answer,
        "coverage": [
            {"source": "knowledge___explain:product_context", "status": "partial"},
        ],
    }
    streaming_provider(model)
    missing_reference = {**answer, "sections": [{"claims": [{**answer["sections"][0]["claims"][0], "evidence": [{}]}]}]}
    assert (await invoke(model, evidence={**evidence, "product_answer": missing_reference})).status_code == 422
    assert (
        await invoke(
            model,
            evidence={
                **evidence,
                "product_answer": {
                    **answer,
                    "sections": [
                        {"claims": [{**answer["sections"][0]["claims"][0], "text": "x" * 24_001}]},
                    ],
                },
            },
        )
    ).status_code == 422
    transport.client.send_message.assert_not_called()
    unicode_answer = {**answer, "sections": [{"claims": [{**answer["sections"][0]["claims"][0], "text": "é" * 5000}]}]}
    assert (await invoke(model, deliver_response=False, evidence={**evidence, "product_answer": unicode_answer})).status_code == 200
    result = await invoke(model, operation_id="product-evidence", evidence=evidence)
    assert result.status_code == 200, result.text
    envelopes = [json.loads(call.kwargs["MessageBody"]) for call in transport.client.send_message.call_args_list]
    event = next(item["event"] for item in envelopes if item["event"]["event_type"] == "CUSTOM")
    assert event["name"] == "answer_evidence"
    assert event["value"]["evidence"]["product_answer"]["sections"][0]["claims"][0]["evidence"] == answer["sections"][0]["claims"][0]["evidence"]
    assert event["value"]["evidence"]["product_answer"]["coverage"]["status"] == "partial"
    start = next(item["event"] for item in envelopes if item["event"]["event_type"] == "TEXT_MESSAGE_START")
    assert event["value"]["messageId"] == start["messageId"]
    assert len(checked) == 2
    followup = await invoke(model, operation_id="retained-product-evidence", deliver_response=False)
    assert followup.status_code == 200, followup.text
    assert len(checked) == 3
    assert [claim.text for claim in checked[-1].sections[0].claims] == ["é" * 5000, "The guide requires a review."]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("revoke_after_pause", [False, True])
async def test_product_claims_wait_for_current_sources_before_release(model, transport, monkeypatch, stream, revoke_after_pause):
    from src.agentauth import chat_product_release
    from src.agentauth.chat_model_stream import MEDIA_TYPE
    from src.knowledge import product_explain

    answer = {
        "sections": [
            {
                "claims": [
                    {
                        "text": "Revoked source claim",
                        "citation_id": "a" * 64,
                        "source_id": "source-a",
                        "kind": "repository",
                        "native_revision": "rev-1",
                        "analyzed_revision": "rev-1",
                        "evidence": [{"ref": "https://example.test/source-a"}],
                    }
                ]
            }
        ],
        "coverage": {"status": "complete"},
        "truncation": {"truncated": False},
    }
    evidence = {"status": "ok", "product_answer": answer}
    first_delta = asyncio.Event()
    continue_generation = asyncio.Event()
    revoked = False
    checked = []
    provider_result = model.provider.return_value
    answer_text = "Revoked source claim https://example.test/source-a\n" + "Résumé 😀\n" * 700

    async def provider(**kwargs):
        await kwargs["on_event"]({"type": "text_delta", "index": 0, "text": "Revoked source claim"})
        first_delta.set()
        await continue_generation.wait()
        # Providers may split a long answer into hundreds of tiny fragments.
        remaining = answer_text[len("Revoked source claim") :]
        fragment_size = 29
        assert len(range(0, len(remaining), fragment_size)) >= 200
        for offset in range(0, len(remaining), fragment_size):
            await kwargs["on_event"]({"type": "text_delta", "index": 0, "text": remaining[offset : offset + fragment_size]})
        return provider_result

    async def contexts():
        yield object()

    async def verify(answer, _context_db, _gateway_db, _actor, product_id):
        assert answer.sections[0].claims[0].text == "Revoked source claim"
        assert product_id == "product-a"
        checked.append(True)
        if revoked:
            raise HTTPException(404, "Product evidence is no longer available")

    monkeypatch.setattr(chat_product_release, "get_agent_context_db", contexts)
    monkeypatch.setattr(
        chat_product_release,
        "owner_tools",
        AsyncMock(
            return_value=SimpleNamespace(
                offered=["knowledge___explain"],
                owner_id="human",
            )
        ),
    )
    monkeypatch.setattr(chat_product_release, "bound_product", AsyncMock(return_value="product-a"))
    monkeypatch.setattr(chat_product_release, "stored_product_actor", AsyncMock(return_value=SimpleNamespace(org_id="tenant")))
    monkeypatch.setattr(product_explain, "verify_answer_current", verify)
    # This scenario changes Product source visibility while model authority stays
    # fixed. Keep the real provider loop, but avoid hundreds of repeated emulator
    # reads for that fixed authority. Route entry, provider boundaries and delivery
    # still use the real checks; per-delta and silent-provider revocation have
    # separate tests in test_chat_model_execution.py.
    provider_authorize = AsyncMock(return_value=None)
    invoke_provider = model.service._invoke

    async def invoke_with_fixed_authority(*, authorize, **kwargs):
        await authorize()
        result = await invoke_provider(authorize=provider_authorize, **kwargs)
        await authorize()
        return result

    monkeypatch.setattr(model.service, "_invoke", invoke_with_fixed_authority)
    model.provider.side_effect = provider
    body = {
        "run_id": "run-user",
        "session_id": "session-a",
        "operation_id": "revoked-product",
        "request": execution_fixtures.REQUEST,
        "deliver_response": True,
        "evidence": evidence,
    }
    # A readiness timeout or failed assertion must drain the request before
    # the fixture closes its database; otherwise a later case can hang during
    # event-loop cleanup with the previous request still holding connections.
    async with asyncio.TaskGroup() as requests:
        request = requests.create_task(
            model.client.post(
                "/v1/chat/model/invoke",
                json=body,
                headers={"Accept": MEDIA_TYPE} if stream else None,
            )
        )
        try:
            async with asyncio.timeout(5):
                await first_delta.wait()
            transport.client.send_message.assert_not_called()
            revoked = revoke_after_pause
        finally:
            continue_generation.set()
    response = request.result()
    if revoke_after_pause:
        if stream:
            frames = [json.loads(line) for line in response.text.splitlines()]
            assert [frame["type"] for frame in frames] == ["error"]
            assert frames[0]["code"] == "denied"
        else:
            assert response.status_code == 404, response.text
        transport.client.send_message.assert_not_called()
        assert "Revoked source claim" not in response.text
        assert "https://example.test/source-a" not in response.text
    else:
        assert response.status_code == 200, response.text
        if stream:
            frames = [json.loads(line) for line in response.text.splitlines()]
            assert frames[-1]["type"] == "receipt"
            assert "".join(frame["text"] for frame in frames[:-1]) == answer_text
        events = [json.loads(call.kwargs["MessageBody"])["event"] for call in transport.client.send_message.call_args_list]
        deltas = [event["delta"] for event in events if event["event_type"] == "TEXT_MESSAGE_CONTENT"]
        assert "".join(deltas) == answer_text
        assert len(deltas) == (len(answer_text) + 1023) // 1024
        assert all(len(delta) <= 1024 for delta in deltas)
        assert [event["stream_sequence"] for event in events] == list(range(len(events)))
    assert provider_authorize.await_count >= 200
    model.provider.assert_awaited_once()
    assert checked == [True]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("retained_tools", [False, True])
@pytest.mark.parametrize("revocation", ["before", "during", "none"])
async def test_followup_revalidates_retained_product_sources_without_new_evidence(
    model,
    transport,
    monkeypatch,
    stream,
    retained_tools,
    revocation,
):
    from src.agentauth import chat_data_routes, chat_product_release
    from src.agentauth.chat_model_stream import MEDIA_TYPE
    from src.knowledge import product_explain

    claim_text = "Source A deploys in stages"
    source_url = "https://example.test/source-a"
    answer = {
        "sections": [
            {
                "claims": [
                    {
                        "text": claim_text,
                        "citation_id": "a" * 64,
                        "source_id": "source-a",
                        "kind": "repository",
                        "native_revision": "rev-1",
                        "analyzed_revision": "rev-1",
                        "evidence": [{"ref": source_url}],
                    }
                ]
            }
        ],
        "coverage": {"status": "complete"},
        "truncation": {"truncated": False},
    }
    tools = AsyncMock(return_value=SimpleNamespace(offered=["knowledge___explain"], owner_id="human"))
    retrieved = AsyncMock(return_value={"tool": "knowledge___explain", "receipt_id": "receipt-a", "status": "confirmed", "result": answer})
    monkeypatch.setattr(chat_data_routes, "owner_tools", tools)
    monkeypatch.setattr(chat_data_routes, "execute_platform_tool", retrieved)
    monkeypatch.setattr(chat_product_release, "owner_tools", tools)
    monkeypatch.setattr(chat_product_release, "bound_product", AsyncMock(return_value="product-a"))
    monkeypatch.setattr(chat_product_release, "stored_product_actor", AsyncMock(return_value=SimpleNamespace(org_id="tenant")))

    async def contexts():
        yield object()

    revoked = False
    checked = []

    async def verify(cited, _context_db, _gateway_db, _actor, product_id):
        assert product_id == "product-a"
        assert cited.sections[0].claims[0].text == claim_text
        checked.append(True)
        if revoked:
            raise HTTPException(404, "Product evidence is no longer available")

    monkeypatch.setattr(chat_product_release, "get_agent_context_db", contexts)
    monkeypatch.setattr(product_explain, "verify_answer_current", verify)
    tool_response = await model.client.post(
        "/v1/chat/data/tools/call",
        json={
            "run_id": "run-user",
            "tool": "knowledge___explain",
            "request_id": "retrieve-a",
            "arguments": {"question": "How does source A deploy?"},
        },
    )
    assert tool_response.status_code == 200, tool_response.text
    model.provider.return_value["content"] = [{"type": "text", "text": f"{claim_text} {source_url}"}]
    first = await invoke(model, operation_id="first-turn", deliver_response=False)
    assert first.status_code == 200, first.text
    prior = [{"role": "assistant", "content": f"{claim_text} {source_url}"}]
    if retained_tools:
        prior = [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "explain-a", "name": "knowledge___explain", "input": {"question": "How does source A deploy?"}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "explain-a", "content": json.dumps(tool_response.json()["result"]), "is_error": False}
                ],
            },
            *prior,
        ]
    checked.clear()
    paused, resume = asyncio.Event(), asyncio.Event()

    async def provider(**kwargs):
        await kwargs["on_event"]({"type": "text_delta", "index": 0, "text": f"{claim_text} {source_url}"})
        paused.set()
        await resume.wait()
        return model.provider.return_value

    model.provider.side_effect = provider
    revoked = revocation == "before"
    pending = asyncio.create_task(
        model.client.post(
            "/v1/chat/model/invoke",
            json={
                "run_id": "run-user",
                "session_id": "session-a",
                "operation_id": "followup-turn",
                "deliver_response": True,
                "request": {"messages": [*prior, {"role": "user", "content": "Repeat that answer"}], "max_tokens": 64},
            },
            headers={"Accept": MEDIA_TYPE} if stream else None,
        )
    )
    try:
        async with asyncio.timeout(5):
            await paused.wait()
        transport.client.send_message.assert_not_called()
        revoked = revocation != "none"
    finally:
        resume.set()
        response = await pending
    retrieved.assert_awaited_once()
    assert checked == [True]
    if revoked:
        assert claim_text not in response.text and source_url not in response.text
        transport.client.send_message.assert_not_called()
        if stream:
            frames = [json.loads(line) for line in response.text.splitlines()]
            assert len(frames) == 1
            assert frames[0]["type"] == "error" and frames[0]["code"] == "denied"
        else:
            assert response.status_code == 404, response.text
    else:
        assert response.status_code == 200, response.text
        published = " ".join(call.kwargs["MessageBody"] for call in transport.client.send_message.call_args_list)
        assert claim_text in published and source_url in published


def provenance_answer(source_id):
    return {
        "sections": [
            {
                "claims": [
                    {
                        "text": f"Claim from {source_id}",
                        "citation_id": "a" * 64,
                        "source_id": source_id,
                        "kind": "repository",
                        "native_revision": "rev-1",
                        "analyzed_revision": "rev-1",
                        "evidence": [{"ref": f"https://example.test/{source_id}"}],
                    }
                ]
            }
        ],
        "coverage": {"status": "complete"},
        "truncation": {"truncated": False},
    }


async def test_product_provenance_preserves_concurrent_sources_and_deduplicates(model, monkeypatch):
    from src.agentauth.chat_product_release import retain_product_answer, retained_product_answer

    authority = model.runtime[1]
    table = authority.context_table
    update = table.update_item
    interleaved = False

    def concurrent_update(**kwargs):
        nonlocal interleaved
        if not interleaved:
            interleaved = True
            retain_product_answer(authority, model.launch, provenance_answer("source-b"))
        return update(**kwargs)

    monkeypatch.setattr(table, "update_item", concurrent_update)
    retain_product_answer(authority, model.launch, provenance_answer("source-a"))
    retain_product_answer(authority, model.launch, provenance_answer("source-a"))
    reloaded = SimpleNamespace(context_table=boto3.resource("dynamodb", region_name="us-east-1").Table(table.name))
    retained = retained_product_answer(reloaded, model.launch)
    assert sorted(claim.source_id for claim in retained.sections[0].claims) == ["source-a", "source-b"]


@pytest.mark.parametrize("bound", ["claims", "bytes"])
async def test_product_provenance_limit_never_drops_previous_sources(model, bound):
    from src.agentauth.chat_product_release import retain_product_answer, retained_product_answer

    authority = model.runtime[1]
    answer = provenance_answer("source-a")
    if bound == "claims":
        answer["sections"][0]["claims"] = [provenance_answer(f"source-{index}")["sections"][0]["claims"][0] for index in range(50)]
        extra = provenance_answer("source-extra")
    else:
        answer["sections"][0]["claims"][0]["text"] = "a" * 15_000
        extra = provenance_answer("source-extra")
        extra["sections"][0]["claims"][0]["text"] = "b" * 15_000
    retain_product_answer(authority, model.launch, answer)
    previous = retained_product_answer(authority, model.launch)
    with pytest.raises(HTTPException) as refused:
        retain_product_answer(authority, model.launch, extra)
    assert refused.value.status_code == 409
    assert refused.value.detail["error"] == "product_context_limit"
    assert retained_product_answer(authority, model.launch) == previous


@pytest.mark.parametrize("failure", ["corrupt", "foreign", "unavailable"])
async def test_product_provenance_failures_never_reach_model_or_owner(model, transport, monkeypatch, failure):
    table = model.runtime[1].context_table
    if failure == "unavailable":
        monkeypatch.setattr(table, "get_item", Mock(side_effect=EndpointConnectionError(endpoint_url="https://example.test/store")))
    else:
        attribute, value = ("productAnswerProvenance", "invalid-json") if failure == "corrupt" else ("ownerUserId", "other-user")
        table.update_item(
            Key={"PK": "session#session-a", "SK": "header"}, UpdateExpression=f"SET {attribute} = :value", ExpressionAttributeValues={":value": value}
        )
    response = await invoke(model)
    assert response.status_code == (404 if failure == "foreign" else 503), response.text
    model.provider.assert_not_awaited()
    transport.client.send_message.assert_not_called()
