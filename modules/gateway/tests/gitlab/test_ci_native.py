from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from src.gitlab import ci_native
from src.gitlab.ci_identity import claims_identity
from src.gitlab.ci_native import require_deployment_identity, verify_records
from tests.gitlab.test_ci_identity import INSTANCE, claims


def records():
    return [
        {"id": 12, "path_with_namespace": "group/repository", "namespace": {"id": 5}, "archived": False},
        {"id": 99, "status": "running", "pipeline": {"id": 20, "project_id": 12}, "commit": {"id": "a" * 40}, "ref": "main", "user": {"id": 7}},
        {"id": 20, "project_id": 12, "status": "running", "source": "push", "sha": "a" * 40, "ref": "main"},
        {"id": 7, "access_level": 30, "state": "active"},
    ]


def test_live_job_records_match_signed_identity():
    verify_records(claims_identity(claims(), INSTANCE), *records())


@pytest.mark.parametrize(
    "changed",
    [
        {"ref_protected": False},
        {"source_project_id": 45},
        {"pipeline_source": "merge_request_event"},
        {"pipeline_source": "external_pull_request_event"},
    ],
)
def test_fork_merge_request_and_unprotected_jobs_never_receive_aws(changed):
    with pytest.raises(HTTPException):
        require_deployment_identity(claims_identity({**claims(), **changed}, INSTANCE))


@pytest.mark.parametrize(
    "record,field,value",
    [
        (0, "id", 123),
        (0, "path_with_namespace", "other/repository"),
        (0, "namespace", {"id": 6}),
        (0, "archived", True),
        (1, "status", "success"),
        (1, "pipeline", {"id": 20, "project_id": 123}),
        (1, "user", {"id": 8}),
        (1, "commit", {"id": "b" * 40}),
        (2, "status", "canceled"),
        (2, "ref", "feature"),
        (2, "source", "merge_request_event"),
        (2, "project_id", 123),
        (3, "id", 9),
        (3, "access_level", 20),
        (3, "state", "blocked"),
    ],
)
def test_native_disagreement_and_revoked_membership_refused(record, field, value):
    values = deepcopy(records())
    values[record][field] = value
    with pytest.raises(HTTPException):
        verify_records(claims_identity(claims(), INSTANCE), *values)


@pytest.fixture
def native_api(monkeypatch):
    """Exercise the shared HTTP response decoder, including its paging tuple."""
    rows = dict(zip(["", "/jobs/99", "/pipelines/20", "/members/all/7"], records(), strict=True))
    rows["/repository/branches/main"] = {"name": "main", "protected": True}
    rows["/repository/tags/main"] = {"name": "main", "protected": True}
    requested = []
    base = INSTANCE + "/api/v4/projects/12"

    def reply(request):
        assert request.method == "GET"
        assert request.headers["PRIVATE-TOKEN"] == "synthetic-project-token"
        assert str(request.url).startswith(base)
        path = str(request.url)[len(base) :]
        requested.append(path)
        return httpx.Response(200, json=rows[path], headers={"X-Page": "1"})

    monkeypatch.setattr(ci_native, "project_credential", lambda _: {"token": "synthetic-project-token"})
    monkeypatch.setattr(
        ci_native, "httpx", SimpleNamespace(AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(reply), **kwargs))
    )
    binding = SimpleNamespace(instance=INSTANCE, project_id=12, repo="group/repository", model_dump=lambda: {})
    return binding, rows, requested


@pytest.mark.parametrize("protected,ref_type", [(False, "branch"), (True, "branch"), (True, "tag")])
async def test_native_http_records_and_protected_ref(native_api, protected, ref_type):
    binding, _, requested = native_api
    identity = claims_identity({**claims(), "ref_type": ref_type}, INSTANCE)
    await ci_native.verify_job(binding, identity, protected=protected)
    expected = {"", "/jobs/99", "/pipelines/20", "/members/all/7"}
    if protected:
        expected.add(f"/repository/{'branches' if ref_type == 'branch' else 'tags'}/main")
    assert set(requested) == expected
    assert len(requested) == len(expected)


@pytest.mark.parametrize("path", ["", "/jobs/99", "/pipelines/20", "/members/all/7", "/repository/branches/main"])
async def test_native_http_non_object_refused(native_api, path):
    binding, rows, _ = native_api
    rows[path] = []
    with pytest.raises(HTTPException) as error:
        await ci_native.verify_job(binding, claims_identity(claims(), INSTANCE), protected=True)
    assert error.value.status_code == 403
