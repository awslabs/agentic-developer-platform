from base64 import b64encode
from contextlib import asynccontextmanager
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import l5_devops_recovery as recovery
from src.l5_devops_recovery import check_jobs


@pytest.mark.parametrize(
    "jobs,expected",
    [
        (
            [{"name": "deploy", "status": "success", "allow_failure": False}, {"name": "recovery", "status": "success", "allow_failure": False}],
            "passed",
        ),
        ([{"name": "deploy", "status": "success", "allow_failure": False}], "blocked"),
        (
            [{"name": "deploy", "status": "success", "allow_failure": False}, {"name": "recovery", "status": "failed", "allow_failure": True}],
            "blocked",
        ),
        (
            [{"name": "deploy", "status": "success", "allow_failure": False}, {"name": "recovery", "status": "success", "allow_failure": True}],
            "blocked",
        ),
        (
            [{"name": "deploy", "status": "running", "allow_failure": False}, {"name": "recovery", "status": "created", "allow_failure": False}],
            "pending",
        ),
        (
            [{"name": "deploy", "status": "success", "allow_failure": False}, {"name": "recovery", "status": "skipped", "allow_failure": False}],
            "blocked",
        ),
    ],
)
def test_success_requires_real_deployment_and_nonoptional_recovery_jobs(jobs, expected):
    assert check_jobs(jobs, ["deploy", "recovery"]) == expected


def test_github_incomplete_and_skipped_recovery_are_not_success():
    jobs = [{"name": "deploy", "status": "completed", "conclusion": "success"}, {"name": "recovery", "status": "queued", "conclusion": None}]
    assert check_jobs(jobs, ["deploy", "recovery"], github=True) == "pending"
    jobs[1].update(status="completed", conclusion="skipped")
    assert check_jobs(jobs, ["deploy", "recovery"], github=True) == "blocked"
    jobs[1]["conclusion"] = "success"
    assert check_jobs(jobs, ["deploy", "recovery"], github=True) == "passed"


COMMIT = "a" * 40
BINDING = {"provider": "gitlab", "base_branch": "main"}
SELECTED = {"recovery": {"pipeline_jobs": ["deploy", "recovery"]}}
BACKEND = SimpleNamespace(db=None, actor=SimpleNamespace(org_id="tenant"))


@pytest.mark.parametrize("mutation", ["none", "wrong_commit", "wrong_branch", "other_job_pipeline", "retry", "changed_job", "failed"])
async def test_gitlab_recovery_uses_same_merged_commit_and_stable_nonoptional_jobs(monkeypatch, mutation):
    detail = {"id": 10, "sha": COMMIT, "ref": "main", "source": "push", "status": "success", "updated_at": "time"}
    jobs = [
        {"id": i, "name": name, "status": "success", "allow_failure": False, "pipeline": {"id": 10}, "commit": {"id": COMMIT}}
        for i, name in enumerate(["deploy", "recovery"], 1)
    ]
    final = deepcopy(detail)
    last_jobs = deepcopy(jobs)
    if mutation == "wrong_commit":
        detail["sha"] = "b" * 40
    if mutation == "wrong_branch":
        detail["ref"] = "foreign"
    if mutation == "other_job_pipeline":
        jobs[1]["pipeline"]["id"] = 11
    if mutation == "retry":
        final.update(status="running", updated_at="later")
    if mutation == "changed_job":
        last_jobs[1].update(id=3, status="pending")
    if mutation == "failed":
        detail["status"] = final["status"] = "failed"
    api = SimpleNamespace(
        get=AsyncMock(side_effect=[[{"id": 10, "sha": COMMIT, "ref": "main", "source": "push"}], detail, final]),
        pages=AsyncMock(side_effect=[jobs, last_jobs]),
    )

    @asynccontextmanager
    async def client(**_):
        yield api

    monkeypatch.setattr(recovery, "merge_client", client)
    if mutation in {"wrong_commit", "wrong_branch", "other_job_pipeline"}:
        with pytest.raises(ValueError):
            await recovery.pipeline(BACKEND, BINDING, SELECTED, COMMIT, AsyncMock())
    else:
        result = await recovery.pipeline(BACKEND, BINDING, SELECTED, COMMIT, AsyncMock())
        assert result["state"] == ("passed" if mutation == "none" else "blocked" if mutation == "failed" else "pending")


