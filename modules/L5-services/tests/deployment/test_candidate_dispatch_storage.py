"""A retained operation has one durable send claim across processes and retries."""

import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_candidate_dispatch_command import CandidateAWS, arguments, dispatch
from test_worker_lifecycle import MODULE, ROOT


def run(fake, monkeypatch, tmp_path, *, staged=False, change=None):
    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", fake)
    args = arguments(tmp_path)
    if staged:
        values = SimpleNamespace(
            **{
                args[i][2:].replace("-", "_"): args[i + 1]
                for i in range(0, len(args), 2)
            }
        )
        handoff = {
            "schema": "transform-candidate-handoff/v1",
            **dispatch.selection(values),
            "observation": json.loads((tmp_path / "observation.json").read_text()),
        }
        if change:
            change(handoff)
        raw = dispatch.encoded(handoff)
        digest = hashlib.sha256(raw).hexdigest()
        key = f"{dispatch.PREFIX}/observations/{digest}.json"
        fake.objects[key] = (raw, "owner-handoff-v1")
        position = args.index("--candidate-observation")
        args[position : position + 2] = [
            "--candidate-handoff-ref",
            json.dumps(dispatch.object_ref(key, "owner-handoff-v1", raw)),
        ]
    return args


def receipt(tmp_path):
    return json.loads((tmp_path / "dispatch.json").read_text())


