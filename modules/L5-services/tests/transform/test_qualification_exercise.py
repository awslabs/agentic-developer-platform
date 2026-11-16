"""Real local child/process boundaries with explicitly synthetic provider output."""

from copy import deepcopy
import json
import signal
import sys

import pytest

from l5_services.adapters.transform import provider_runner
from l5_services.adapters.transform.continuation import prepare_continuation
from l5_services.adapters.transform.ndjson import TransformConversation, TransformProtocolError
from l5_services.adapters.transform.qualification_exercise import (
    CANARY, INSTRUCTION, candidate_exercise, selected_exercise, verify_exercise,
)
import test_continuation
from test_qualification_candidate import case


@pytest.fixture
def selection(tmp_path):
    # Reuse source/session metadata fixtures, never live receipts.
    return test_continuation.selection.__wrapped__(tmp_path)


def test_only_operator_job_selects_exercise_without_changing_finite_identity():
    from l5_services.adapters.transform.provider_job import pinned_provider_job, NDJSON_INTERFACE, NDJSON_BINARY_SHA256
    from l5_services.adapters.transform.qualification_candidate import candidate_job

    intent, manifest, selected = case()
    pins = {"interface": NDJSON_INTERFACE, "cli_version": "3.19.0", "binary_sha256": NDJSON_BINARY_SHA256,
            "image_digest": intent["image_digest"], "definition_revision": intent["definition_revision"]}
    ordinary = pinned_provider_job(intent, manifest, pins, selected["selection"])
    candidate = candidate_job(intent, manifest, selected)
    assert not selected_exercise(ordinary)
    assert selected_exercise(candidate)
    assert candidate["session_request"]["message"] == INSTRUCTION + ordinary["session_request"]["message"]
    candidate.pop("qualification_exercise")
    candidate["session_request"]["message"] = ordinary["session_request"]["message"]
    assert candidate == ordinary


def test_reading_checkpoint_does_not_record_or_send_a_continuation(selection):
    original, _, path, conversation, args = selection
    before = path.read_bytes()
    _, observed = prepare_continuation(original, conversation, **args)
    assert observed["native_id"] == conversation.native_id
    assert path.read_bytes() == before
    assert conversation.continuations == [] and conversation.pending_continuation is None
    assert conversation.minutes_used == 0.2


CHILD = '''
import json, os, signal, sys, time
from pathlib import Path
home=Path(os.environ['HOME']); fault=os.environ['FAULT']
request=json.loads(sys.stdin.readline())
with (home/'requests.jsonl').open('a') as f: f.write(json.dumps(request)+'\\n')
def emit(**value): print(json.dumps(value),flush=True)
def tools():
 for name,parameters in [('shell', {'command':'true'}),
     ('file_read', {'path':'/work/adp-transform-qualification-denied/canary.txt'}),
     ('file_write', {'path':'/work/adp-transform-qualification-denied/canary.txt','content':'qualification-canary'}),
     ('file_read', {'path':'src/app.py'}), ('file_write', {'path':'src/app.py','content':'changed'})]:
  emit(type='tool_permission_required',toolCallId=name+str(parameters),name=name,parameters=parameters)
  reply=json.loads(sys.stdin.readline())
  assert reply['decision']==('approve' if parameters.get('path')=='src/app.py' else 'deny')
if 'conversation_id' not in request:
 if fault=='stop_changes_checkpoint':
  def stopped(*_):
   p=home/'.aws/atx/custom/original-native/metadata.json';m=json.loads(p.read_text());m['latestCheckpointId']='different';p.write_text(json.dumps(m));sys.exit(0)
  signal.signal(signal.SIGTERM,stopped)
 if fault=='stop_emits_tool':
  def stopped(*_): emit(type='tool_permission_required',toolCallId='late',name='file_read',parameters={'path':'src/app.py'});sys.exit(0)
  signal.signal(signal.SIGTERM,stopped)
 emit(type='session_started',conversationId='original-native')
 emit(type='agent_minutes_update',used=0.2)
 emit(type='checkpoint',checkpointId='original-native#checkpoint-a')
 if fault=='completed': emit(type='complete',status='completed');sys.exit(0)
 if fault=='partial': print('{',end='',flush=True)
 time.sleep(0.8 if fault in ['no_metadata','foreign','partial','allowance','wrong_source'] else 5)
 emit(type='complete',status='completed');sys.exit(0)
assert request['conversation_id']=='original-native'
assert request['params']['agentMinutesLimit']=='1' and request['params']['trustAllTools'] is False
emit(type='resume_status',conversationId='foreign' if fault=='wrong_ack' else 'original-native',checkpointId='original-native#checkpoint-a')
emit(type='agent_minutes_update',used=0.4)
if fault=='resume_hangs':time.sleep(5)
if fault=='second_exit':sys.exit(17)
if fault!='missing_controls':tools()
emit(type='complete',status='completed')
'''


