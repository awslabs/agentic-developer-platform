"""Bounded, attempt-scoped publication pages; visibility changes only at commit."""

import hashlib
import json
from typing import Literal

from pydantic import Field, model_validator
from .understanding import ArtifactReference, UnderstandingRecord, WireModel

MAX_PAGES = 512
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_PUBLICATION_BYTES = 2 * 1024 * 1024 * 1024
MAX_PUBLICATION_RECORDS = 1_000_000
MAX_EVIDENCE_ARTIFACTS = 128


def content_digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    ).hexdigest()


class PublicationIdentity(WireModel):
    schema_version: Literal[1] = 1
    source_revision: str = Field(min_length=1)
    source_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    binding_generation: int = Field(ge=1)
    producer: Literal["structure"] = "structure"
    producer_version: str = Field(min_length=1, max_length=128)
    configuration_revision: int = Field(ge=1)


class PageDescriptor(WireModel):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    record_count: int = Field(ge=1, le=2048)
    byte_count: int = Field(ge=1, le=MAX_PAGE_BYTES)


class PublicationBegin(PublicationIdentity):
    artifacts: list[ArtifactReference] = Field(
        min_length=1, max_length=MAX_EVIDENCE_ARTIFACTS
    )
    pages: list[PageDescriptor] = Field(min_length=1, max_length=MAX_PAGES)

    @model_validator(mode="after")
    def bounded(self):
        if sum(page.byte_count for page in self.pages) > MAX_PUBLICATION_BYTES:
            raise ValueError("publication exceeds byte limit")
        if sum(page.record_count for page in self.pages) > MAX_PUBLICATION_RECORDS:
            raise ValueError("publication exceeds record limit")
        keys = [(ref.bucket, ref.object_key, ref.version_id) for ref in self.artifacts]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate artifacts")
        return self


class PublicationCommit(PublicationIdentity):
    publication_id: str = Field(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")


class PublicationPage(PublicationCommit):
    page_index: int = Field(ge=0, lt=MAX_PAGES)
    records: list[UnderstandingRecord] = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def unique_records(self):
        if len({row.record_id for row in self.records}) != len(self.records):
            raise ValueError("duplicate records")
        return self
