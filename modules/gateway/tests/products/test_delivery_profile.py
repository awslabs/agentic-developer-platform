"""Delivery configuration is shared metadata with source-scoped references."""

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.products.delivery_profile import DeliveryPatch, apply, view

REPO = "a" * 32
RESOURCES = [{"id": REPO, "kind": "repository", "provider": "github"}]
ENVS = {"prod": {"name": "Customer demo", "environment_class": "production"}}
PIPELINE = {
    "name": "Deploy",
    "repository_id": REPO,
    "workflow_id": "123",
    "purpose": "deployment",
    "environment_id": "prod",
    "deployment_environment": "customer-demo",
}


def test_profile_delivery_roundtrip_order_and_environment_removal():
    settings = {}
    patch = DeliveryPatch.model_validate(
        {"pipelines": {"deploy": PIPELINE}, "promotion": [{"environment_id": "prod", "approval_required": True}]}
    ).model_dump(exclude_unset=True)
    apply(settings, patch, RESOURCES, ENVS, ENVS)
    result = view(settings, RESOURCES, ENVS)
    assert result["pipelines"][0]["workflow_id"] == "123"
    assert result["promotion"] == patch["promotion"]
    assert result["artifact_strategy"] == "same_artifact"
    with pytest.raises(HTTPException):
        apply(settings, {}, RESOURCES, ENVS, {})
    apply(settings, {"pipelines": {"deploy": None}, "promotion": []}, RESOURCES, ENVS, {})
    assert view(settings, RESOURCES, {})["pipelines"] == []


def test_hidden_sources_are_redacted_and_cannot_be_overwritten():
    settings = {"delivery": {"pipelines": {"deploy": PIPELINE}}}
    assert view(settings, [], ENVS)["pipelines"] == []
    assert not view(settings, [], ENVS)["editable"]
    with pytest.raises(HTTPException) as error:
        apply(settings, {"pipelines": {"deploy": None}}, [], ENVS, ENVS)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException):
        apply({}, {"pipelines": {"deploy": PIPELINE}}, [], ENVS, ENVS)
    apply(settings, {}, [], ENVS, ENVS)
    assert settings["delivery"]["pipelines"]["deploy"] == PIPELINE


@pytest.mark.parametrize(
    "patch",
    [
        {"promotion": [{"environment_id": "prod"}, {"environment_id": "prod"}]},
        {"pipelines": {"x": {**PIPELINE, "environment_id": None}}},
        {"pipelines": {"x": {**PIPELINE, "purpose": "test"}}},
        {"run_now": True},
    ],
)
def test_invalid_configuration_is_rejected(patch):
    with pytest.raises(ValidationError):
        DeliveryPatch.model_validate(patch)


def test_same_workflow_cannot_be_duplicated_for_same_target_but_can_target_another():
    settings = {"delivery": {"pipelines": {"one": PIPELINE}}}
    with pytest.raises(HTTPException):
        apply(settings, {"pipelines": {"two": PIPELINE}}, RESOURCES, ENVS, ENVS)
    envs = {**ENVS, "staging": {"name": "Staging"}}
    apply(settings, {"pipelines": {"two": {**PIPELINE, "environment_id": "staging"}}}, RESOURCES, envs, envs)
    assert len(view(settings, RESOURCES, envs)["pipelines"]) == 2


def graph():
    second = "b" * 32
    resources = RESOURCES + [{"id": second, "kind": "repository", "provider": "gitlab"}]
    patch = DeliveryPatch.model_validate(
        {
            "components": {"web": {"name": "Frontend", "repository_ids": [REPO]}, "api": {"name": "Backend", "repository_ids": [second]}},
            "environment_sources": {
                "github-prod": {"repository_id": REPO, "environment_id": "prod", "native_id": "7", "name": "production"},
                "gitlab-prod": {"repository_id": second, "environment_id": "prod", "native_id": "7", "name": "live"},
            },
            "pipelines": {
                "web": {**PIPELINE, "component_id": "web", "environment_source_id": "github-prod"},
                "api": {
                    **PIPELINE,
                    "repository_id": second,
                    "workflow_id": ".gitlab-ci.yml",
                    "component_id": "api",
                    "environment_source_id": "gitlab-prod",
                },
            },
        }
    ).model_dump(exclude_unset=True)
    settings = {}
    apply(settings, patch, resources, ENVS, ENVS)
    return settings, resources