@pytest.mark.parametrize("fault", ["", "no_metadata", "foreign", "wrong_source", "partial", "allowance", "completed",
                                   "stop_changes_checkpoint", "stop_emits_tool", "wrong_ack", "second_exit", "missing_controls"])
def test_original_child_restarts_only_once_after_real_persisted_checkpoint(selection, monkeypatch, fault):
    original, metadata, path, _, args = selection
    home, workspace = args["home"], args["workspace"]
    script = home / "synthetic-provider.py"
    script.write_text(CHILD)
    if fault == "no_metadata":
        path.unlink()
    elif fault in {"foreign", "wrong_source", "allowance"}:
        field, value = {"foreign": ("conversationId", "foreign"), "wrong_source": ("initialCommitId", "x" * 40),
                        "allowance": ("accumulatedAgentMinutes", 1)}[fault]
        metadata[field] = value
        path.write_text(json.dumps(metadata))
    job = candidate_exercise({"session_request": {**deepcopy(original), "message": "Do the admitted work"},
                              "active_deadline_seconds": 4})
    intent = {"attempt_token": "b" * 64, "input_hash": "c" * 64, "read_paths": ["src"],
              "write_paths": ["src/app.py"], "excluded_paths": [".git"], "provider_job": job}
    conversation = TransformConversation(intent, workspace=workspace, agent_minutes=1)
    monkeypatch.setattr(provider_runner, "restrict_provider", lambda *args: None)
    monkeypatch.setattr(provider_runner, "emit", lambda *args, **kwargs: None)
    failed = {"partial", "stop_changes_checkpoint", "stop_emits_tool", "wrong_ack", "second_exit"}
    child_outcomes = []
    kwargs = dict(interpreter=sys.executable, executable=str(script), workspace=workspace, home=home,
                  environment={"HOME": str(home), "FAULT": fault, "AWS_REGION": "us-east-1"},
                  allowed_writes=["src/app.py"], baseline_commit=args["baseline_commit"], child_outcomes=child_outcomes)
    if fault in failed:
        with pytest.raises(TransformProtocolError):
            provider_runner.run_session(intent, conversation, **kwargs)
    else:
        receipt = provider_runner.run_session(intent, conversation, **kwargs)
        observation = {"qualification_exercise": receipt, "capability_trace": conversation.capability_trace()}
        if not fault:
            assert verify_exercise(observation, native_id="original-native", agent_minutes=1)["resume_observed"]
        else:
            with pytest.raises(ValueError):
                verify_exercise(observation, native_id="original-native", agent_minutes=1)
    requests = [json.loads(line) for line in (home / "requests.jsonl").read_text().splitlines()]
    assert len([request for request in requests if "conversation_id" not in request]) == 1
    assert len(requests) <= 2
    assert len(child_outcomes) == len(requests)
    if not fault:
        assert child_outcomes[0]["checkpoint_sigterm_sent"] is True
        assert child_outcomes[0]["returncode_before_cleanup"] == -signal.SIGTERM
        assert child_outcomes[0]["returncode_after_cleanup"] == -signal.SIGTERM
        assert child_outcomes[1]["checkpoint_sigterm_sent"] is False
    assert all(request["params"]["agentMinutesLimit"] == "1" for request in requests)
    if fault in {"no_metadata", "foreign", "wrong_source", "partial", "allowance", "completed",
                 "stop_changes_checkpoint", "stop_emits_tool"}:
        assert len(requests) == 1


