"""Versioned frame assembly, including actual JS bridge/Python host parity."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.task_model_input import ModelInputTransfer, POLICY
from lib.task_protocol import MAX_FRAME_BYTES, TaskProtocolError, validate_child_frame

TASK = "tsk_" + str(uuid.uuid4())


def request(size=139067):
    text = "évidence:" + "x" * size
    return {
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": text[offset : offset + 16000]}
                    for offset in range(0, len(text), 16000)
                ],
            }
        ],
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 64,
    }


def frames(value=None, raw=None):
    raw = (
        raw
        if raw is not None
        else json.dumps(value or request(), ensure_ascii=False, separators=(",", ":")).encode()
    )
    turn = str(uuid.uuid4())
    manifest = {"total_bytes": len(raw), "content_sha256": hashlib.sha256(raw).hexdigest()}
    common = {"protocol_version": 1, "task_id": TASK, "turn_id": turn}
    chunks = [
        {
            **common,
            "request_id": str(uuid.uuid4()),
            "type": "model.input.chunk",
            **manifest,
            "sequence": offset // 32768 + 1,
            "data_base64": base64.b64encode(raw[offset : offset + 32768]).decode(),
            "last": offset + 32768 >= len(raw),
        }
        for offset in range(0, len(raw), 32768)
    ]
    commit = {
        **common,
        "request_id": str(uuid.uuid4()),
        "type": "model.request",
        "responses_transfer": manifest,
    }
    return chunks, commit


def test_large_request_preserves_all_bytes_under_unchanged_physical_limit():
    source = request()
    chunks, commit = frames(source)
    transfer = ModelInputTransfer(POLICY)
    assert len(chunks) > 1
    for frame in chunks:
        assert len(json.dumps(frame).encode()) + 1 <= MAX_FRAME_BYTES
        transfer.accept(validate_child_frame(frame, TASK))
    assert transfer.commit(commit)["responses_request"] == source
    assert transfer.active is None
    with pytest.raises(TaskProtocolError):
        transfer.commit(commit)
    with pytest.raises(TaskProtocolError):
        transfer.accept(chunks[0])


@pytest.mark.parametrize(
    "change", ["missing", "reordered", "duplicate", "foreign", "digest", "size", "last", "base64"]
)
def test_modified_or_incomplete_transfer_cannot_commit(change):
    chunks, commit = frames()
    transfer = ModelInputTransfer(POLICY)
    with pytest.raises(TaskProtocolError):
        if change == "missing":
            transfer.accept(chunks[0])
            transfer.commit(commit)
        elif change == "reordered":
            transfer.accept(chunks[1])
        elif change == "duplicate":
            transfer.accept(chunks[0])
            transfer.accept(chunks[0])
        else:
            transfer.accept(chunks[0])
            frame = {**chunks[1]}
            field, value = {
                "foreign": ("turn_id", str(uuid.uuid4())),
                "digest": ("content_sha256", "0" * 64),
                "size": ("total_bytes", frame["total_bytes"] + 1),
                "last": ("last", True),
                "base64": ("data_base64", "!"),
            }[change]
            frame[field] = value
            transfer.accept(frame)
        pytest.fail("invalid transfer was accepted")


@pytest.mark.parametrize("raw", [b"\xff", b'{"input":1,"input":2}', b'{"model":"foreign"}'])
def test_invalid_utf8_duplicate_json_and_unsupported_request_are_refused(raw):
    chunks, commit = frames(raw=raw)
    transfer = ModelInputTransfer(POLICY)
    transfer.accept(chunks[0])
    with pytest.raises(TaskProtocolError):
        transfer.commit(commit)


def test_quota_legacy_cancellation_and_timeout_are_precommit_stops():
    chunks, commit = frames()
    with pytest.raises(TaskProtocolError):
        ModelInputTransfer(None).accept(chunks[0])
    transfer = ModelInputTransfer(POLICY)
    with pytest.raises(TaskProtocolError):
        transfer.accept({**chunks[0], "total_bytes": 1048577})
    assert transfer.active is None
    transfer.accept(chunks[0])
    transfer.clear()
    with pytest.raises(TaskProtocolError):
        transfer.commit(commit)
    now = [1.0]
    transfer = ModelInputTransfer(POLICY, clock=lambda: now[0])
    transfer.accept(chunks[0])
    now[0] = 31.0
    with pytest.raises(TaskProtocolError, match="expired"):
        transfer.accept(chunks[1])
    assert transfer.active is None


def test_actual_js_bridge_preserves_large_repeated_history(tmp_path):
    sdk = Path(__file__).resolve().parents[4] / "modules/tools/task-sdk/protocol.mjs"
    script = tmp_path / "bridge.mjs"
    script.write_text(
        """import { HostBridge, encode } from %s;
const task_id = %s;
let bridge;
bridge = new HostBridge({task_id,harness:{model_input_transport:%s}}, value => {
  process.stdout.write(encode(value));
  if(value.type==='model.request') queueMicrotask(()=>bridge.receive({protocol_version:1,type:'model.result',
    request_id:value.request_id,task_id,turn_id:value.turn_id,operation_status:'confirmed',responses_response:{status:'completed'}}));
});
const input=[{type:'message',role:'user',content:'Review every finding and preserve every criterion.'}];
for(let n=0;n<7;n++) {
  input.push({type:'function_call',call_id:'read_'+n,namespace:'mcp__adp',name:'evidence_read',arguments:'{}'});
  input.push({type:'function_call_output',call_id:'read_'+n,output:[{type:'input_text',text:'Wall time: 0 seconds\\nOutput:'},{type:'input_text',text:'x'.repeat(20000)}]});
  await bridge.responses({input,reasoning:{effort:'medium'},max_output_tokens:64,parallel_tool_calls:false,
    tools:[{type:'namespace',name:'mcp__adp',description:'Authorized ADP tools.',tools:[{type:'function',name:'evidence_read',description:'Read evidence',parameters:{type:'object',additionalProperties:false},strict:false}]}]});
}
"""
        % (json.dumps(sdk.as_uri()), json.dumps(TASK), json.dumps(POLICY))
    )
    raw = subprocess.check_output(["node", str(script)], timeout=10)
    transfer = ModelInputTransfer(POLICY)
    requests = []
    for line in raw.splitlines():
        assert len(line) + 1 <= MAX_FRAME_BYTES
        frame = validate_child_frame(json.loads(line), TASK)
        if frame["type"] == "model.input.chunk":
            transfer.accept(frame)
        else:
            requests.append(transfer.commit(frame)["responses_request"])
    assert len(requests) == 7
    for index, value in enumerate(requests, 1):
        outputs = [item for item in value["input"] if item.get("type") == "function_call_output"]
        assert len(outputs) == index
        assert all(item["output"][1]["text"] == "x" * 20000 for item in outputs)
    assert len(json.dumps(requests[-1]).encode()) > 139067


@pytest.mark.parametrize("invalid", [True, 1.0, "1"])
def test_frozen_policy_cannot_use_boolean_float_or_string_version(invalid):
    with pytest.raises(TaskProtocolError):
        ModelInputTransfer({**POLICY, "version": invalid})


@pytest.mark.parametrize("field", ["sequence", "total_bytes", "last"])
def test_chunk_scalar_types_are_not_interchangeable(field):
    chunks, _ = frames()
    with pytest.raises(TaskProtocolError):
        validate_child_frame({**chunks[0], field: 1 if field == "last" else True}, TASK)
