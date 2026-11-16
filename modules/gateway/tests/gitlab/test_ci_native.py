from copy import deepcopy

import pytest
from fastapi import HTTPException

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
