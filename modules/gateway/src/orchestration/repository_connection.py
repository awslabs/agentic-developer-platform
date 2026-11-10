"""Provider-qualified repository references with stable legacy serialization.

The connection selects authority; the instance and immutable repository ID name
the resource. Credential changes must never create a second owner for an issue.
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

GITHUB_INSTANCE = "https://github.com"
_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\Z")


def canonical_instance(value: str) -> str:
    """Require one unambiguous registered HTTPS origin, including its base path."""
    if not isinstance(value, str) or len(value) > 512 or not value.isascii():
        raise ValueError("repository instance is invalid")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or re.search(r"[\s\\%]", value)
        or any(part in {".", ".."} for part in parsed.path.split("/"))
        or "//" in parsed.path
    ):
        raise ValueError("repository instance is invalid")
    # Accessing port validates malformed and out-of-range ports too.
    port = parsed.port
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    authority = host + (f":{port}" if port not in (None, 443) else "")
    canonical = f"https://{authority}{parsed.path.rstrip('/')}"
    if value != canonical:
        raise ValueError("repository instance must use its canonical registered URL")
    return canonical


def validate_provider_scope(provider: str, instance: str) -> tuple[str, str]:
    if provider not in {"github", "gitlab"}:
        raise ValueError("repository provider is invalid")
    canonical_instance(instance)
    if (provider == "github") != (instance == GITHUB_INSTANCE):
        raise ValueError("repository provider and instance disagree")
    return provider, instance


class RepositoryConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["github", "gitlab"]
    installation_id: int | None = Field(default=None, gt=0, strict=True)
    instance: str | None = None
    project_id: int | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def provider_fields(self):
        if self.provider == "github":
            if self.installation_id is None or self.instance is not None or self.project_id is not None:
                raise ValueError("GitHub requires only an installation connection")
        elif self.installation_id is not None or self.instance is None or self.project_id is None:
            raise ValueError("GitLab requires an instance and immutable project ID")
        else:
            validate_provider_scope(self.provider, self.instance)
        return self

    @property
    def provider_instance(self) -> str:
        return GITHUB_INSTANCE if self.provider == "github" else self.instance

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        # Accepted GitHub documents retain their original bytes and plan hashes.
        for key in ("instance", "project_id") if self.provider == "github" else ("installation_id",):
            value.pop(key, None)
        return value


class PlanningIssueReference(RepositoryConnection):
    repository_id: int = Field(gt=0, strict=True)
    repository: str = Field(min_length=3, max_length=255)
    issue_number: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def issue_identity(self):
        if self.provider == "gitlab":
            if self.repository_id != self.project_id:
                raise ValueError("GitLab planning issue project identity disagrees")
            if not _PATH.fullmatch(self.repository) or any(part in {".", ".."} for part in self.repository.split("/")):
                raise ValueError("GitLab planning issue repository is invalid")
        return self


def connection_for(value) -> RepositoryConnection:
    """Read a persisted connection without copying issue/reference-only fields."""
    raw = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    if not isinstance(raw, dict):
        raise ValueError("repository connection is missing")
    return RepositoryConnection.model_validate({key: raw[key] for key in RepositoryConnection.model_fields if key in raw})


def resolution_options(connection, *, product_id=None, project_id=None) -> dict:
    """Keep the existing GitHub resolver contract while carrying GitLab scope."""
    if connection is None:
        return {}
    selected = connection_for(connection)
    if selected.provider == "github":
        return {}
    return {"connection": selected, "product_id": product_id, "project_id": project_id}
