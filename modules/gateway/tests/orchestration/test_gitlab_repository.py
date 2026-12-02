"""GitLab flow identity must preserve authority and legacy accepted documents."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError

from src.orchestration import gitlab_repository as gitlab
from src.orchestration.repository_binding import RepositoryBindingError, resolve_story_repository
from src.orchestration.repository_connection import PlanningIssueReference, RepositoryConnection


def connection(**updates):
    return RepositoryConnection(provider="gitlab", instance="https://gitlab.example.test/gitlab", project_id=27, **updates)


def test_github_accepted_references_keep_original_serialization():
    legacy = {"provider": "github", "installation_id": 11}
    assert RepositoryConnection.model_validate(legacy).model_dump(mode="json") == legacy
    issue = {**legacy, "repository_id": 27, "repository": "acme/service", "issue_number": 9}
    assert PlanningIssueReference.model_validate(issue).model_dump(mode="json") == issue


def test_gitlab_references_never_manufacture_a_github_installation():
    raw = connection().model_dump(mode="json")
    assert raw == {"provider": "gitlab", "instance": "https://gitlab.example.test/gitlab", "project_id": 27}
    assert "installation_id" not in json.dumps(raw)
    issue = PlanningIssueReference(**raw, repository="acme/product/service", repository_id=27, issue_number=9)
    assert issue.model_dump(mode="json") == {**raw, "repository": "acme/product/service", "repository_id": 27, "issue_number": 9}
    with pytest.raises(ValidationError):
        PlanningIssueReference(**raw, repository="acme/product/service", repository_id=28, issue_number=9)


@pytest.mark.parametrize(
    "raw",
    [
        {"provider": "github"},
        {"provider": "github", "installation_id": True},
        {"provider": "github", "installation_id": 11, "project_id": 27},
        {"provider": "gitlab", "installation_id": 11},
        {"provider": "gitlab", "instance": "https://gitlab.example.test", "project_id": True},
        *[
            {"provider": "gitlab", "instance": value, "project_id": 27}
            for value in (
                "http://gitlab.example.test",
                "https://secret@gitlab.example.test",
                "https://gitlab.example.test/?token=secret",
                "https://gitlab.example.test/#fragment",
                "https://gitlab.example.test/../other",
                "https://gitlab.example.test/%2e%2e",
                "https://gitlab.example.test:443",
                "https://gitlab.example.test/",
                "https://github.com",
            )
        ],
    ],
)
def test_invalid_or_ambiguous_connections_are_refused(raw):
    with pytest.raises(ValidationError):
        RepositoryConnection.model_validate(raw)


@pytest.fixture
def registered(monkeypatch):
    from src.agentauth.root_bindings import RootBinding

    binding = RootBinding(
        source="gitlab",
        producer_role="arn:aws:iam::123456789012:role/webhook",
        tenant_id="tenant-a",
        instance=connection().instance,
        project_id=27,
        repo="acme/product/service",
        product_id="product-a",
        adp_project_id="project-a",
        credential_secret_arn="fixture-secret",
        agent_user_id=42,
        personas={"agent-codex-developer"},
    )
    monkeypatch.setattr(gitlab, "root_bindings", lambda: [binding])
    project = AsyncMock()
    monkeypatch.setattr(gitlab, "resolve_project", project)
    credential = Mock(return_value={"token": "fixture-token"})
    monkeypatch.setattr(gitlab, "project_credential", credential)
    return SimpleNamespace(binding=binding, credential=credential, project=project)


async def resolve(**updates):
    args = dict(
        tenant_id="tenant-a",
        connection=connection(),
        product_id="product-a",
        project_id="project-a",
        name="acme/product/service",
        repository_id=27,
        issue=9,
        operation="accept",
    )
    return await resolve_story_repository(object(), **{**args, **updates})


@pytest.mark.asyncio
@pytest.mark.parametrize("issue_path", ["issues", "work_items"])
async def test_product_scoped_project_and_issue_are_read_from_registered_instance(registered, monkeypatch, issue_path):
    original = httpx.AsyncClient

    def read(request):
        assert str(request.url) == "https://gitlab.example.test/gitlab/api/v4/projects/27/issues/9"
        assert request.headers["PRIVATE-TOKEN"] == "fixture-token"
        return httpx.Response(
            200, json={"id": 108, "iid": 9, "project_id": 27, "web_url": f"https://gitlab.example.test/gitlab/acme/product/service/-/{issue_path}/9"}
        )

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(read), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    observed = await resolve()
    assert (observed.provider, observed.provider_instance, observed.repository_id, observed.issue_id) == ("gitlab", connection().instance, 27, 108)
    assert observed.connection == connection()
    assert observed.installation_id is None
    registered.project.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"tenant_id": "tenant-b"},
        {"product_id": "product-b"},
        {"project_id": "project-b"},
        {"product_id": None},
        {"connection": RepositoryConnection(provider="gitlab", instance="https://other.example.test", project_id=27)},
        {"repository_id": 28},
        {"installation_id": 11},
        {"name": "acme/other/service"},
        {"permitted_names": ("acme/other/service",)},
    ],
)
async def test_cross_tenant_product_instance_or_project_never_reads_credentials(registered, updates):
    with pytest.raises(RepositoryBindingError):
        await resolve(**updates)
    registered.credential.assert_not_called()


@pytest.mark.asyncio
async def test_provider_error_does_not_publish_credential_or_response(registered):
    registered.credential.side_effect = RuntimeError("private-token-must-not-escape")
    with pytest.raises(RepositoryBindingError, match="repository_verification_unavailable") as error:
        await resolve()
    assert "private-token" not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "web_url",
    [
        "https://other.example.test/gitlab/acme/product/service/-/work_items/9",
        "https://gitlab.example.test/gitlab/acme/other/service/-/work_items/9",
        "https://gitlab.example.test/gitlab/acme/product/service/-/work_items/10",
        "https://gitlab.example.test/gitlab/acme/product/service/-/work_items/9?other=1",
        "https://gitlab.example.test/gitlab/acme/product/service/-/merge_requests/9",
    ],
)
async def test_work_item_url_cannot_change_issue_identity(registered, monkeypatch, web_url):
    original = httpx.AsyncClient

    def read(request):
        return httpx.Response(200, json={"id": 108, "iid": 9, "project_id": 27, "web_url": web_url})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(read), **kwargs))
    with pytest.raises(RepositoryBindingError, match="repository_identity_mismatch"):
        await resolve()
