from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.agentauth.task_admission import TaskAdmissionError
from src.agentauth.task_release_settings import freeze_release_settings, freeze_release_supervision, validate_frozen_release_settings
from src.products.configuration import ProjectConfiguration
from src.products.models import Product, Project
from src.products.shared_profile import resource_id
from src.products.work_scope import ProjectAttribution

SCOPE = ProjectAttribution("tenant", "product", "project", 1)
SOURCE_SHA = "a" * 40
REPOSITORY = {"alias": "app", "binding": {"provider": "github", "repository_id": "123", "source_revision": SOURCE_SHA}}
SOURCE = SimpleNamespace(kind="repository", provider="github", namespace="27", native_id="123", status="healthy")
RESOURCE_ID = resource_id(SOURCE)
PIPELINE = {
    "name": "Deploy staging",
    "repository_id": RESOURCE_ID,
    "workflow_id": "release.yml",
    "purpose": "deployment",
    "environment_id": "staging",
    "deployment_environment": "staging",
}
RELEASE_CONTRACT = {
    "schema_version": 2,
    "connection_id": "connection",
    "resource_kind": "eks-deployment",
    "resource_id": "fixture-cluster/staging/api",
    "definition_revision": SOURCE_SHA,
    "baseline_revision": SOURCE_SHA,
    "workflow_inputs": {"environment": "staging"},
    "required_checks": ["integration"],
}
PROFILE = {
    "delivery": {"pipelines": {"build": PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}}},
    "environments": {"staging": {"name": "Staging", "deployment_target": RELEASE_CONTRACT["resource_id"]}},
}


def reference(record_type, record_id, revision="1"):
    return {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "connection",
        "record_type": record_type,
        "record_id": record_id,
        "record_revision": revision,
    }


def settings():
    return {
        "environment": reference("environment", "staging"),
        "components": [reference("component", "api")],
        "pipeline": reference("pipeline", "build"),
        "sources": [reference("repository_commit", "123", SOURCE_SHA)],
        "critical_suites": [reference("test_suite", "integration")],
        "allow_repair": True,
    }


async def test_saved_product_setup_freezes_inherited_release_contract():
    draft = {"target_environment_id": "staging", "pipeline_id": "build", "critical_checks": ["smoke"]}
    frozen = await freeze_release_settings(
        Database(configuration={"release_agent_setup": draft}),
        scope=SCOPE,
        selection={"configuration_revision": 3},
        repository=REPOSITORY,
    )
    config = frozen["configuration"]
    assert config["pipeline"]["record_id"] == "build"
    assert config["environment"]["record_id"] == "staging"
    assert config["components"][0]["record_id"] == "api"
    assert config["sources"][0]["record_revision"] == SOURCE_SHA
    assert {check["record_id"] for check in config["critical_suites"]} == {"integration", "smoke"}
    assert config["max_repair_attempts"] == 2 and config["allow_repair"] is False
    assert validate_frozen_release_settings(frozen, selection={"configuration_revision": 3}, scope=vars(SCOPE), repository=REPOSITORY)


@pytest.mark.parametrize(
    "draft",
    [
        {"target_environment_id": "production", "pipeline_id": "build"},
        {"target_environment_id": "staging", "pipeline_id": "missing"},
        {"target_environment_id": "staging", "pipeline_id": "build", "source_branch": "unapproved"},
    ],
)
async def test_saved_setup_refuses_missing_or_conflicting_profile_selection(draft):
    with pytest.raises(TaskAdmissionError, match="release_configuration_unavailable"):
        await freeze_release_settings(
            Database(configuration={"release_agent_setup": draft}),
            scope=SCOPE,
            selection={"configuration_revision": 3},
            repository=REPOSITORY,
        )


