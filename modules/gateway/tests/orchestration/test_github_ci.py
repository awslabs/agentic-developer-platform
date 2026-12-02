"""Expected workflows exist before any job/run is scheduled."""

import base64
import hashlib
from types import SimpleNamespace

import pytest

from src.orchestration.github_ci import applies, workflow_checks
from src.orchestration.merge_evidence import EligibilityReason, EvidenceUnavailableError, RepositoryRequirements, evaluate_required_checks
from tests.orchestration.test_merge_evidence import BASE, HEAD, NOW


@pytest.mark.parametrize(
    "branch,path,expected",
    [("main", "src/app.py", True), ("release/1", "src/app.py", False), ("main", "docs/readme.md", False), ("main", "src/generated/a.py", False)],
)
def test_ci_selection_uses_target_and_changed_paths(branch, path, expected):
    document = "on: {pull_request: {branches: [main], paths: ['src/**', '!src/generated/**']}}"
    assert applies(document, event="pull_request", branch=branch, paths={path}) is expected


def test_unknown_filters_hold_instead_of_guessing_no_ci():
    with pytest.raises(EvidenceUnavailableError) as exc:
        applies("on: {pull_request: {paths: ['src/{a,b}.py']}}", event="pull_request", branch="main", paths={"src/a.py"})
    assert exc.value.reason == EligibilityReason.CI_REQUIREMENTS_UNRESOLVED


def test_manual_and_deployment_workflows_are_not_pr_requirements():
    document = "on: {workflow_dispatch: {}, push: {branches: [main]}}"
    assert not applies(document, event="pull_request", branch="main", paths={"src/a.py"})
    assert not applies(document, event="push", branch="story-12", paths={"src/a.py"})


class Provider:
    def __init__(self, *, runs=(), files=None, base_document=None, head_document=None):
        self.sources = []
        self.runs = list(runs)
        self.files = files if files is not None else [{"filename": "src/app.py"}]
        default = "on: {pull_request: {branches: [main], paths: ['src/**']}}"
        self.documents = {
            BASE: base_document if base_document is not None else default,
            HEAD: head_document if head_document is not None else default,
        }
        self.blobs = {}

    def clock(self):
        return NOW

    async def pages(self, path, **kwargs):
        return self.files if path.endswith("/files") else self.runs

    async def get(self, path, **kwargs):
        if path.endswith("/contents/.github/workflows"):
            document = self.documents[kwargs["params"]["ref"]]
            if not document:
                return None
            raw = document.encode()
            sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            self.blobs[sha] = {"sha": sha, "encoding": "base64", "content": base64.b64encode(raw).decode()}
            return [{"type": "file", "path": ".github/workflows/tests.yml", "sha": sha}]
        return self.blobs[path.rsplit("/", 1)[1]]


def run(**overrides):
    return dict(
        id=1,
        head_sha=HEAD,
        head_branch="story-12",
        path=".github/workflows/tests.yml",
        event="pull_request",
        pull_requests=[{"number": 12, "base": {"ref": "main"}, "head": {"sha": HEAD}}],
        status="completed",
        conclusion="success",
        **overrides,
    )


async def checks(provider):
    return await workflow_checks(
        provider,
        SimpleNamespace(repo="acme/app", pr_number=12),
        {"changed_files": len(provider.files), "head": {"ref": "story-12"}},
        HEAD,
        BASE,
        "main",
    )


@pytest.mark.parametrize(
    "status,conclusion,expected",
    [
        (None, None, "pending"),
        ("queued", None, "pending"),
        ("in_progress", None, "pending"),
        ("completed", "failure", "failure"),
        ("completed", "success", "success"),
    ],
)
async def test_publish_then_wait_then_repair_then_pass(status, conclusion, expected):
    current = run()
    current.update(status=status, conclusion=conclusion)
    evidence = await checks(Provider(runs=[current] if status else []))
    assert len(evidence) == 1 and evidence[0].state == expected
    reasons, _ = evaluate_required_checks(SimpleNamespace(requirements=RepositoryRequirements((), 0, False, False, False, False), checks=evidence))
    assert reasons == (
        ()
        if expected == "success"
        else (EligibilityReason.REQUIRED_CHECK_PENDING if expected == "pending" else EligibilityReason.REQUIRED_CHECK_FAILED,)
    )


@pytest.mark.parametrize(
    "change", [{"head_sha": BASE}, {"head_branch": "another-story"}, {"event": "workflow_dispatch"}, {"pull_requests": [{"number": 13}]}]
)
async def test_other_revision_branch_event_or_pr_cannot_satisfy_gate(change):
    current = run()
    current.update(change)
    assert (await checks(Provider(runs=[current])))[0].state == "pending"


