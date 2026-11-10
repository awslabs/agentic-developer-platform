"""A Product-owned GitLab planning session never resolves a GitHub installation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.orchestration import gitlab_planning, intake_routes, repository_binding
from src.shared.database import get_db
from tests.orchestration.test_intake_routes import ORG, OWNER, SESSION, SESSIONS, a_live_row, build_app

CONNECTION = {"provider": "gitlab", "instance": "https://gitlab.example.test", "project_id": 5}
REPO = "tenant/product/service"


def test_native_session_persists_connection_and_derives_product_plan(monkeypatch):
    from src.products.work_scope import ProjectAttribution

    app, ingest = build_app(
        rows=[a_live_row(intake_repository=REPO, intake_issue="3", intake_product_id="product-a", intake_repository_connection=CONNECTION)],
        drafts={f"session#{SESSION}": {"intent": "Deliver feature", "outcomes": ["Feature works", "No regression"]}},
    )
    db = AsyncMock(get=AsyncMock(return_value=SimpleNamespace(project_id="project-a")))

    async def database():
        yield db

    app.dependency_overrides[get_db] = database
    monkeypatch.setattr(intake_routes, "_check_product", AsyncMock())
    github = AsyncMock(side_effect=AssertionError("GitHub must not be consulted"))
    monkeypatch.setattr(intake_routes, "_available_repositories", github)
    monkeypatch.setattr("src.products.routes.current_owner", AsyncMock(return_value=SimpleNamespace(id=OWNER)))
    monkeypatch.setattr("src.products.work_scope.resolve_project", AsyncMock(return_value=ProjectAttribution(ORG, "product-a", "project-a", 1)))
    monkeypatch.setattr("src.products.work_scope.bind_run", AsyncMock())

    async def verified(_db, **scope):
        assert scope["tenant_id"] == ORG
        assert scope["connection"].model_dump() == CONNECTION
        assert (scope["product_id"], scope["project_id"]) == ("product-a", "project-a")
        assert scope.get("installation_id") is None
        return repository_binding.VerifiedRepository(
            "gitlab", 5, REPO, None, REPO, scope["issue"], scope["operation"], 53, "53", CONNECTION["instance"]
        )

    monkeypatch.setattr(repository_binding, "resolve_story_repository", verified)
    monkeypatch.setattr(gitlab_planning, "resolve_story_repository", verified)
    tracker = SimpleNamespace(read_issue_body=AsyncMock(return_value="Accepted issue context"), read_sub_issues=AsyncMock(return_value=[]))
    monkeypatch.setattr(gitlab_planning, "tracker", AsyncMock(return_value=tracker))
    with TestClient(app) as client:
        started = client.post(
            SESSIONS,
            json={
                "message": "Deliver feature",
                "product_id": "product-a",
                "project_id": "project-a",
                "repository": REPO,
                "issue": "3",
                "repository_connection": CONNECTION,
            },
        )
        assert started.status_code == 202, started.text
        assert ingest.payloads[0]["repository_connection"] == CONNECTION
        assert client.get(f"{SESSIONS}/{SESSION}").json()["repository_connection"] == CONNECTION
        planned = client.post(f"{SESSIONS}/{SESSION}/plan", json={})
        assert planned.status_code == 200, planned.text
        proposal = planned.json()["proposal"]
        assert (proposal["product_id"], proposal["project_id"]) == ("product-a", "project-a")
        assert all(n["repository_connection"] == CONNECTION for n in proposal["nodes"] if n["kind"] == "story")
        changed = client.post(f"{SESSIONS}/{SESSION}/plan", json={"repository_connection": {**CONNECTION, "instance": "https://other.example.test"}})
        assert changed.status_code == 422
        assert changed.json()["detail"]["error"] == "repository_changed"
    github.assert_not_awaited()


@pytest.mark.parametrize("project_id, expected", [(None, [5]), ("project-launch", [6])])
def test_repository_picker_respects_product_project_and_live_registration(monkeypatch, project_id, expected):
    from src.agentauth.bootstrap import BootstrapRefusedError

    app, _ = build_app()
    monkeypatch.setattr(intake_routes, "_check_product", AsyncMock())

    def binding(project, **changes):
        return SimpleNamespace(
            **{
                "source": "gitlab",
                "tenant_id": ORG,
                "product_id": "product-a",
                "adp_project_id": "project-base" if project == 5 else "project-launch",
                "instance": CONNECTION["instance"],
                "project_id": project,
                "repo": f"tenant/product/repo-{project}",
                **changes,
            }
        )

    bindings = [binding(5), binding(6), binding(7), binding(8, tenant_id="other-tenant"), binding(9, product_id="other-product")]
    monkeypatch.setattr("src.agentauth.root_bindings.root_bindings", lambda: bindings)

    async def resolve(_db, root, **_):
        assert root.tenant_id == ORG and root.product_id == "product-a"
        if root.project_id == 7:
            raise BootstrapRefusedError("Project is no longer active")
        return None, SimpleNamespace(is_base=root.project_id == 5), None

    monkeypatch.setattr("src.agentauth.gitlab_execution.resolve_project", resolve)
    with TestClient(app) as client:
        result = client.get(
            "/orchestration/intake/gitlab-repositories", params={"product_id": "product-a", **({"project_id": project_id} if project_id else {})}
        )
    assert result.status_code == 200, result.text
    assert [item["repository_connection"]["project_id"] for item in result.json()] == expected


def test_repository_picker_refuses_inaccessible_product_before_listing(monkeypatch):
    from src.orchestration.planning import PlanningError

    app, _ = build_app()
    monkeypatch.setattr(intake_routes, "_check_product", AsyncMock(side_effect=PlanningError("product_unavailable", "Unavailable")))
    with TestClient(app) as client:
        result = client.get("/orchestration/intake/gitlab-repositories", params={"product_id": "other-product"})
    assert result.status_code == 422
    assert result.json()["detail"]["error"] == "product_unavailable"
