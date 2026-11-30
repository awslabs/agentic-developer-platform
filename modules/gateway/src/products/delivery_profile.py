"""Product delivery graph. Provider environments are references, never execution grants."""

from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from src.orchestration.delivery_contract import DeliveryContract

ResourceID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
EntryID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    repository_ids: list[ResourceID] = Field(min_length=1, max_length=100)

    @field_validator("repository_ids")
    @classmethod
    def unique_repositories(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Select each repository once")
        return value


class EnvironmentSource(BaseModel):
    """A repository-scoped GitHub/GitLab environment mapped to a Product environment."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    repository_id: ResourceID
    environment_id: EntryID
    native_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    name: str = Field(min_length=1, max_length=255)
    url: str = Field(default="", max_length=2048)
    target_resource_id: ResourceID | None = None

    @field_validator("url")
    @classmethod
    def safe_url(cls, value):
        if not value:
            return value
        parsed = HttpUrl(value)
        if parsed.scheme != "https" or parsed.username or parsed.password or "\\" in value or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError("Use an HTTPS application URL without credentials")
        return str(parsed)


class DeliveryPipeline(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    repository_id: ResourceID
    workflow_id: str = Field(min_length=1, max_length=200)
    purpose: Literal["build", "test", "deployment", "promotion"]
    environment_id: EntryID | None = None
    deployment_environment: str = Field(default="", max_length=128)
    component_id: EntryID | None = None
    environment_source_id: EntryID | None = None
    release_contract: DeliveryContract | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def target_required(self):
        if self.purpose in ("deployment", "promotion") and not self.environment_id:
            raise ValueError("Choose the environment this pipeline deploys or promotes to")
        if self.purpose != "deployment" and self.deployment_environment:
            raise ValueError("Only deployment pipelines define deployment evidence matching")
        if self.environment_source_id and not self.environment_id:
            raise ValueError("A repository environment must have a Product environment")
        if self.release_contract is not None and (
            self.purpose != "deployment" or self.release_contract.workflow_inputs.get("environment") != self.deployment_environment
        ):
            raise ValueError("Release contract must select the deployment environment")
        return self


class PromotionStage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment_id: EntryID
    approval_required: bool = True


class DeliveryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pipelines: dict[EntryID, DeliveryPipeline | None] = Field(default_factory=dict, max_length=100)
    components: dict[EntryID, Component | None] = Field(default_factory=dict, max_length=100)
    environment_sources: dict[EntryID, EnvironmentSource | None] = Field(default_factory=dict, max_length=200)
    promotion: list[PromotionStage] | None = Field(default=None, max_length=20)
    artifact_strategy: Literal["same_artifact", "rebuild"] | None = None

    @model_validator(mode="after")
    def unique_stages(self):
        if self.promotion is not None and len({stage.environment_id for stage in self.promotion}) != len(self.promotion):
            raise ValueError("Each environment may appear once in the promotion order")
        return self


def repository_visible(rid, resources):
    repo = resources.get(rid, {})
    return repo.get("kind") == "repository" and repo.get("provider") in ("github", "gitlab")


def visible_pipeline(pipeline, resources, named):
    return repository_visible(pipeline["repository_id"], resources) and (
        pipeline.get("environment_id") is None or pipeline["environment_id"] in named
    )


def view(settings, resources, named):
    delivery = settings.get("delivery", {})
    by_id = {r["id"]: r for r in resources}
    components = {
        key: value for key, value in delivery.get("components", {}).items() if all(repository_visible(rid, by_id) for rid in value["repository_ids"])
    }
    sources = {
        key: value
        for key, value in delivery.get("environment_sources", {}).items()
        if repository_visible(value["repository_id"], by_id)
        and value["environment_id"] in named
        and (not value.get("target_resource_id") or value["target_resource_id"] in by_id)
    }
    pipelines = [
        {"id": key, **value}
        for key, value in delivery.get("pipelines", {}).items()
        if visible_pipeline(value, by_id, named)
        and (not value.get("component_id") or value["component_id"] in components)
        and (not value.get("environment_source_id") or value["environment_source_id"] in sources)
    ]
    stages = [stage for stage in delivery.get("promotion", []) if stage["environment_id"] in named]
    return {
        "schema_version": "product-delivery/1.0",
        "pipelines": pipelines,
        "components": [{"id": key, **value} for key, value in components.items()],
        "environment_sources": [{"id": key, **value} for key, value in sources.items()],
        "promotion": stages,
        "artifact_strategy": delivery.get("artifact_strategy", "same_artifact"),
        "editable": all(
            (
                len(pipelines) == len(delivery.get("pipelines", {})),
                len(stages) == len(delivery.get("promotion", [])),
                len(components) == len(delivery.get("components", {})),
                len(sources) == len(delivery.get("environment_sources", {})),
            )
        ),
    }


def apply(settings, patch, resources, current_named, named):
    """Validate the resulting graph atomically, including removals and remapping."""
    original = settings.get("delivery", {})
    before = view(settings, resources, current_named)
    if patch and not before["editable"]:
        raise HTTPException(409, detail={"code": "delivery_sources_unavailable"})
    result = dict(original)
    for collection, limit in (("pipelines", 100), ("components", 100), ("environment_sources", 200)):
        result[collection] = dict(original.get(collection, {}))
        for key, value in patch.get(collection, {}).items():
            if value is None:
                result[collection].pop(key, None)
            else:
                result[collection][key] = value
        if len(result[collection]) > limit:
            raise HTTPException(422, detail={"code": "delivery_configuration_limit"})
    for key in ("promotion", "artifact_strategy"):
        if patch.get(key) is not None:
            result[key] = patch[key]
    by_id = {r["id"]: r for r in resources}

    def hidden_unchanged(collection, key, value):
        return original.get(collection, {}).get(key) == value and key not in {row["id"] for row in before[collection]}

    for key, component in result["components"].items():
        if hidden_unchanged("components", key, component):
            continue
        if not all(repository_visible(rid, by_id) for rid in component["repository_ids"]):
            raise HTTPException(422, detail={"code": "delivery_source_unavailable"})
    names = [value["name"].casefold() for value in result["components"].values()]
    if len(names) != len(set(names)):
        raise HTTPException(422, detail={"code": "delivery_component_names_must_be_unique"})
    for key, source in result["environment_sources"].items():
        if source["environment_id"] in current_named and source["environment_id"] not in named:
            raise HTTPException(422, detail={"code": "delivery_environment_in_use"})
        if hidden_unchanged("environment_sources", key, source):
            continue
        if source.get("target_resource_id") and by_id.get(source["target_resource_id"], {}).get("kind") not in (
            "environment",
            "deployment_application",
        ):
            raise HTTPException(422, detail={"code": "delivery_source_unavailable"})
        if not repository_visible(source["repository_id"], by_id) or source["environment_id"] not in named:
            raise HTTPException(422, detail={"code": "delivery_source_unavailable"})
    identities = [(row["repository_id"], row["native_id"]) for row in result["environment_sources"].values()]
    if len(set(identities)) != len(identities):
        raise HTTPException(422, detail={"code": "delivery_environment_source_duplicate"})
    for key, pipeline in result["pipelines"].items():
        if pipeline.get("environment_id") in current_named and pipeline["environment_id"] not in named:
            raise HTTPException(422, detail={"code": "delivery_environment_in_use"})
        if hidden_unchanged("pipelines", key, pipeline):
            continue
        if not visible_pipeline(pipeline, by_id, named):
            raise HTTPException(422, detail={"code": "delivery_source_unavailable"})
        if pipeline.get("component_id"):
            component = result["components"].get(pipeline["component_id"])
            if not component or pipeline["repository_id"] not in component["repository_ids"]:
                raise HTTPException(422, detail={"code": "delivery_component_in_use"})
        if pipeline.get("environment_source_id"):
            source = result["environment_sources"].get(pipeline["environment_source_id"])
            if not source or (source["repository_id"], source["environment_id"]) != (pipeline["repository_id"], pipeline.get("environment_id")):
                raise HTTPException(422, detail={"code": "delivery_environment_source_in_use"})
    for stage in result.get("promotion", []):
        if stage["environment_id"] not in named and (stage not in original.get("promotion", []) or stage["environment_id"] in current_named):
            raise HTTPException(422, detail={"code": "delivery_environment_in_use"})
    identities = [
        (
            p["repository_id"],
            p["workflow_id"],
            p.get("environment_id"),
            p.get("component_id"),
            p.get("environment_source_id"),
            "" if p.get("environment_source_id") else p.get("deployment_environment", ""),
        )
        for p in result["pipelines"].values()
    ]
    if len(set(identities)) != len(identities):
        raise HTTPException(422, detail={"code": "delivery_pipeline_duplicate"})
    if original or patch:
        settings["delivery"] = result