@pytest.mark.parametrize("change", [None, "other_owner", "other_project", "disabled", "stale_node", "missing_plan", "unselected"])
async def test_release_supervision_requires_matching_owner_project_node_and_live_plan(monkeypatch, change):
    from src.orchestration import supervisor

    flow_id, node_id = "f" * 36, "n" * 36
    flow = SimpleNamespace(id=flow_id, product_id="product", project_id="project")
    node = SimpleNamespace(id=node_id, attempts=1, state="running")
    setting = SimpleNamespace(owner_id="owner", enabled=True, revision=2)
    values = [flow, node, setting]
    database = SimpleNamespace(scalar=AsyncMock(side_effect=values))
    monkeypatch.setattr(supervisor, "live_scope", lambda *args: _live_plan(change))
    if change == "other_owner":
        setting.owner_id = "other"
    elif change == "other_project":
        flow.project_id = "other"
    elif change == "disabled":
        setting.enabled = False
    elif change == "stale_node":
        node.state = "passed"
    reference = {"flow_id": flow_id, "node_id": node_id}
    if change == "unselected":
        reference["other"] = "unselected"
    if change is not None:
        with pytest.raises(TaskAdmissionError, match="release_supervision_unavailable"):
            await freeze_release_supervision(database, reference=reference, scope=SCOPE, principal="human:owner")
        return
    assert await freeze_release_supervision(database, reference=reference, scope=SCOPE, principal="human:owner") == {
        **reference,
        "attempt": 1,
        "setting_revision": 2,
        "plan_version": 3,
    }


async def _live_plan(change):
    return None if change == "missing_plan" else SimpleNamespace(plan_version=3)


class Database:
    def __init__(self, configuration=None, revision=3, profile=None, sources=None):
        self.configuration = configuration or {"release_agent": settings()}
        self.revision = revision
        self.profile = PROFILE if profile is None else profile
        self.sources = [SOURCE] if sources is None else sources

    async def get(self, model, key):
        assert key in {("tenant", "product"), ("tenant", "project")}
        if model is Product:
            return SimpleNamespace(tenant_id="tenant", id="product", revision=self.revision, archived_at=None, profile_configuration=self.profile)
        assert model is Project
        return SimpleNamespace(configuration=self.configuration, archived_at=None)

    async def execute(self, statement):
        return SimpleNamespace(all=lambda: [(source, SimpleNamespace()) for source in self.sources])


@pytest.mark.asyncio
async def test_release_settings_are_frozen_at_product_revision_and_selected_commit():
    frozen = await freeze_release_settings(Database(), scope=SCOPE, selection={"configuration_revision": 3}, repository=REPOSITORY)
    assert frozen["configuration_revision"] == 3
    assert frozen["configuration"]["sources"][0]["record_revision"] == SOURCE_SHA
    assert frozen["pipeline"]["workflow_id"] == "release.yml"
    assert frozen["repository_resource_id"] == RESOURCE_ID
    assert validate_frozen_release_settings(frozen, selection={"configuration_revision": 3}, scope=vars(SCOPE), repository=REPOSITORY)
    assert ProjectConfiguration.model_validate({"release_agent": settings()}).release_agent.max_repair_attempts == 2


@pytest.mark.asyncio
async def test_missing_delivery_contract_is_refused_before_task_admission():
    profile = PROFILE | {"delivery": {"pipelines": {"build": PIPELINE}}}
    with pytest.raises(TaskAdmissionError, match="release_pipeline_unavailable"):
        await freeze_release_settings(Database(profile=profile), scope=SCOPE, selection={"configuration_revision": 3}, repository=REPOSITORY)


