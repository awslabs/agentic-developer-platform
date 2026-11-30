"""Current GitLab MR, target-side review policy and explicit source authority."""

import base64
import hashlib
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from l5_services.devops.code_review_configuration import CodeReviewSettings, validate_settings

from src import l5_devops_code_review as review
from src.l5_readiness import repository_source_current

BASE, HEAD, TARGET = "a" * 40, "b" * 40, "c" * 40


def settings():
    head = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "product",
        "record_type": "repository_commit",
        "record_id": "31",
        "record_revision": HEAD,
    }
    base = {**head, "record_revision": BASE}
    return {
        "capabilities": ["investigation", "release_readiness"],
        "source_refs": [base, head],
        "devops": {
            "code_review": {
                "repository_ref": head,
                "provider": "gitlab",
                "registration_id": "service",
                "association_id": "assoc",
                "native_endpoint": "https://gitlab.example",
                "automatic_review": False,
                "verification_testing": True,
                "review_depth": "verification-testing",
            },
            "trigger_policies": [
                {
                    "kind": "manual",
                    "capability": "release_readiness",
                    "enabled": True,
                    "binding_id": "binding",
                    "trigger_id": "trigger",
                    "source_refs": [head],
                },
                {"kind": "manual", "capability": "investigation", "enabled": True},
            ],
            "integrations": [],
        },
    }


def test_configuration_projection_preserves_investigation_and_does_not_mutate_original():
    original = settings()
    snapshot = deepcopy(original)
    projected = validate_settings(original)
    assert original == snapshot
    assert projected["capabilities"] == ["investigation"]
    assert projected["source_refs"] == []
    assert "code_review" not in projected["devops"]
    assert projected["devops"]["trigger_policies"] == [original["devops"]["trigger_policies"][1]]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda s: s["source_refs"].pop(0),
        lambda s: s["source_refs"].append({**s["source_refs"][0], "record_revision": "d" * 40}),
        lambda s: s["devops"]["code_review"].update(automatic_review=True),
        lambda s: s["devops"]["code_review"].update(native_endpoint="https://gitlab.example/gitlab"),
        lambda s: s["devops"]["trigger_policies"][0].update(source_refs=[]),
        lambda s: s["devops"]["integrations"].append({"kind": "gitlab"}),
    ],
)
def test_incomplete_ambiguous_or_automatic_setup_is_not_projected(mutation):
    selected = settings()
    mutation(selected)
    with pytest.raises(ValueError):
        validate_settings(selected)


def test_readiness_accepts_only_explicit_mr_base_while_pinned_head_is_current():
    selected = settings()
    base, head = selected["source_refs"]
    row = SimpleNamespace(
        native_id="31",
        kind="repository",
        provider="gitlab",
        status="healthy",
        unlinked_at=None,
        installation_id=None,
        credential_id=None,
        managed_gitlab_product_id="product",
        observed={"source_revision": HEAD},
    )
    assert repository_source_current(head, row, selected, "devops")
    assert repository_source_current(base, row, selected, "devops")
    assert not repository_source_current(base, row, selected, "security")
    assert not repository_source_current({**base, "record_revision": "d" * 40}, row, selected, "devops")
    row.observed = {"source_revision": "d" * 40}
    assert not repository_source_current(base, row, selected, "devops")


