"""Explicit, bounded repository evidence; no deployment or live verdict is implied."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, model_serializer, model_validator

from .repository_connection import RepositoryConnection
from .repository_producer_contract import RepositoryProducer

Name = Annotated[str, Field(min_length=1, max_length=256)]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Count = Annotated[StrictInt, Field(gt=0)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Runner(Contract):
    adapter: Literal["engine-repository-evidence-v1"]
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
    repository_id: Count
    harness_sha256: Digest
    harness_policy: Literal["contract", "exact"] = "contract"
    repository_connection: RepositoryConnection | None = None

    @model_validator(mode="after")
    def repository_scope(self):
        connection = self.repository_connection
        if any(part in {".", ".."} for part in self.repository.split("/")):
            raise ValueError("repository path is invalid")
        if connection is not None and connection.provider == "gitlab":
            if connection.project_id != self.repository_id:
                raise ValueError("GitLab repository identity disagrees")
        elif self.repository.count("/") != 1:
            raise ValueError("GitHub repository must use owner/name")
        return self

    @model_serializer(mode="wrap")
    def preserve_existing_contract(self, handler):
        document = handler(self)
        if self.harness_policy == "contract":
            document.pop("harness_policy", None)
        if self.repository_connection is None:
            document.pop("repository_connection", None)
        return document


class CheckWorkflow(Contract):
    workflow_id: Count
    workflow_path: str = Field(pattern=r"^\.github/workflows/[A-Za-z0-9._-]+\.ya?ml$")


class Check(Contract):
    name: Name
    app_id: Count
    workflow: CheckWorkflow | None = None

    @model_serializer(mode="wrap")
    def preserve_existing_contract(self, handler):
        document = handler(self)
        if self.workflow is None:
            document.pop("workflow", None)
        return document


class GitlabCheck(Contract):
    provider: Literal["gitlab"]
    name: Name


class Predecessor(Contract):
    address: Name
    # A pull-request predecessor must name at least one check (sources_for refuses
    # otherwise); an operations predecessor is proven by its deployment receipt and
    # may name none, or checks to verify on the deployed revision (#7880).
    required_checks: list[Check | GitlabCheck] = Field(default_factory=list, max_length=64)
    # Bind historical owner acceptance explicitly; GitHub still verifies evidence.
    accepted_merge_decision_id: str | None = Field(default=None, min_length=1, max_length=36)

    @model_serializer(mode="wrap")
    def preserve_existing_contract(self, handler):
        document = handler(self)
        if self.accepted_merge_decision_id is None:
            document.pop("accepted_merge_decision_id", None)
        return document


class ExternalPullRequest(Contract):
    criterion_id: Name
    issue_number: Count
    pr_number: Count
    head_sha: Sha
    merge_sha: Sha
    required_checks: list[Check] = Field(min_length=1, max_length=64)


class Revision(Contract):
    revision: Sha | None = None
    predecessor: Name | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.revision is None) == (self.predecessor is None):
            raise ValueError("revision must name an immutable commit or one accepted predecessor")
        return self


class Predicate(Contract):
    criterion_id: Name
    pointer: str = Field(max_length=1024)
    operation: Literal["equals", "set_equals", "records"]
    expected: JsonValue
    id_field: Name | None = None
    required_fields: dict[Name, list[JsonValue]] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def shape(self):
        if self.pointer and not self.pointer.startswith("/"):
            raise ValueError("JSON pointer must be absolute")
        if len(json.dumps(self.expected)) > 128 * 1024:
            raise ValueError("predicate exceeds evidence bound")
        if self.operation in {"set_equals", "records"}:
            if not isinstance(self.expected, list) or not self.expected or len(self.expected) > 2048:
                raise ValueError("set/records predicates require bounded expected identifiers")
            if len({canonical(value) for value in self.expected}) != len(self.expected):
                raise ValueError("expected identifiers must be unique")
        if (self.operation == "records") != (self.id_field is not None):
            raise ValueError("records predicate requires an identifier field")
        if self.operation != "records" and self.required_fields:
            raise ValueError("record field predicates require records mode")
        if any(not values for values in self.required_fields.values()):
            raise ValueError("record field allowlists cannot be empty")
        return self


class Artifact(Contract):
    name: Name
    path: Name
    predicates: list[Predicate] = Field(min_length=1, max_length=128)
    bind_workflow_provenance: StrictBool = False

    @model_validator(mode="after")
    def safe_path(self):
        if self.path.startswith("/") or "\\" in self.path or any(part in {"", ".", ".."} for part in self.path.split("/")):
            raise ValueError("artifact path must be relative")
        return self

    @model_serializer(mode="wrap")
    def preserve_existing_contract(self, handler):
        document = handler(self)
        if not self.bind_workflow_provenance:
            document.pop("bind_workflow_provenance", None)
        return document


class Workflow(Contract):
    criterion_id: Name
    path: str = Field(pattern=r"^\.github/workflows/[A-Za-z0-9._-]+\.ya?ml$")
    source: Revision
    definition: Revision
    dispatch_only: bool = True
    run_events: list[Literal["workflow_dispatch", "push"]] = Field(default_factory=lambda: ["workflow_dispatch"], min_length=1, max_length=2)
    required_jobs: list[Name] = Field(min_length=1, max_length=64)
    artifacts: list[Artifact] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def explicit_events(self):
        if len(set(self.run_events)) != len(self.run_events) or (self.dispatch_only and self.run_events != ["workflow_dispatch"]):
            raise ValueError("push evidence requires an explicit non-dispatch-only contract")
        return self

    @model_serializer(mode="wrap")
    def preserve_existing_contract(self, handler):
        document = handler(self)
        if self.run_events == ["workflow_dispatch"]:
            document.pop("run_events", None)
        return document


class RepositoryEvaluationSpecification(Contract):
    schema_version: Literal[1] = 1
    acceptance_mode: Literal["machine"] = "machine"
    evidence_schema: Literal["repository-evaluation/v1"]
    runner: Runner
    predecessors: list[Predecessor] = Field(default_factory=list, max_length=128)
    external_pull_requests: list[ExternalPullRequest] = Field(default_factory=list, max_length=32)
    workflows: list[Workflow] = Field(default_factory=list, max_length=16)
    max_age_seconds: StrictInt = Field(default=86400, ge=60, le=604800)
    producer: RepositoryProducer | None = None

    @model_validator(mode="after")
    def complete(self):
        gitlab = self.runner.repository_connection is not None and self.runner.repository_connection.provider == "gitlab"
        if gitlab and (self.workflows or self.external_pull_requests or self.producer or self.evidence_schema != "repository-evaluation/v1"):
            raise ValueError("GitLab repository evaluation requires flow-owned merged predecessors")
        for predecessor in self.predecessors:
            if any(isinstance(check, GitlabCheck) != gitlab for check in predecessor.required_checks):
                raise ValueError("required checks must belong to the selected repository provider")
            if gitlab and predecessor.accepted_merge_decision_id:
                raise ValueError("GitLab evaluation requires the authenticated engine merge receipt")
        if not self.predecessors and not self.external_pull_requests and not self.workflows:
            raise ValueError("evaluation must declare real evidence")
        addresses = [item.address for item in self.predecessors]
        ids = addresses + [item.criterion_id for item in self.external_pull_requests]
        for workflow in self.workflows:
            ids.append(workflow.criterion_id)
            ids.extend(predicate.criterion_id for artifact in workflow.artifacts for predicate in artifact.predicates)
            for source in (workflow.source, workflow.definition):
                if source.predecessor and source.predecessor not in addresses:
                    raise ValueError("workflow revision requires a declared direct predecessor")
        if len(set(ids)) != len(ids):
            raise ValueError("criterion identities must be unique")
        if self.producer is not None and self.evidence_schema == "repository-evaluation/v1":
            selected = [item for item in self.workflows if item.criterion_id == self.producer.workflow_criterion_id]
            if len(self.workflows) != 1 or len(selected) != 1 or not selected[0].dispatch_only:
                raise ValueError("one-off producer requires exactly one dispatch-only workflow")
            if not any(item.name == self.producer.receipt_artifact and item.path == self.producer.receipt_path for item in selected[0].artifacts):
                raise ValueError("producer receipt must be an accepted artifact")
        return self


class CheckWorkflowReceipt(CheckWorkflow):
    check_suite_id: Count
    run_id: Count
    run_attempt: Count
    job_id: Count


class CheckReceipt(Contract):
    name: Name
    app_id: Count
    check_run_id: Count
    head_sha: Sha
    workflow: CheckWorkflowReceipt | None = None

    @model_serializer(mode="wrap")
    def preserve_existing_receipt(self, handler):
        document = handler(self)
        if self.workflow is None:
            document.pop("workflow", None)
        return document


class GitlabCheckReceipt(Contract):
    provider: Literal["gitlab"]
    name: Name
    pipeline_id: Count
    job_id: Count
    head_sha: Sha


class PullReceipt(Contract):
    pr_number: Count
    head_sha: Sha
    merge_sha: Sha
    provider_pr_node_id: Name
    merged_at: datetime
    checks: list[CheckReceipt | GitlabCheckReceipt] = Field(min_length=1, max_length=64)
    provider: Literal["github", "gitlab"] = "github"
    provider_instance: str = "https://github.com"
    criterion_id: Name | None = None
    issue_number: Count | None = None
    address: Name | None = None
    node_id: Name | None = None
    attempt: Count | None = None
    accepted_plan_version: Count | None = None
    execution_id: Name | None = None
    binding_id: Name | None = None
    binding_revision: Count | None = None
    review_ref: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    merge_operation_key: Name | None = None
    accepted_merge_decision_id: str | None = Field(default=None, min_length=1, max_length=36)
    accepted_merge_at: datetime | None = None
    provider_review_state: Name | None = None
    review_acceptance: Literal["provider", "owner_acceptance", "own_snapshot_withdrawn", "engine"] | None = None

    @model_serializer(mode="wrap")
    def preserve_provider_identity(self, handler):
        document = handler(self)
        if self.provider == "github":
            document.pop("provider", None)
            document.pop("provider_instance", None)
        return document


class IdentityProofArtifactTarget(Contract):
    account_id: str = Field(pattern=r"^[0-9]{12}$")
    region: str = Field(pattern=r"^[a-z]{2}(?:-[a-z]+)+-[0-9]+$")
    environment: Literal["dev"]


class DeploymentSourceReceipt(Contract):
    """An operations predecessor's evidence: the engine's own accepted deployment receipt.

    An operate-role story delivers a deployment, not a pull request; its proof is the
    runtime-verified deployment receipt (``operations-runtime:<run>:<attempt>``), whose
    deployed revision stands where a merge commit stands for a pull-request predecessor.
    Required checks, when declared, are verified on that revision (#7880).
    """

    address: Name
    node_id: Name
    attempt: Count
    accepted_plan_version: Count
    execution_id: Name
    deployment_receipt_key: Name
    workflow_operation_keys: list[Name] = Field(min_length=1, max_length=32)
    components: list[Name] = Field(min_length=1, max_length=32)
    head_sha: Sha
    merge_sha: Sha
    checks: list[CheckReceipt] = Field(default_factory=list, max_length=64)
    issue_number: Count | None = None
    identity_proof_artifact_target: IdentityProofArtifactTarget | None = None
    foundation_artifact_target: IdentityProofArtifactTarget | None = None

    @model_serializer(mode="wrap")
    def preserve_existing_deployments(self, handler):
        document = handler(self)
        if self.identity_proof_artifact_target is None:
            document.pop("identity_proof_artifact_target", None)
        if self.foundation_artifact_target is None:
            document.pop("foundation_artifact_target", None)
        return document


class JobReceipt(Contract):
    name: Name
    job_id: Count


class ArtifactReceipt(Contract):
    artifact_id: Count | None
    artifact_ref: str | None = Field(default=None, max_length=2048)
    name: Name
    digest: Digest
    path: Name
    sha256: Digest

    @model_validator(mode="after")
    def artifact_identity(self):
        if self.artifact_id is None:
            if not self.artifact_ref or not self.artifact_ref.startswith("s3://") or "?versionId=" not in self.artifact_ref:
                raise ValueError("S3 artifact requires a versioned evidence reference")
        elif self.artifact_ref is not None:
            raise ValueError("artifact must have exactly one storage identity")
        return self


class CriterionReceipt(Contract):
    criterion_id: Name
    passed: StrictBool


class WorkflowReceipt(Contract):
    criterion_id: Name
    workflow_path: Name
    source_revision: Sha
    definition_revision: Sha
    workflow_blob_sha: Sha
    run_id: Count
    run_attempt: Count
    event: Literal["workflow_dispatch", "push"]
    jobs: list[JobReceipt] = Field(min_length=1, max_length=64)
    artifacts: list[ArtifactReceipt] = Field(min_length=1, max_length=16)
    criteria: list[CriterionReceipt] = Field(min_length=1, max_length=2048)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def harness_digest():
    """Fingerprint the verifier shipped in the gateway artifact for provenance."""
    digest = hashlib.sha256()
    for name in (
        "repository_evaluation_contract.py",
        "repository_evaluation_provider.py",
        "gitlab_repository_evidence.py",
        "deployment_workflow_provider.py",
        "repository_evaluation.py",
        "delivery_recovery.py",
        "accepted_merge_evidence.py",
        "evaluation_acceptance.py",
        "evaluation_authority.py",
        "merge_evidence.py",
        "repository_producer_contract.py",
        "repository_producer.py",
        "repository_producer_controller.py",
        "cli_live_contract.py",
        "workflow_evaluation_contract.py",
        "cli_live_evidence.py",
    ):
        data = Path(__file__).with_name(name).read_bytes()
        digest.update(name.encode() + b"\0" + data + b"\0")
    from deployment_evidence import store

    digest.update(b"deployment_evidence/store.py\0" + Path(store.__file__).read_bytes() + b"\0")
    return digest.hexdigest()


def native_harness_compatible(spec, installed_digest):
    """Read-only v1 evidence uses contract compatibility unless explicitly pinned.

    Call only after specification validation: the schema and adapter identify the
    supported semantics. A breaking change must get a new contract version.
    Producer dispatch and live/multi-repository contracts retain their separate
    exact implementation fences; this grants no external effect authority.
    """
    return spec.runner.harness_sha256 == installed_digest or (
        spec.evidence_schema == "repository-evaluation/v1"
        and spec.runner.adapter == "engine-repository-evidence-v1"
        and spec.runner.harness_policy == "contract"
        and spec.producer is None
    )


def native_specification(value):
    if isinstance(value, dict) and value.get("evidence_schema") == "workflow-evaluation/v1":
        from .workflow_evaluation_contract import WorkflowEvaluationSpecification

        return WorkflowEvaluationSpecification.model_validate(value)
    if isinstance(value, dict) and value.get("evidence_schema") == "cli-live-evaluation/v1":
        from .cli_live_contract import CliLiveSpecification

        return CliLiveSpecification.model_validate(value)
    return RepositoryEvaluationSpecification.model_validate(value)


def predicate_passes(predicate, document):
    value = document
    try:
        for part in predicate.pointer.split("/")[1:] if predicate.pointer else []:
            key = part.replace("~1", "/").replace("~0", "~")
            value = value[int(key)] if isinstance(value, list) and key.isdecimal() else value[key]
        if predicate.operation == "equals":
            return canonical(value) == canonical(predicate.expected)
        if not isinstance(value, list):
            return False
        observed = value
        if predicate.operation == "records":
            if any(not isinstance(row, dict) or predicate.id_field not in row for row in value):
                return False
            observed = [row[predicate.id_field] for row in value]
            if any(
                field not in row or canonical(row[field]) not in {canonical(item) for item in allowed}
                for row in value
                for field, allowed in predicate.required_fields.items()
            ):
                return False
        return len(observed) == len(predicate.expected) and {canonical(item) for item in observed} == {canonical(item) for item in predicate.expected}
    except (ValueError, TypeError, KeyError, IndexError):
        return False