@pytest.mark.parametrize("staged", [False, True])
def test_claim_and_exact_version_readback_precede_one_send_and_outcome_is_durable(
    monkeypatch, tmp_path, staged
):
    fake = CandidateAWS()
    args = run(fake, monkeypatch, tmp_path, staged=staged)
    assert dispatch.main(args) == 0
    saved = receipt(tmp_path)
    assert saved["observation_ref"]["version_id"]
    claim = json.loads(fake.objects[saved["invocation_claim"]["key"]][0])
    assert claim["request"] == saved["request"]
    assert claim["observation_ref"] == saved["observation_ref"]
    assert claim["release"] == saved["release"] and claim["target"] == saved["target"]
    outcome = json.loads(fake.objects[claim["outcome_key"]][0])
    assert outcome["candidate"]["state"] == "succeeded"
    assert outcome["observed"]["mapping_state"] == "Disabled"
    assert outcome["qualified"] is False and outcome["normal_run_admitted"] is False
    assert saved["outcome_ref"]["key"] == claim["outcome_key"]
    invocation = next(
        i
        for i, call in enumerate(fake.calls)
        if call[:2] == ("lambda", "invoke")
        and dispatch.REQUEST_KEY in json.loads(call[call.index("--payload") + 1])
    )
    assert any(
        call[:2] == ("s3api", "get-object") and saved["invocation_claim"]["key"] in call
        for call in fake.calls[:invocation]
    )
    assert (tmp_path / "dispatch.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("fault", [None, "uncertain", "claim_uncertain", "claim_crash"])
def test_a_fresh_process_or_workflow_attempt_cannot_send_after_original_or_uncertain_claim(
    monkeypatch, tmp_path, fault
):
    fake = CandidateAWS(fault)
    original = tmp_path / "original"
    original.mkdir()
    args = run(fake, monkeypatch, original)
    if fault == "claim_crash":
        with pytest.raises(KeyboardInterrupt):
            dispatch.main(args)
    else:
        assert dispatch.main(args) == (0 if fault is None else 1)
    originals = {
        key: value for key, value in fake.objects.items() if "/invocations/" in key
    }
    assert len(originals) == 1
    sent = len(fake.candidate_calls)
    assert sent == (0 if fault in {"claim_uncertain", "claim_crash"} else 1)
    fake.fault = None
    retry = tmp_path / "retry"
    retry.mkdir()
    monkeypatch.setenv("GITHUB_RUN_ID", "new-workflow-run")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    # A new local file, workflow run and even changed selected request hash
    # cannot turn the same operation into a new invocation claim.
    assert dispatch.main(run(fake, monkeypatch, retry, staged=True)) == 1
    saved = receipt(retry)
    assert saved["candidate_invocation_requested"] is False
    assert saved["failure_stage"] == "durable_invocation_claim"
    assert saved["existing_or_uncertain_invocation_claim"]["key"] in originals
    assert len(fake.candidate_calls) == sent
    assert {
        key: value for key, value in fake.objects.items() if "/invocations/" in key
    } == originals


@pytest.mark.parametrize("point", ["preflight", "after_claim"])
def test_time_consumed_by_preflight_or_claim_cannot_extend_original_deadline(
    monkeypatch, tmp_path, point
):
    fake = CandidateAWS()
    args = run(fake, monkeypatch, tmp_path, staged=True)
    selected = json.loads((tmp_path / "observation.json").read_text())["selection"]
    clock = datetime.fromisoformat(selected["admitted_at"]) + timedelta(seconds=1)
    monkeypatch.setattr(dispatch, "now", lambda: clock)
    original_aws = fake.__call__

    def slow(*args):
        nonlocal clock
        result = original_aws(*args)
        if (
            point == "preflight"
            and args[:2] == ("lambda", "get-function-configuration")
            or point == "after_claim"
            and args[:2] == ("s3api", "get-object")
            and any("/invocations/" in arg for arg in args)
        ):
            clock = datetime.fromisoformat(selected["deadline_at"]) + timedelta(
                seconds=1
            )
        return result

    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", slow)
    assert dispatch.main(args) == 1
    saved = receipt(tmp_path)
    assert saved["failure_stage"] == "original_deadline"
    assert saved["candidate_invocation_requested"] is False
    assert not fake.candidate_calls
    assert len([key for key in fake.objects if "/invocations/" in key]) == int(
        point == "after_claim"
    )


@pytest.mark.parametrize(
    "field", ["target", "release", "expired", "renewed", "unbounded", "naive", "future"]
)
def test_handoff_must_match_protected_selection_and_original_finite_deadline(
    monkeypatch, tmp_path, field
):
    fake = CandidateAWS()

    def change(handoff):
        request = handoff["observation"]["selection"]
        if field == "target":
            handoff["target"]["role_arn"] += "-foreign"
        elif field == "release":
            handoff["release"]["manifest_version"] = "different-release"
        elif field == "expired":
            admitted = datetime.now(UTC) - timedelta(seconds=300)
            request.update(
                admitted_at=admitted.isoformat(),
                deadline_at=(admitted + timedelta(seconds=240)).isoformat(),
            )
        elif field == "renewed":
            request["deadline_at"] = (
                datetime.fromisoformat(request["deadline_at"]) + timedelta(seconds=10)
            ).isoformat()
        elif field == "unbounded":
            request["selection"]["deadline_seconds"] = 3600
        elif field == "naive":
            request["admitted_at"] = datetime.now().isoformat()
        else:
            admitted = datetime.now(UTC) + timedelta(seconds=30)
            request.update(
                admitted_at=admitted.isoformat(),
                deadline_at=(admitted + timedelta(seconds=240)).isoformat(),
            )

    assert (
        dispatch.main(run(fake, monkeypatch, tmp_path, staged=True, change=change)) == 1
    )
    assert receipt(tmp_path)["failure_stage"] == "retained_candidate"
    assert not fake.candidate_calls
    assert not any(call[:2] == ("s3api", "put-object") for call in fake.calls)


@pytest.mark.parametrize(
    "fault", ["digest", "version", "size", "claim_readback", "outcome_write"]
)
def test_unverified_storage_never_authorizes_send_or_success(
    monkeypatch, tmp_path, fault
):
    fake = CandidateAWS()
    args = run(fake, monkeypatch, tmp_path, staged=True)
    original = fake.__call__

    def broken(*args):
        if (
            fault == "outcome_write"
            and args[:2] == ("s3api", "put-object")
            and any("/outcomes/" in arg for arg in args)
        ):
            raise subprocess.CalledProcessError(1, args)
        result = original(*args)
        if args[:2] == ("s3api", "head-object"):
            if fault == "size":
                result["ContentLength"] = dispatch.MAX_HANDOFF_BYTES + 1
            if fault == "version":
                result["VersionId"] = "other-version"
        if args[:2] == ("s3api", "get-object"):
            if fault == "digest" and any("/observations/" in arg for arg in args):
                path = Path(args[-1])
                path.write_bytes(path.read_bytes().replace(b"tenant-a", b"tenant-b"))
            if fault == "claim_readback" and any(
                "/invocations/" in arg for arg in args
            ):
                result["VersionId"] = "other-version"
        return result

    monkeypatch.setattr(dispatch.LIFECYCLE, "aws", broken)
    assert dispatch.main(args) == 1
    assert len(fake.candidate_calls) == int(fault == "outcome_write")
    assert receipt(tmp_path)["result"] == "failed"


def test_protected_workflow_uses_l5_identity_and_retained_handoff_without_activation():
    workflow = yaml.load(
        (ROOT / ".github/workflows/l5-services-worker-lifecycle.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert (
        "dispatch-transform-candidate"
        in workflow["on"]["workflow_dispatch"]["inputs"]["operation"]["options"]
    )
    job = workflow["jobs"]["lifecycle"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["environment"] == "adp-gateway-deploy-${{ inputs.environment }}"
    identities = [
        step
        for step in job["steps"]
        if step.get("uses") == "./.github/actions/trusted-deployment"
    ]
    candidate = next(step for step in identities if step["id"] == "candidate_identity")
    assert candidate["with"]["role_arn"] == "${{ vars.ADP_L5_DEPLOY_ROLE_ARN }}"
    assert candidate["if"] == "inputs.operation == 'dispatch-transform-candidate'"
    assert all(
        "!= 'dispatch-transform-candidate'" in step["if"]
        for step in identities
        if step != candidate
    )
    step = next(
        step
        for step in job["steps"]
        if "dispatch-transform-candidate.py" in step.get("run", "")
    )
    assert step["if"] == "inputs.operation == 'dispatch-transform-candidate'"
    assert (
        "--candidate-handoff-ref" in step["run"] and "--manifest-version" in step["run"]
    )
    assert "--candidate-observation" not in step["run"]
    assert not any(
        word in step["run"]
        for word in ("resume", "update-function", "put-role", "assume-role")
    )
    checked = next(
        step
        for step in job["steps"]
        if step.get("name") == "Check selected reviewed source"
    )
    assert "git merge-base --is-ancestor" in checked["run"]
    assert 'test "$SERVICE" = transform' in checked["run"]
    assert 'test -n "$CANDIDATE_DEPLOY_ROLE"' in checked["run"]


def test_dispatcher_can_run_on_lifecycle_runner_without_installed_worker_dependencies():
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            str(MODULE / "scripts/dispatch-transform-candidate.py"),
            "--help",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--candidate-handoff-ref" in result.stdout
