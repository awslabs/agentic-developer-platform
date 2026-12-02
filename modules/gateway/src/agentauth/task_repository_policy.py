"""Task repository selection from administrator-owned standing service policy.

Task inputs select an alias, never supply a provider URL or credentials. Provider
adapters must still verify connection ownership and immutable repository identity
before fetching or publishing. This module grants neither a token nor merge.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TaskRepositoryPolicyError(ValueError):
    pass


class TaskValidationCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    image: str = Field(
        max_length=512,
        pattern=(
            r"^(?:[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[1-9][0-9]{0,4})?/"
            r"(?:[a-z0-9]+(?:[._-][a-z0-9]+)*/)*[a-z0-9]+(?:[._-][a-z0-9]+)*@)?sha256:[a-f0-9]{64}$"
        ),
    )
    argv: list[str] = Field(min_length=1, max_length=64)
    timeout_seconds: int = Field(default=120, ge=1, le=3600)
    memory_mb: int = Field(default=512, ge=64, le=8192)
    cpus: int = Field(default=1, ge=1, le=8)
    max_output_bytes: int = Field(default=16384, ge=1, le=16384)

    @field_validator("timeout_seconds", "memory_mb", "cpus", "max_output_bytes", mode="before")
    @classmethod
    def stored_integer(cls, value):
        # DynamoDB deserializes integer limits as Decimal; JSON stays strict.
        if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
            return int(value)
        return value

    @field_validator("argv")
    @classmethod
    def arguments(cls, value):
        if any(not arg or "\x00" in arg or len(arg) > 4096 for arg in value):
            raise ValueError("invalid validation arguments")
        return value


class TaskRemediationDefaults(BaseModel):
    """Owner-enrolled text for the existing detached acceptance mapping."""

    model_config = ConfigDict(extra="forbid", strict=True)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=10)
    review_constraints: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("acceptance_criteria", "review_constraints")
    @classmethod
    def bounded_text(cls, value, info):
        limit = 1000 if info.field_name == "acceptance_criteria" else 2000
        if any(not item.strip() or len(item) > limit for item in value):
            raise ValueError("invalid remediation defaults")
        return value


class TaskRepositoryBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["github", "gitlab"]
    provider_instance: str | None = None
    connection_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.:-]+$")
    repository_id: str = Field(min_length=1, max_length=32, pattern=r"^[1-9][0-9]*$")
    repository: str = Field(min_length=3, max_length=512)
    base_branch: str = Field(min_length=1, max_length=255)
    source_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")
    path_prefixes: list[str] = Field(default_factory=list, max_length=32)
    validation_checks: list[TaskValidationCheck] = Field(default_factory=list, max_length=32)

    acceptance_checks: dict[str, str] = Field(default_factory=dict, max_length=100)
    remediation_defaults: TaskRemediationDefaults | None = None
    remediation_auto_merge: bool = False
    continuum_branch_source: bool = False

    @model_validator(mode="after")
    def scoped_source(self):
        if self.continuum_branch_source and (self.provider != "github" or self.remediation_defaults is None):
            raise ValueError("Continuum branch source requires GitHub repair enrollment")
        if self.provider == "github" and self.provider_instance is not None:
            raise ValueError("GitHub Task bindings use the canonical provider instance")
        if self.provider == "gitlab":
            from src.orchestration.repository_connection import RepositoryConnection

            RepositoryConnection(provider="gitlab", instance=self.provider_instance, project_id=int(self.repository_id))
            if re.fullmatch(r"gitlab:[a-f0-9]{64}:[1-9][0-9]*", self.connection_id) is None:
                raise ValueError("GitLab Task bindings require a registered Product connection")
        if self.provider == "github" and not self.continuum_branch_source and bool(self.path_prefixes) != bool(self.source_revision):
            raise ValueError("scoped source requires both paths and an immutable revision")
        if self.path_prefixes and self.provider != "github":
            raise ValueError("scoped source provider is unavailable")
        paths = self.path_prefixes
        if any(
            len(path) > 512
            or len(path.split("/")) > 32
            or re.fullmatch(r"[A-Za-z0-9_.\-/]+", path) is None
            or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in path.split("/"))
            for path in paths
        ) or any(a == b or a.startswith(b + "/") or b.startswith(a + "/") for index, a in enumerate(paths) for b in paths[index + 1 :]):
            raise ValueError("invalid or overlapping source paths")
        self.path_prefixes = sorted(paths)
        if self.remediation_defaults is not None:
            checks = {check.name: check for check in self.validation_checks}
            for index, criterion in enumerate(self.remediation_defaults.acceptance_criteria):
                key = hashlib.sha256(f"{index}\0{criterion}".encode()).hexdigest()
                check = checks.get(self.acceptance_checks.get(key))
                if not check or not re.fullmatch(r"/opt/adp-checks/[a-zA-Z0-9_-]+", check.argv[0]):
                    raise ValueError("remediation default lacks an approved detached check")
        return self

    @field_validator("acceptance_checks")
    @classmethod
    def acceptance(cls, value):
        if any(not re.fullmatch(r"[a-f0-9]{64}", key) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) for key, name in value.items()):
            raise ValueError("invalid acceptance check mapping")
        return value

    @field_validator("validation_checks")
    @classmethod
    def checks(cls, value):
        if len({check.name for check in value}) != len(value):
            raise ValueError("duplicate validation check name")
        if len(json.dumps([check.model_dump() for check in value]).encode()) > 16384:
            raise ValueError("validation configuration exceeds bound")
        return value

    @field_validator("repository")
    @classmethod
    def repository_path(cls, value):
        parts = value.split("/")
        if len(parts) < 2 or any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) or part in {".", ".."} for part in parts):
            raise ValueError("invalid provider repository path")
        return value

    @field_validator("base_branch")
    @classmethod
    def branch(cls, value):
        if (
            value.startswith(("-", "/"))
            or value.endswith(("/", "."))
            or ".." in value
            or "@{" in value
            or value == "@"
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", value)
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
        ):
            raise ValueError("invalid base branch")
        return value


def repositories(policy, *, derived=False):
    raw = policy.get("repositories", {})
    if not isinstance(raw, dict) or len(raw) > 32:
        raise TaskRepositoryPolicyError("invalid repository policy")
    result = {}
    for alias, value in raw.items():
        if not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", alias):
            raise TaskRepositoryPolicyError("invalid repository alias")
        # Preserve existing bindings without checks, including their grant digest.
        binding = TaskRepositoryBinding.model_validate(value)
        if binding.continuum_branch_source and bool(binding.source_revision) != derived:
            raise TaskRepositoryPolicyError("branch source revision must come from a verified repair target")
        excluded = {
            name
            for name in (
                "validation_checks",
                "provider_instance",
                "acceptance_checks",
                "source_revision",
                "path_prefixes",
                "remediation_defaults",
                "remediation_auto_merge",
                "continuum_branch_source",
            )
            if not getattr(binding, name)
        }
        result[alias] = binding.model_dump(exclude=excluded)
    return result


def freeze_repository(inputs, policy, *, continuum_source=None):
    selector = inputs.get("repository_binding")
    if selector is None:
        if "expected_repository_binding_sha256" in inputs:
            raise TaskRepositoryPolicyError("repository precondition requires a selection")
        return None
    if not isinstance(selector, str):
        raise TaskRepositoryPolicyError("repository selection must name a policy alias")
    allowed = repositories(policy)
    if selector not in allowed:
        raise TaskRepositoryPolicyError("repository is not authorized")
    frozen = {"alias": selector, "binding": allowed[selector]}
    if frozen["binding"].get("continuum_branch_source"):
        frozen = freeze_continuum_source(frozen, continuum_source)
    if "expected_repository_binding_sha256" in inputs and inputs["expected_repository_binding_sha256"] != repository_digest(frozen):
        raise TaskRepositoryPolicyError("repository policy changed since preparation")
    return frozen


def freeze_continuum_source(frozen, source):
    """Derive a run pin only from the host's verified original Security target."""
    binding = frozen["binding"]
    if not isinstance(source, dict) or set(source) != {"target", "repository"}:
        raise TaskRepositoryPolicyError("verified Continuum source required")
    target = source["target"]
    if (
        not isinstance(target, dict)
        or not isinstance(source["repository"], dict)
        or not {"provider", "repository_id", "repository", "connection_id"}.issubset(source["repository"])
        or not isinstance(target.get("source_ref"), dict)
        or not isinstance(target.get("selector"), dict)
    ):
        raise TaskRepositoryPolicyError("verified Continuum source required")
    ref, branch = target.get("source_ref", {}), target.get("selector", {})
    if (
        not binding.get("continuum_branch_source")
        or binding.get("source_revision") is not None
        or any(binding.get(key) != value for key, value in source["repository"].items())
        or ref.get("record_type") != "repository_commit"
        or branch.get("record_type") != "repository_branch"
        or ref.get("record_id") != binding["repository_id"]
        or branch.get("record_revision") != binding["base_branch"]
        or any(not ref.get(key) or ref.get(key) != branch.get(key) for key in ("tenant_id", "project_id", "source_connection_id", "record_id"))
        or not isinstance(ref.get("record_revision"), str)
        or re.fullmatch(r"[a-f0-9]{40}", ref["record_revision"]) is None
    ):
        raise TaskRepositoryPolicyError("Continuum source differs from enrolled repository branch")
    return {"alias": frozen["alias"], "binding": {**binding, "source_revision": ref["record_revision"]}}


def repository_digest(frozen):
    return hashlib.sha256(json.dumps(frozen, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def validate_frozen_repository(value):
    if not isinstance(value, dict) or set(value) != {"alias", "binding"}:
        raise TaskRepositoryPolicyError("invalid frozen repository")
    repositories({"repositories": {value["alias"]: value["binding"]}}, derived=True)
    return value


def require_current_repository(frozen, policy):
    validate_frozen_repository(frozen)
    binding = frozen["binding"]
    if binding.get("continuum_branch_source"):
        binding = {key: value for key, value in binding.items() if key != "source_revision"}
    if repositories(policy).get(frozen["alias"]) != binding:
        raise TaskRepositoryPolicyError("repository policy was revoked or changed")