def test_multiple_provider_repositories_share_one_product_environment():
    settings, resources = graph()
    result = view(settings, resources, ENVS)
    assert {row["environment_id"] for row in result["environment_sources"]} == {"prod"}
    assert len(result["components"]) == len(result["pipelines"]) == 2
    assert {row["native_id"] for row in result["environment_sources"]} == {"7"}  # IDs are repository-scoped.
    assert result["editable"]


@pytest.mark.parametrize(
    "patch",
    [
        {"components": {"web": None}},
        {"components": {"web": {"name": "Web", "repository_ids": ["b" * 32]}}},
        {"environment_sources": {"github-prod": None}},
        {"environment_sources": {"github-prod": {"repository_id": REPO, "environment_id": "stage", "native_id": "7", "name": "production"}}},
        {"pipelines": {"web": {**PIPELINE, "component_id": "api"}}},
        {"pipelines": {"web": {**PIPELINE, "environment_source_id": "gitlab-prod"}}},
    ],
)
def test_graph_edits_cannot_leave_dangling_or_cross_repository_references(patch):
    import copy

    settings, resources = graph()
    original = copy.deepcopy(settings)
    with pytest.raises(HTTPException):
        apply(settings, patch, resources, {**ENVS, "stage": {}}, {**ENVS, "stage": {}})
    assert settings == original


def test_atomic_removal_and_monorepo_components():
    settings, resources = graph()
    apply(settings, {"pipelines": {"web": None}, "components": {"web": None}, "environment_sources": {"github-prod": None}}, resources, ENVS, ENVS)
    assert [row["id"] for row in view(settings, resources, ENVS)["components"]] == ["api"]
    apply(settings, {"components": {"worker": {"name": "Worker", "repository_ids": ["b" * 32]}}}, resources, ENVS, ENVS)
    assert len(view(settings, resources, ENVS)["components"]) == 2


def test_redaction_preserves_product_environment_but_hides_provider_details():
    settings, resources = graph()
    result = view(settings, resources[:1], ENVS)
    assert [row["id"] for row in result["components"]] == ["web"]
    assert [row["id"] for row in result["environment_sources"]] == ["github-prod"]
    assert [row["id"] for row in result["pipelines"]] == ["web"]
    assert not result["editable"]
    with pytest.raises(HTTPException):
        apply(settings, {"components": {"web": None}}, resources[:1], ENVS, ENVS)
    apply(settings, {}, resources[:1], ENVS, ENVS)
    assert "api" in settings["delivery"]["pipelines"]


def test_duplicate_native_environment_cannot_map_to_two_product_environments():
    settings, resources = graph()
    with pytest.raises(HTTPException) as error:
        apply(
            settings,
            {"environment_sources": {"duplicate": {"repository_id": REPO, "environment_id": "stage", "native_id": "7", "name": "production"}}},
            resources,
            ENVS,
            {**ENVS, "stage": {}},
        )
    assert error.value.detail["code"] == "delivery_environment_source_duplicate"


def test_one_workflow_can_target_two_native_environments_in_shared_production():
    settings, resources = graph()
    apply(
        settings,
        {
            "environment_sources": {"github-eu": {"repository_id": REPO, "environment_id": "prod", "native_id": "8", "name": "production-eu"}},
            "pipelines": {"web-eu": {**PIPELINE, "component_id": "web", "environment_source_id": "github-eu"}},
        },
        resources,
        ENVS,
        ENVS,
    )
    assert len(view(settings, resources, ENVS)["pipelines"]) == 3
