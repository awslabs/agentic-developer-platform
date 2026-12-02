"""Managed GitLab size checks use current Product authority and HEAD metadata."""

from uuid import uuid4

import httpx
import pytest
from l5_services.models.base import Base as L5Base
from l5_services.models.configuration import Configuration, ConfigurationVersion
from sqlalchemy import func, select, update

from src.gitlab.home_models import ProductGitlabHome
from src.products.gitlab_snapshots import MAX_BYTES, MAX_FILES
from src.products.models import ProductProjectBinding, ProductSourceBinding, ProductSourceSnapshot
from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_managed_gitlab_source import managed_source_setup  # noqa: F401

COMMIT, BLOB = "a" * 40, "b" * 40


@pytest.fixture
async def selected(managed_source_setup, test_engine, db_session, source_member):  # noqa: F811
    fixture = managed_source_setup
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    product = fixture["product"].id
    relationship = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.product_id == product))
    project = relationship.project_id
    source = {
        "tenant_id": source_member.org_id,
        "project_id": project,
        "source_connection_id": product,
        "record_type": "repository_commit",
        "record_id": "5",
        "record_revision": COMMIT,
    }
    binding = ProductSourceBinding(
        tenant_id=source_member.org_id,
        project_id=project,
        kind="repository",
        provider="gitlab",
        managed_gitlab_product_id=product,
        namespace="48",
        native_id="5",
        status="healthy",
        desired={"source_revision": COMMIT},
        observed={"source_revision": COMMIT},
    )
    identifier = str(uuid4())
    settings = {"visibility": "only_me", "source_refs": [source], "exclusions": [], "enabled": False, "capabilities": ["code_review"]}
    db_session.add_all(
        [
            binding,
            Configuration(
                tenant_id=source_member.org_id,
                configuration_id=identifier,
                product_id=product,
                project_id=project,
                service_id="security",
                relationship_revision=str(relationship.relationship_revision),
                owner_id=source_member.user_id,
                current_revision=1,
                handoff_state="linked",
            ),
            ConfigurationVersion(
                tenant_id=source_member.org_id,
                configuration_id=identifier,
                revision=1,
                settings=settings,
                inherited_fields=[],
                gaps=["limits"],
                state="disabled",
                hash="c" * 64,
            ),
        ]
    )
    await db_session.commit()
    state = fixture["state"]
    state.update({"metadata_requests": [], "size": 123, "failure": None})

    async def provider(request):
        state["metadata_requests"].append((request.method, request.url.path))
        failure = state["failure"]
        path = request.url.path
        if path.endswith("/projects/5"):
            row = fixture["repository"]
            return httpx.Response(200, json={**row, "namespace": {"id": 99, "kind": "group"}} if failure == "foreign" else row)
        if "/commits/" in path:
            assert request.method == "GET" and path.endswith(COMMIT)
            return httpx.Response(200, json={"id": "f" * 40 if failure == "commit" else COMMIT})
        assert request.url.params["ref"] == COMMIT
        if path.endswith("/tree"):
            assert request.method == "GET"
            rows = [{"path": "application/main.py", "id": BLOB, "mode": "100644", "type": "blob"}]
            if failure == "duplicate":
                rows *= 2
            if failure == "symlink":
                rows[0]["mode"] = "120000"
            if failure == "traversal":
                rows[0]["path"] = "../main.py"
            return httpx.Response(200, json=rows, headers={} if failure == "pagination" else {"X-Next-Page": ""})
        assert request.method == "HEAD" and path.endswith("/repository/files/application/main.py")
        # No GET file/blob/archive is accepted by this native-provider fixture.
        headers = {
            "X-Gitlab-Size": str(state["size"]),
            "X-Gitlab-Blob-Id": BLOB,
            "X-Gitlab-Commit-Id": COMMIT,
            "X-Gitlab-File-Path": "application/main.py",
        }
        if failure in headers:
            headers[failure] = "invalid"
        if failure == "missing_size":
            headers.pop("X-Gitlab-Size")
        if failure == "revoke":
            await db_session.execute(update(ProductGitlabHome).where(ProductGitlabHome.product_id == product).values(status="blocked"))
            await db_session.commit()
        return httpx.Response(200, headers=headers)

    state["provider_request"] = provider
    return {
        **fixture,
        "configuration_id": identifier,
        "binding_id": binding.id,
        "source": source,
        "settings": settings,
        "path": fixture["root"] + "/services/security/configuration/source-preflight",
    }


async def test_managed_gitlab_preflight_reads_no_content_or_persistent_artifacts(test_client, db_session, selected):
    response = await test_client.get(selected["path"], params={"configuration_revision": 1})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "within_limits" and result["advisory_only"] and not result["content_captured"]
    source = result["sources"][0]
    assert source["source_ref"] == selected["source"]
    assert source["selected_files"] == 1 and source["selected_bytes"] == 123
    assert source["limits"] == {"max_bytes": MAX_BYTES, "max_files": MAX_FILES}
    assert selected["state"]["exchanges"] == selected["state"]["revocations"] == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceSnapshot)) == 0
    assert await db_session.scalar(select(func.count()).select_from(CredentialServiceDelegation)) == 0
    version = await db_session.get(ConfigurationVersion, (selected["source"]["tenant_id"], selected["configuration_id"], 1))
    assert version.settings == selected["settings"] and version.state == "disabled"


async def test_managed_gitlab_uses_its_actual_lower_capture_limit(test_client, selected):
    selected["state"]["size"] = MAX_BYTES
    response = await test_client.get(selected["path"], params={"configuration_revision": 1})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "exceeds_limits"
    assert result["sources"][0]["reasons"] == ["source_archive_bytes_exceeded"]


@pytest.mark.parametrize(
    "failure",
    [
        "commit",
        "duplicate",
        "symlink",
        "traversal",
        "pagination",
        "missing_size",
        "X-Gitlab-Blob-Id",
        "X-Gitlab-Commit-Id",
        "X-Gitlab-File-Path",
        "X-Gitlab-Size",
    ],
)
async def test_incomplete_or_mismatched_gitlab_metadata_never_returns_partial_counts(test_client, selected, failure):
    selected["state"]["failure"] = failure
    response = await test_client.get(selected["path"], params={"configuration_revision": 1})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "unknown"
    assert "selected_files" not in result["sources"][0] and "application/main.py" not in response.text
    assert selected["state"]["exchanges"] == selected["state"]["revocations"] == 1


@pytest.mark.parametrize("failure", ["foreign", "revoke"])
async def test_current_gitlab_ownership_is_required_before_and_after_metadata(test_client, selected, failure):
    selected["state"]["failure"] = failure
    response = await test_client.get(selected["path"], params={"configuration_revision": 1})
    assert response.status_code == 404, response.text
    assert "application/main.py" not in response.text
    assert selected["state"]["exchanges"] == selected["state"]["revocations"] == 1


async def test_gitlab_preflight_exclusions_prevent_even_file_metadata_reads(test_client, db_session, selected):
    await db_session.execute(
        update(ConfigurationVersion)
        .where(
            ConfigurationVersion.configuration_id == selected["configuration_id"],
        )
        .values(settings={**selected["settings"], "exclusions": ["application/"]})
    )
    await db_session.commit()
    response = await test_client.get(selected["path"], params={"configuration_revision": 1})
    assert response.status_code == 200, response.text
    source = response.json()["sources"][0]
    assert source["selected_files"] == 0 and source["excluded_entries"] == 1
    assert source["coverage_scope"] == "selected_paths" and source["reasons"] == ["empty_source_selection"]
    assert all(method == "GET" for method, _ in selected["state"]["metadata_requests"])