@pytest.fixture
def mr_provider(monkeypatch):
    selected = CodeReviewSettings.model_validate(settings()["devops"]["code_review"])
    options = {
        "repository_ref": selected.repository_ref.model_dump(),
        "base_revision": BASE,
        "head_revision": HEAD,
        "code_review": {"change_number": 2, "review_depth": "verification-testing"},
    }
    repo = {"id": 31, "path_with_namespace": "team/project", "web_url": "https://canonical.example/gitlab/team/project"}
    mr = {
        "iid": 2,
        "state": "opened",
        "source_project_id": 31,
        "target_project_id": 31,
        "sha": HEAD,
        "diff_refs": {"base_sha": BASE, "head_sha": HEAD},
        "target_branch": "main",
        "source_branch": "candidate",
        "web_url": repo["web_url"] + "/-/merge_requests/2",
    }
    data = b"version: 1\nreviews:\n  default:\n    review_depth: verification-testing\n"
    policy = {
        "file_path": ".aws-code-review.yaml",
        "commit_id": TARGET,
        "size": len(data),
        "encoding": "base64",
        "content": base64.b64encode(data).decode(),
        "blob_id": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False).hexdigest(),
    }
    association = {
        "agentSpaceId": "space",
        "associationId": "assoc",
        "serviceId": "service",
        "status": "valid",
        "configuration": {"gitlab": {"projectId": "31", "projectPath": "team/project", "instanceIdentifier": "gitlab.example"}},
        "capabilities": {"RELEASE_READINESS_REVIEW": {"enabled": False}, "RELEASE_READINESS_REVIEW_AUTOMATED_TESTING": {"enabled": True}},
    }
    state = {"calls": [], "mr": mr, "policy": policy, "association": association, "race": None}

    async def read(path, **kwargs):
        state["calls"].append((path, kwargs))
        if path == "merge_requests/2":
            result = deepcopy(mr)
            if state["race"] == "mr" and sum(p == path for p, _ in state["calls"]) > 1:
                result["sha"] = "d" * 40
            return result
        if path == "repository/commits/" + BASE:
            return {"id": BASE}
        if path == "repository/branches/main":
            revision = "d" * 40 if state["race"] == "target" and sum(p == path for p, _ in state["calls"]) > 1 else TARGET
            return {"commit": {"id": revision}}
        if path == "repository/files/.aws-code-review.yaml":
            assert kwargs == {"params": {"ref": TARGET}}
            return policy
        raise AssertionError(path)

    @asynccontextmanager
    async def source(*args):
        yield repo, read, SimpleNamespace(id="source", revision=1, generation=1), object()

    monkeypatch.setattr(review, "gitlab_source", source)
    monkeypatch.setattr(review, "verified_setup", AsyncMock(return_value={"native_space_id": "space", "operation_id": "original"}))
    native = SimpleNamespace(
        get_service=Mock(
            return_value={
                "service": {
                    "serviceId": "service",
                    "serviceType": "gitlab",
                    "additionalServiceDetails": {"gitlab": {"targetUrl": "https://gitlab.example"}},
                }
            }
        ),
        get_association=Mock(return_value={"association": association}),
    )
    return selected, options, native, state


async def test_mr_admission_reads_target_policy_and_rechecks_both_immutable_inputs(mr_provider):
    selected, options, native, state = mr_provider
    result, association = await review.read_change(object(), "product", "project", options, selected, native, "space", native_binding=object())
    assert result["base_revision"] == BASE and result["head_revision"] == HEAD
    assert result["target_revision"] == TARGET and result["effective_depth"] == "verification-testing"
    assert result["reference_url"].startswith("https://canonical.example/gitlab/")
    assert association is state["association"]
    assert [p for p, _ in state["calls"]].count("merge_requests/2") == 2
    assert [p for p, _ in state["calls"]].count("repository/branches/main") == 2


async def test_admission_cannot_substitute_a_different_saved_merge_request(mr_provider):
    selected, options, native, state = mr_provider
    selected = selected.model_copy(update={"change_number": 3})
    with pytest.raises(HTTPException) as error:
        await review.read_change(object(), "product", "project", options, selected, native, "space", native_binding=object())
    assert error.value.detail["code"] == "code_review_change_changed"
    assert state["calls"] == []


@pytest.mark.parametrize(
    "mutation,code",
    [
        (lambda s: s["mr"].update(source_project_id=32), "code_review_change_unverified"),
        (lambda s: s["mr"].update(sha="d" * 40), "code_review_change_unverified"),
        (lambda s: s["policy"].update(commit_id=HEAD), "code_review_depth_policy_unverified"),
        (lambda s: s["association"]["capabilities"]["RELEASE_READINESS_REVIEW"].update(enabled=True), "code_review_native_eligibility_unverified"),
        (lambda s: s.update(race="mr"), "code_review_change_changed"),
        (lambda s: s.update(race="target"), "code_review_change_changed"),
    ],
)
async def test_mr_admission_rejects_foreign_changed_or_automatic_inputs(mr_provider, mutation, code):
    selected, options, native, state = mr_provider
    mutation(state)
    with pytest.raises(HTTPException) as error:
        await review.read_change(object(), "product", "project", options, selected, native, "space", native_binding=object())
    assert error.value.detail["code"] == code
