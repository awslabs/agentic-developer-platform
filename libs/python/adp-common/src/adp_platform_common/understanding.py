"""Version-one qualified Product understanding and index-request wire shapes."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Bounded inline publication. Source artifacts remain capped at 4 MiB and the
# ingestion callback at 8 MiB; larger repositories need paged publication.
MAX_UNDERSTANDING_RECORDS = 2048


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NativeReference(WireModel):
    tenant_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    native_id: str = Field(min_length=1)
    native_revision: str = Field(min_length=1)


class EvidenceReference(WireModel):
    bucket: str = Field(min_length=1)
    object_key: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def ordered_span(self):
        if self.end <= self.start:
            raise ValueError("evidence span must be nonempty")
        return self


class L5EvidenceReference(WireModel):
    record_key: str = Field(min_length=1, max_length=256)
    record_revision: str = Field(min_length=1)
    receipt_id: str = Field(min_length=1)
    contribution_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def ordered_span(self):
        if self.end <= self.start:
            raise ValueError("evidence span must be nonempty")
        return self


class UnderstandingRecord(WireModel):
    schema_version: Literal[1] = 1
    record_id: str = Field(min_length=1)
    kind: Literal["snapshot", "entity", "edge", "item", "annotation"]
    record_revision: int = Field(ge=1)
    native_ref: NativeReference
    payload: dict
    evidence_refs: list[EvidenceReference] = Field(min_length=1)
    origin: Literal["extracted", "documented", "inferred", "observed"]
    coverage: dict
    from_id: str | None = None
    to_id: str | None = None
    relation_type: str | None = None

    @model_validator(mode="after")
    def directed_edge(self):
        if (self.kind == "edge") != all((self.from_id, self.to_id, self.relation_type)):
            raise ValueError("only directed edges carry from/to/type")
        return self


class L5UnderstandingRecord(UnderstandingRecord):
    evidence_refs: list[L5EvidenceReference] = Field(min_length=1)


class L5UnderstandingAdmission(WireModel):
    schema_version: Literal[1] = 1
    contribution_id: str = Field(min_length=1)
    delegation_id: str | None = None
    records: list[L5UnderstandingRecord] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique_records(self):
        if len({record.record_id for record in self.records}) != len(self.records):
            raise ValueError("duplicate records")
        return self


class ArtifactReference(WireModel):
    bucket: str = Field(min_length=1)
    object_key: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class UnderstandingAdmission(WireModel):
    schema_version: Literal[1] = 1
    source_revision: str = Field(min_length=1)
    source_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    binding_generation: int = Field(ge=1)
    producer: str = Field(min_length=1, max_length=128)
    producer_version: str = Field(min_length=1, max_length=128)
    configuration_revision: int = Field(ge=1)
    artifacts: list[ArtifactReference] = Field(min_length=1, max_length=32)
    records: list[UnderstandingRecord] = Field(min_length=1, max_length=MAX_UNDERSTANDING_RECORDS)

    @model_validator(mode="after")
    def unique_records_and_artifacts(self):
        records = [record.record_id for record in self.records]
        artifacts = [(ref.bucket, ref.object_key, ref.version_id) for ref in self.artifacts]
        if len(records) != len(set(records)) or len(artifacts) != len(set(artifacts)):
            raise ValueError("duplicate records or artifact references")
        allowed = {(artifact.bucket, artifact.object_key, artifact.version_id): artifact.sha256
                   for artifact in self.artifacts}
        if any(allowed.get((ref.bucket, ref.object_key, ref.version_id)) != ref.sha256
               for record in self.records for ref in record.evidence_refs):
            raise ValueError("record cites an unadmitted object version or digest")
        return self


class SourceSelector(WireModel):
    source_id: str = Field(min_length=1)
    binding_generation: int = Field(ge=1)
    native_revision: str = Field(min_length=1)


class IndexRequest(WireModel):
    schema_version: Literal[1] = 1
    project_id: str = Field(min_length=1)
    profile_revision: str = Field(min_length=1)
    sources: list[SourceSelector] = Field(min_length=1)
    configuration_revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=256)


class IndexReceipt(WireModel):
    schema_version: Literal[1] = 1
    operation_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    profile_revision: str = Field(min_length=1)
    sources: list[SourceSelector] = Field(min_length=1)
    configuration_revision: int = Field(ge=1)
    run_ids: dict[str, str]
    state: str = Field(min_length=1)
    status_url: str = Field(min_length=1)