@pytest.mark.parametrize("mutation", ["none", "new_attempt", "foreign_job", "missing_jobs", "wrong_sha", "failed"])
async def test_github_recovery_pins_workflow_run_attempt(monkeypatch, mutation):
    detail = {
        "id": 10,
        "head_sha": COMMIT,
        "head_branch": "main",
        "event": "push",
        "run_attempt": 2,
        "status": "completed",
        "conclusion": "success",
        "workflow_id": 20,
        "updated_at": "time",
        "html_url": "https://example.test/run/10",
    }
    jobs = [
        {"id": i, "name": name, "status": "completed", "conclusion": "success", "run_id": 10, "run_attempt": 2, "head_sha": COMMIT}
        for i, name in enumerate(["deploy", "recovery"], 1)
    ]
    final = deepcopy(detail)
    if mutation == "new_attempt":
        final["run_attempt"] = 3
    if mutation == "foreign_job":
        jobs[1]["run_attempt"] = 1
    if mutation == "wrong_sha":
        detail["head_sha"] = "b" * 40
    if mutation == "failed":
        detail["conclusion"] = final["conclusion"] = "failure"
    read = AsyncMock(
        side_effect=[
            {"workflow_runs": [{**detail, "head_sha": COMMIT}]},
            detail,
            {"total_count": 3 if mutation == "missing_jobs" else 2, "jobs": jobs},
            final,
        ]
    )

    @asynccontextmanager
    async def client(*_):
        yield read

    monkeypatch.setattr(recovery, "github_reader", client)
    selected = {"recovery": {**SELECTED["recovery"], "github_workflow": "deploy.yml"}}
    if mutation in {"foreign_job", "missing_jobs", "wrong_sha"}:
        with pytest.raises(ValueError):
            await recovery.pipeline(BACKEND, {**BINDING, "provider": "github"}, selected, COMMIT, AsyncMock())
    else:
        result = await recovery.pipeline(BACKEND, {**BINDING, "provider": "github"}, selected, COMMIT, AsyncMock())
        assert result["state"] == ("passed" if mutation == "none" else "pending" if mutation == "new_attempt" else "blocked")
        assert read.call_args_list[2].args[0] == "/actions/runs/10/attempts/2/jobs"


@pytest.mark.parametrize("github", [False, True])
def test_repair_cannot_replace_pipeline_or_recovery_test(github):
    name = ".github/workflows/deploy.yml" if github else ".gitlab-ci.yml"
    digest = sha256(b"protected pipeline").hexdigest()
    selected = {"recovery": {"github_workflow": "deploy.yml", "protected_files": {name: digest}}}
    assert recovery.protected_files({"provider": "github" if github else "gitlab"}, selected) == {name: digest}
    value = {"path" if github else "file_path": name, "type": "file", "encoding": "base64", "content": b64encode(b"protected pipeline").decode()}
    recovery.verify_file(value, name, digest, github=github)
    value["content"] = b64encode(b"skip recovery").decode()
    with pytest.raises(ValueError):
        recovery.verify_file(value, name, digest, github=github)
    selected["recovery"]["protected_files"] = {"scripts/recovery.py": digest}
    with pytest.raises(ValueError):
        recovery.protected_files({"provider": "github" if github else "gitlab"}, selected)


@pytest.mark.parametrize("alarm_state,expected", [("ALARM", "pending"), ("INSUFFICIENT_DATA", "pending"), ("OK", "verified")])
async def test_deployed_checks_and_same_alarm_are_both_required(monkeypatch, alarm_state, expected):
    arn = "arn:aws:cloudwatch:us-east-1:123456789012:alarm:demo"
    target = {"record_id": "workload"}
    source = {"kind": "cloudwatch_alarm", "alarm_arn": arn, "alarm_revision": "1", "source_ref": "source"}
    version = SimpleNamespace(settings={"devops": {"incident_sources": [source]}})
    service = SimpleNamespace(current=AsyncMock(return_value=(None, version)), binding=AsyncMock(return_value="binding"))
    monkeypatch.setattr(recovery, "DevopsService", lambda _: service)
    monkeypatch.setattr(recovery, "verify_protected", AsyncMock())
    pipe = AsyncMock(return_value={"state": "passed", "commit": COMMIT})
    monkeypatch.setattr(recovery, "pipeline", pipe)
    alarm = {"alarm_arn": arn, "alarm_revision": "1", "state": alarm_state}
    read = AsyncMock(return_value=[alarm])
    monkeypatch.setattr(recovery, "read_alarms", read)
    run = SimpleNamespace(
        product_id="product",
        project_id="project",
        binding_id="binding",
        input={"devops_input": {"resource_refs": [target]}},
        admission={"event_source_ref": "source"},
    )
    selected = {"recovery": {"resource_ref": target, "alarm_arn": arn}}
    saved = {"repository": {"binding": BINDING}, "merge": {"merge_commit": COMMIT}}
    assert (await recovery.observe_recovery(BACKEND, run, selected, saved, AsyncMock()))["state"] == expected
    pipe.return_value = {"state": "pending"}
    read.reset_mock()
    assert (await recovery.observe_recovery(BACKEND, run, selected, saved, AsyncMock()))["state"] == "pending"
    read.assert_not_awaited()
    pipe.return_value = {"state": "passed"}
    alarm["alarm_revision"] = "changed"
    with pytest.raises(ValueError):
        await recovery.observe_recovery(BACKEND, run, selected, saved, AsyncMock())