async def test_successful_early_jobs_do_not_finish_pending_workflow():
    current = run()
    current.update(status="in_progress", conclusion=None)
    assert (await checks(Provider(runs=[current])))[0].state == "pending"


async def test_latest_rerun_supersedes_previous_failure():
    old, current = run(), run()
    old.update(conclusion="failure")
    current.update(id=2)
    assert (await checks(Provider(runs=[old, current])))[0].state == "success"


async def test_rename_selects_old_path_and_target_rules_cannot_be_deleted_by_pr():
    provider = Provider(files=[{"filename": "docs/app.py", "previous_filename": "src/app.py"}], head_document="")
    assert (await checks(provider))[0].state == "pending"


async def test_positive_no_applicable_ci_is_not_stranded():
    assert await checks(Provider(files=[{"filename": "docs/readme.md"}])) == ()
    assert await checks(Provider(base_document="", head_document="")) == ()


@pytest.mark.parametrize(
    "pattern,value,expected",
    [
        ("src/**/*.py", "src/app.py", True),
        ("src/**/*.py", "src/nested/app.py", True),
        ("releases/[0-9]+", "releases/123", True),
        ("releases/[0-9]+", "releases/dev", False),
        ("file?.py", "fil.py", True),
        ("file?.py", "file.py", True),
        ("file?.py", "files.py", False),
    ],
)
def test_actions_documented_filter_patterns(pattern, value, expected):
    from src.orchestration.github_ci import matches

    assert matches(pattern, value) is expected


@pytest.mark.parametrize("declared_empty", [False, True])
async def test_canonical_observer_waits_for_workflow_even_when_no_jobs_exist(declared_empty):
    import httpx

    from src.orchestration.merge_evidence import EligibilityState, evaluate_observation
    from tests.orchestration.test_merge_evidence import observe, provider_data

    data = provider_data()
    if declared_empty:
        data["rules"][0]["parameters"]["required_status_checks"] = []
    else:
        data["rules"] = data["rules"][1:]
    data["checks"] = {"total_count": 0, "check_runs": []}
    document = b"on: {pull_request: {paths: ['src/**']}}"
    sha = hashlib.sha1(f"blob {len(document)}\0".encode() + document).hexdigest()
    data["workflows"] = [{"type": "file", "path": ".github/workflows/tests.yml", "sha": sha}]
    data["workflow_blob"] = {"sha": sha, "encoding": "base64", "content": base64.b64encode(document).decode()}
    data["workflow_runs"] = {"total_count": 0, "workflow_runs": []}
    observation, _ = await observe(data)
    assert evaluate_observation(observation).state == EligibilityState.WAITING
    assert evaluate_observation(observation).reasons == (EligibilityReason.REQUIRED_CHECK_PENDING,)
    data["workflow_runs"] = {"total_count": 1, "workflow_runs": [run()]}
    observation, _ = await observe(data)
    assert evaluate_observation(observation).eligible
    data["workflow_runs"]["workflow_runs"][0]["conclusion"] = "failure"
    observation, _ = await observe(data)
    assert EligibilityReason.REQUIRED_CHECK_FAILED in evaluate_observation(observation).reasons
    # A permission outage is never read as proof of no applicable workflows.
    data["workflows"] = httpx.Response(403, json={"message": "Forbidden"})
    with pytest.raises(EvidenceUnavailableError):
        await observe(data)


async def test_same_sha_workflow_from_previous_target_cannot_pass_after_retarget():
    current = run()
    current["pull_requests"][0]["base"]["ref"] = "release"
    assert (await checks(Provider(runs=[current])))[0].state == "pending"


async def test_open_pr_without_workflow_target_attestation_holds():
    current = run()
    current["pull_requests"] = []
    with pytest.raises(EvidenceUnavailableError) as error:
        await checks(Provider(runs=[current]))
    assert error.value.reason == EligibilityReason.CI_REQUIREMENTS_UNRESOLVED


async def test_identical_workflows_parse_once_across_revisions_and_events(monkeypatch):
    from src.orchestration import github_ci

    calls = []
    original = github_ci.parse_workflow

    def parse(document):
        calls.append(document)
        return original(document)

    # Production images may have only the pure-Python loader. It must preserve
    # YAML `on` and string scalars while avoiding six parses per workflow.
    monkeypatch.delattr(github_ci.yaml, "CBaseLoader", raising=False)
    monkeypatch.setattr(github_ci, "parse_workflow", parse)
    assert (await checks(Provider()))[0].state == "pending"
    assert len(calls) == 1
