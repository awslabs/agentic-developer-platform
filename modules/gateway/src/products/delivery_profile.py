"""Shared delivery intent. References are metadata, never execution grants."""

from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

ResourceID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
EntryID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]


class DeliveryPipeline(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    repository_id: ResourceID
    workflow_id: str = Field(min_length=1, max_length=200)
    purpose: Literal["build", "test", "deployment", "promotion"]
    environment_id: EntryID | None = None
    deployment_environment: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def target_required(self):
        if self.purpose in ("deployment", "promotion") and not self.environment_id:
            raise ValueError("Choose the environment this pipeline deploys or promotes to")
        if self.purpose != "deployment" and self.deployment_environment:
            raise ValueError("Only deployment pipelines define deployment evidence matching")
        return self


class PromotionStage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment_id: EntryID
    approval_required: bool = True


class DeliveryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pipelines: dict[EntryID, DeliveryPipeline | None] = Field(default_factory=dict, max_length=100)
    promotion: list[PromotionStage] | None = Field(default=None, max_length=20)
    artifact_strategy: Literal["same_artifact", "rebuild"] | None = None

    @model_validator(mode="after")
    def unique_stages(self):
        if self.promotion is not None and len({stage.environment_id for stage in self.promotion}) != len(self.promotion):
            raise ValueError("Each environment may appear once in the promotion order")
        return self


def visible_pipeline(pipeline, resources, named):
    repo = resources.get(pipeline["repository_id"], {})
    return (
        repo.get("kind") == "repository"
        and repo.get("provider") in ("github", "gitlab")
        and (pipeline.get("environment_id") is None or pipeline["environment_id"] in named)
    )


def view(settings, resources, named):
    delivery = settings.get("delivery", {})
    by_id = {r["id"]: r for r in resources}
    pipelines = [{"id": key, **value} for key, value in delivery.get("pipelines", {}).items() if visible_pipeline(value, by_id, named)]
    stages = [stage for stage in delivery.get("promotion", []) if stage["environment_id"] in named]
    return {
        "schema_version": "product-delivery/1.0",
        "pipelines": pipelines,
        "promotion": stages,
        "artifact_strategy": delivery.get("artifact_strategy", "same_artifact"),
        "editable": len(pipelines) == len(delivery.get("pipelines", {})) and len(stages) == len(delivery.get("promotion", [])),
    }


def apply(settings, patch, resources, current_named, named):
    """Validate the resulting graph atomically, including environment removals."""
    original = settings.get("delivery", {})
    if patch and not view(settings, resources, current_named)["editable"]:
        raise HTTPException(409, detail={"code": "delivery_sources_unavailable"})
    result = {**original, "pipelines": dict(original.get("pipelines", {}))}
    for key, value in patch.get("pipelines", {}).items():
        if value is None:
            result["pipelines"].pop(key, None)
        else:
            result["pipelines"][key] = value
    for key in ("promotion", "artifact_strategy"):
        if patch.get(key) is not None:
            result[key] = patch[key]
    by_id = {r["id"]: r for r in resources}
    if len(result["pipelines"]) > 100:
        raise HTTPException(422, detail={"code": "delivery_pipeline_limit"})
    for pipeline in result["pipelines"].values():
        # Existing hidden references survive unrelated edits; they cannot be used
        # to add or change delivery configuration through a redacted view.
        if not visible_pipeline(pipeline, by_id, named):
            if pipeline in original.get("pipelines", {}).values() and not visible_pipeline(pipeline, by_id, current_named):
                continue
            code = (
                "delivery_environment_in_use"
                if pipeline.get("environment_id") in current_named and pipeline["environment_id"] not in named
                else "delivery_source_unavailable"
            )
            raise HTTPException(422, detail={"code": code})
    for stage in result.get("promotion", []):
        if stage["environment_id"] not in named and (stage not in original.get("promotion", []) or stage["environment_id"] in current_named):
            raise HTTPException(422, detail={"code": "delivery_environment_in_use"})
    identities = [(p["repository_id"], p["workflow_id"], p.get("environment_id")) for p in result["pipelines"].values()]
    if len(set(identities)) != len(identities):
        raise HTTPException(422, detail={"code": "delivery_pipeline_duplicate"})
    if original or patch:
        settings["delivery"] = result
