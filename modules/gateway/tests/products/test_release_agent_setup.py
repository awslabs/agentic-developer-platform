"""Release Agent setup is a Product configuration draft, not a Task admission."""

from sqlalchemy import func, select

from src.products.configuration import ProjectConfiguration
from src.products.models import ProductOperation
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i08_api import mutation

pytest_plugins = ("tests.products.test_i01",)


async def test_release_setup_saves_and_reloads_without_dispatch(test_client, db_session, member):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    root = f"/v1/products/{product_id}/projects/{project_id}"
    setup = {
        "target_environment_id": "staging",
        "pipeline_id": "release",
        "critical_checks": ["integration", "smoke"],
        "schedule": "02:30",
        "timezone": "UTC",
        "schedule_enabled": False,
        "source_branch": None,
        "allow_repair": False,
        "max_repair_attempts": 2,
    }
    saved = await test_client.patch(
        root + "/configuration", json={"configuration": {"release_agent_setup": setup}}, headers=mutation(1, "release_setup_draft_01")
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["configuration"]["release_agent_setup"] == setup
    loaded = await test_client.get(root)
    assert loaded.status_code == 200
    assert loaded.json()["configuration"]["release_agent_setup"] == setup
    assert loaded.json()["revision"] == 2
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == "updateProject")) == 1


def test_release_draft_keeps_explicit_choices_without_execution_references():
    config = ProjectConfiguration.model_validate({"release_agent_setup": {"target_environment_id": "staging", "critical_checks": ["smoke"]}})
    assert config.model_dump(exclude_none=True)["release_agent_setup"]["target_environment_id"] == "staging"
    assert config.release_agent is None


async def test_null_configuration_returns_validation_error(test_client, db_session, member):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201
    root = f"/v1/products/{created.json()['product_id']}/projects/{created.json()['project_id']}"
    result = await test_client.patch(root + "/configuration", json={"configuration": None}, headers=mutation(1, "release_null_configuration"))
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "validation_error"
    assert (await test_client.get(root)).json()["revision"] == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == "updateProject")) == 0
