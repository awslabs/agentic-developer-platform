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
