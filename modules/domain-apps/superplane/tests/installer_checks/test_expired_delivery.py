import asyncio
import json

import pytest

from installation.expired_delivery import drain

IDENTITY = dict(org_id="org", workspace_id="workspace", operation_id="operation")


def message(key, **changes):
    envelope = dict(message_id=key, domain_operation={**IDENTITY, **changes})
    return dict(MessageId=key, ReceiptHandle="handle-" + key, Body=json.dumps(envelope))


def execute(messages, *, fail=None, proven_ids=("old",), **limits):
    events = []
    batches = [messages, []]

    async def proven(envelope):
        if fail == "proof":
            raise RuntimeError("proof unavailable")
        return envelope["message_id"] in proven_ids

    def record(key, digest, invocation, phase):
        events.append((phase, key))
        assert len(digest) == 64 and invocation == key
        if fail == phase:
            raise RuntimeError(phase)

    def ack(handle):
        events.append(("delete", handle))
        if fail == "delete":
            raise RuntimeError("unknown delete outcome")

    def release(handle):
        events.append(("release", handle))
        if fail == "release":
            raise RuntimeError("visibility unavailable")

    async def run():
        return await drain(
            receive=lambda count: batches.pop(0),
            proven=proven,
            record=record,
            acknowledge=ack,
            release=release,
            identity=IDENTITY,
            **limits,
        )

    return events, run


def test_only_exact_proven_old_delivery_deleted():
    events, run = execute(
        [message("old"), message("fresh"), message("other", workspace_id="other")]
    )
    result = asyncio.run(run())
    assert result == dict(examined=3, acknowledged=1, retained=2)
    assert events == [
        ("intended", "old"),
        ("delete", "handle-old"),
        ("acknowledged", "old"),
        ("release", "handle-fresh"),
        ("release", "handle-other"),
    ]


@pytest.mark.parametrize("failure", ["proof", "intended", "delete"])
def test_failure_releases_every_held_message(failure):
    events, run = execute([message("old"), message("fresh")], fail=failure)
    with pytest.raises(RuntimeError):
        asyncio.run(run())
    assert events[-2:] == [("release", "handle-old"), ("release", "handle-fresh")]
    if failure != "delete":
        assert not any(kind == "delete" for kind, _ in events)


def test_receipt_failure_after_delete_keeps_original_intent():
    events, run = execute([message("old"), message("fresh")], fail="acknowledged")
    with pytest.raises(RuntimeError):
        asyncio.run(run())
    assert events == [
        ("intended", "old"),
        ("delete", "handle-old"),
        ("acknowledged", "old"),
        ("release", "handle-fresh"),
    ]


def test_release_failure_still_releases_rest():
    events, run = execute([message("fresh"), message("other")], fail="release")
    with pytest.raises(RuntimeError, match="release 2 retained"):
        asyncio.run(run())
    assert events == [("release", "handle-fresh"), ("release", "handle-other")]


def test_malformed_body_retained():
    malformed = message("bad")
    malformed["Body"] = "not-json"
    events, run = execute([malformed])
    assert asyncio.run(run())["acknowledged"] == 0
    assert events == [("release", "handle-bad")]


@pytest.mark.parametrize(
    "limits", [dict(max_messages=501), dict(max_seconds=121), dict(max_messages=0)]
)
def test_unbounded_rejected(limits):
    events, run = execute([], **limits)
    with pytest.raises(ValueError):
        asyncio.run(run())
    assert not events


@pytest.mark.parametrize("seconds", [0, 30, 300])
def test_finite_visibility_only_applies_to_selected_operation(seconds):
    from installation.expired_delivery import retained_visibility

    assert retained_visibility(message("fresh"), IDENTITY, seconds) == seconds
    assert (
        retained_visibility(message("other", workspace_id="other"), IDENTITY, seconds)
        == 0
    )
    assert retained_visibility(dict(Body="invalid"), IDENTITY, seconds) == 0
    assert retained_visibility(dict(Body="[]"), IDENTITY, seconds) == 0


@pytest.mark.parametrize("seconds", [-1, 301, True, 1.5])
def test_maintenance_refuses_unbounded_visibility_before_owner_io(seconds):
    from installation.expired_delivery import maintain

    with pytest.raises((ValueError, SystemExit)):
        asyncio.run(
            maintain(
                None,
                None,
                None,
                None,
                None,
                proof_batch=None,
                read_kube=None,
                retained_visibility_seconds=seconds,
            )
        )
