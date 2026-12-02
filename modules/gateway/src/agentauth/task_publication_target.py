"""Protected destination for one linked repair of an existing Task publication.

The admission host derives this from the original Task's native proof. It is
stored in the run grant, never taken from model tool arguments or repository text.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PublicationRepairTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_schema: Literal["task-ci-repair-target/v1"] = Field(alias="schema")
    source_task_id: str = Field(pattern=r"^tsk_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    attempt_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    result_id: str = Field(min_length=1, max_length=255)
    artifact_id: str = Field(min_length=1, max_length=255)
    publication: dict
    source_completion_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    repository_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def original_publication(self):
        import re

        from src.agentauth.task_repository_publication import task_publication_branch

        value = self.publication
        if (
            value.get("task_id") != self.source_task_id
            or value.get("branch") != task_publication_branch(self.source_task_id)
            or value.get("state") != "open"
            or value.get("draft") is not False
            or value.get("repair_target") is not None
            or value.get("publication_operation_id") is not None
            or value.get("provider") not in {"github", "gitlab"}
            or type(value.get("number")) is not int
            or value["number"] < 1
            or any(not re.fullmatch(r"[a-f0-9]{40}", str(value.get(key, ""))) for key in ("provider_head", "source_revision", "local_head", "tree"))
        ):
            raise ValueError("CI repair requires a confirmed original Task publication")
        return self


def validate_target(value):
    return PublicationRepairTarget.model_validate(value).model_dump(by_alias=True)


def observed_branch(task_id, publication, frozen, phase=None):
    from src.agentauth.task_repository_policy import repository_digest
    from src.agentauth.task_repository_publication import task_publication_branch
    from src.agentauth.task_repository_scope import require

    target = publication.get("repair_target")
    if target is None:
        return task_publication_branch(task_id, phase)
    target = validate_target(target)
    require(phase is None and target["repository_sha256"] == repository_digest(frozen))
    branch = publication_branch(task_id, target)
    require(
        publication.get("branch") == branch
        and publication.get("number") == target["publication"]["number"]
        and publication.get("url") == target["publication"]["url"]
    )
    return branch


def publication_branch(task_id, target=None):
    from src.agentauth.task_repository_publication import task_publication_branch

    if target is None:
        return task_publication_branch(task_id)
    selected = validate_target(target)
    if selected["source_task_id"] == task_id:
        raise ValueError("CI repair cannot reopen the original Task")
    return selected["publication"]["branch"]