@pytest.mark.asyncio
async def test_product_release_contract_is_bound_to_source_suites_target_and_component():
    pipeline = PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}
    profile = PROFILE | {
        "delivery": {"pipelines": {"build": pipeline}},
        "environments": {"staging": {"name": "Staging", "deployment_target": RELEASE_CONTRACT["resource_id"]}},
    }
    frozen = await freeze_release_settings(Database(profile=profile), scope=SCOPE, selection={"configuration_revision": 3}, repository=REPOSITORY)
    assert frozen["pipeline"]["release_contract"]["required_checks"] == ["integration"]
    assert validate_frozen_release_settings(frozen, selection={"configuration_revision": 3}, scope=vars(SCOPE), repository=REPOSITORY)
    assert not validate_frozen_release_settings(
        frozen | {"pipeline": frozen["pipeline"] | {"release_contract": frozen["pipeline"]["release_contract"] | {"baseline_revision": "f" * 40}}},
        selection={"configuration_revision": 3},
        scope=vars(SCOPE),
        repository=REPOSITORY,
    )
    with pytest.raises(TaskAdmissionError, match="release_pipeline_unavailable"):
        await freeze_release_settings(
            Database(profile=profile | {"environments": {"staging": {"name": "Staging"}}}),
            scope=SCOPE,
            selection={"configuration_revision": 3},
            repository=REPOSITORY,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"connection_id": "other"},
        {"baseline_revision": "f" * 40},
        {"required_checks": ["unselected"]},
        {"workflow_inputs": {"environment": "production"}},
    ],
)
async def test_product_release_contract_rejects_unselected_authority(override):
    pipeline = PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT | override}
    profile = PROFILE | {
        "delivery": {"pipelines": {"build": pipeline}},
        "environments": {"staging": {"name": "Staging", "deployment_target": RELEASE_CONTRACT["resource_id"]}},
    }
    with pytest.raises(TaskAdmissionError):
        await freeze_release_settings(Database(profile=profile), scope=SCOPE, selection={"configuration_revision": 3}, repository=REPOSITORY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selection", "configuration", "repository"),
    [
        ({"configuration_revision": 2}, None, REPOSITORY),
        ({"configuration_revision": 3, "pipeline": "other"}, None, REPOSITORY),
        (
            {"configuration_revision": 3},
            {"release_agent": {**settings(), "pipeline": reference("pipeline", "build") | {"tenant_id": "other"}}},
            REPOSITORY,
        ),
        ({"configuration_revision": 3}, None, {"alias": "app", "binding": {"repository_id": "123", "source_revision": "b" * 40}}),
        ({"configuration_revision": 3}, {"release_agent": {**settings(), "sources": [reference("repository_commit", "123", "latest")]}}, REPOSITORY),
        ({"configuration_revision": 3}, {"release_agent": {**settings(), "pipeline": None}}, REPOSITORY),
    ],
)
async def test_release_requires_current_revision_and_unambiguous_bound_inputs(selection, configuration, repository):
    with pytest.raises(TaskAdmissionError):
        await freeze_release_settings(Database(configuration), scope=SCOPE, selection=selection, repository=repository)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "sources"),
    [
        ({}, None),
        ({"delivery": {"pipelines": {}}, "environments": PROFILE["environments"]}, None),
        ({**PROFILE, "delivery": {"pipelines": {"build": {**PIPELINE, "purpose": "test", "environment_id": None}}}}, None),
        ({**PROFILE, "delivery": {"pipelines": {"build": {**PIPELINE, "repository_id": "a" * 32}}}}, None),
        ({**PROFILE, "delivery": {"pipelines": {"build": {**PIPELINE, "environment_id": "other"}}}}, None),
        (PROFILE, [SimpleNamespace(**(vars(SOURCE) | {"status": "revoked"}))]),
    ],
)
async def test_release_rejects_unbound_or_ambiguous_product_pipeline(profile, sources):
    with pytest.raises(TaskAdmissionError):
        await freeze_release_settings(
            Database(profile=profile, sources=sources), scope=SCOPE, selection={"configuration_revision": 3}, repository=REPOSITORY
        )


def test_frozen_pipeline_cannot_be_replaced_with_another_workflow():
    frozen = {
        "configuration_revision": 3,
        "configuration": ProjectConfiguration.model_validate({"release_agent": settings()}).release_agent.model_dump(),
        "pipeline": {**PIPELINE, "component_id": None, "environment_source_id": None},
        "repository_resource_id": RESOURCE_ID,
    }
    assert validate_frozen_release_settings(frozen, selection={"configuration_revision": 3}, scope=vars(SCOPE), repository=REPOSITORY)
    assert not validate_frozen_release_settings(
        frozen | {"pipeline": frozen["pipeline"] | {"purpose": "test"}},
        selection={"configuration_revision": 3},
        scope=vars(SCOPE),
        repository=REPOSITORY,
    )


def test_release_settings_cannot_increase_attempt_limit_or_omit_timezone():
    with pytest.raises(ValidationError):
        ProjectConfiguration.model_validate({"release_agent": {**settings(), "max_repair_attempts": 3}})
    with pytest.raises(ValidationError):
        ProjectConfiguration.model_validate({"release_agent": {**settings(), "schedule": "0 2 * * *"}})


def test_release_settings_are_bound_to_scope_and_cannot_supply_new_fields():
    frozen = {
        "configuration_revision": 3,
        "configuration": ProjectConfiguration.model_validate({"release_agent": settings()}).release_agent.model_dump(),
    }
    assert not validate_frozen_release_settings(
        frozen, selection={"configuration_revision": 3}, scope=vars(replace(SCOPE, project_id="other")), repository=REPOSITORY
    )
    assert not validate_frozen_release_settings(
        frozen | {"token": "untrusted"}, selection={"configuration_revision": 3}, scope=vars(SCOPE), repository=REPOSITORY
    )