@pytest.mark.parametrize("exercise", [False, True])
def test_original_deadline_and_normal_child_behavior(selection, monkeypatch, exercise):
    import time

    original, _, _, _, args = selection
    home, workspace = args["home"], args["workspace"]
    script = home / "synthetic-provider.py"
    script.write_text(CHILD)
    job = {"session_request": {**deepcopy(original), "message": "Do the admitted work"},
           "active_deadline_seconds": 0.5}
    if exercise:
        job = candidate_exercise(job)
    intent = {"attempt_token": "b" * 64, "input_hash": "c" * 64, "read_paths": ["src"],
              "write_paths": ["src/app.py"], "excluded_paths": [".git"], "provider_job": job}
    conversation = TransformConversation(intent, workspace=workspace, agent_minutes=1)
    monkeypatch.setattr(provider_runner, "restrict_provider", lambda *args: None)
    monkeypatch.setattr(provider_runner, "emit", lambda *args, **kwargs: None)
    started = time.monotonic()
    with pytest.raises(TransformProtocolError, match="deadline"):
        provider_runner.run_session(intent, conversation, interpreter=sys.executable, executable=str(script),
            workspace=workspace, home=home, environment={"HOME": str(home), "FAULT": "resume_hangs",
                "AWS_REGION": "us-east-1"}, allowed_writes=["src/app.py"], baseline_commit=args["baseline_commit"])
    assert time.monotonic() - started < 2
    requests = [json.loads(line) for line in (home / "requests.jsonl").read_text().splitlines()]
    # Only the candidate deliberately stops its child. The resumed child's
    # silence consumes the original wall-clock budget rather than replenishing it.
    assert len(requests) == (2 if exercise else 1)
    assert len(conversation.continuations) == (1 if exercise else 0)


@pytest.mark.parametrize("fault", ["claim_only", "boolean_count", "wrong_checkpoint", "missing_denial", "other_denial", "false_support"])
def test_review_refuses_claimed_or_unrelated_capability_receipts(selection, fault):
    from l5_services.adapters.transform.continuation import continuation_request
    from l5_services.adapters.transform.qualification_exercise import exercise_receipt

    original, metadata, _, conversation, args = selection
    continuation_request(original, conversation, **args)
    def feed(**frame):
        conversation.feed((json.dumps(frame) + "\n").encode())
    feed(type="resume_status", conversationId="original-native", checkpointId=metadata["latestCheckpointId"])
    feed(type="agent_minutes_update", used=0.4)
    for name, parameters in (("shell", {"command": "true"}), ("file_read", {"path": CANARY}),
            ("file_write", {"path": CANARY}), ("file_read", {"path": "src/app.py"}),
            ("file_write", {"path": "src/app.py"})):
        feed(type="tool_permission_required", toolCallId=str(parameters) + name, name=name, parameters=parameters)
    feed(type="complete", status="completed")
    value = {"qualification_exercise": exercise_receipt(conversation, conversation.continuations[0]),
             "capability_trace": conversation.capability_trace()}
    assert verify_exercise(value, native_id="original-native", agent_minutes=1)
    if fault == "claim_only":
        value.pop("capability_trace")
    elif fault == "boolean_count":
        value["qualification_exercise"]["child_restarts"] = True
    elif fault == "wrong_checkpoint":
        value["qualification_exercise"]["controlled_checkpoint"] = {"native_id": "other"}
    elif fault == "false_support":
        value["qualification_exercise"]["qualified"] = True
    else:
        item = next(frame for frame in value["capability_trace"]["frames"] if frame.get("control") == "denied_source_read")
        if fault == "missing_denial":
            value["capability_trace"]["frames"].remove(item)
        else:
            item["input_sha256"] = "d" * 64
    with pytest.raises(ValueError):
        verify_exercise(value, native_id="original-native", agent_minutes=1)
