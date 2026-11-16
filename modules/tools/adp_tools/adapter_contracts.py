"""Token-free wire contracts for the separate tool-adapter service.

These shapes carry references and signed invocation proofs, never OAuth access
or refresh tokens. Schema validation is not authorization: core admission and
dispatch must re-resolve the signed owner and consume the durable receipt.
"""

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTRACT_VERSION = "1.0"
MAX_WORK_MILLISECONDS = 20_000
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Reference = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[^\s\x00-\x1f\x7f]+$")]
Generation = Annotated[int, Field(strict=True, ge=1)]
Timestamp = Annotated[int, Field(strict=True, ge=1)]
Connector = Literal["atlassian", "github", "slack", "jira"]
Purpose = Literal["tool_call", "connection_observe", "policy_observe", "reconcile"]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class AdapterRelease(WireModel):
    contract_version: Literal["1.0"]
    source_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    group: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    group_generation: Generation
    backend_generation: Generation


class OperationBinding(WireModel):
    operation_id: Reference
    receipt_id: Reference
    payload_sha256: Digest
    release: AdapterRelease


class AuthorizeRequest(WireModel):
    schema_version: Literal["1.0"]
    binding: OperationBinding
    purpose: Purpose
    connector: Connector
    operation: Reference
    signed_assertion: str = Field(min_length=1, max_length=16_384, repr=False)
    deadline_at_ms: Timestamp


class IdentityReference(WireModel):
    """Only the core's resolved Identity references; no caller-selected token."""

    workload: Reference
    provider: Reference
    canonical_user_id: Reference


class LegacyBinding(WireModel):
    provider_account_id: Reference
    observed_scopes: tuple[Reference, ...] = Field(max_length=256)
    resources_sha256: Digest | None = None
    app_id: Reference | None = None
    site_scopes: tuple[Reference, ...] = Field(default=(), max_length=256)


class AuthorizedContext(WireModel):
    tenant_id: Reference
    canonical_user_id: Reference
    connection_id: Reference | None = None
    binding_revision: Reference | None = None
    site_id: Reference | None = None
    scopes: tuple[Reference, ...] = Field(max_length=256)
    legacy: LegacyBinding | None = None


class Admission(WireModel):
    schema_version: Literal["1.0"]
    admission_id: Reference
    binding: OperationBinding
    purpose: Purpose
    connector: Connector
    operation: Reference
    identity: IdentityReference
    context: AuthorizedContext
    issued_at_ms: Timestamp
    expires_at_ms: Timestamp
    deadline_at_ms: Timestamp

    @model_validator(mode="after")
    def bounded_authority(self):
        if not self.issued_at_ms < self.expires_at_ms <= self.deadline_at_ms:
            raise ValueError("Admission must expire within the signed operation deadline")
        if self.expires_at_ms - self.issued_at_ms > MAX_WORK_MILLISECONDS:
            raise ValueError("Admission exceeds the shared operation budget")
        if self.identity.canonical_user_id != self.context.canonical_user_id:
            raise ValueError("Identity and canonical owner differ")
        if self.purpose != "connection_observe" and (
            self.context.connection_id is None or self.context.binding_revision is None
        ):
            raise ValueError("Tool and reconciliation admission require a current connection")
        if (
            self.purpose == "tool_call"
            and self.connector in {"github", "slack", "jira"}
            and self.context.legacy is None
        ):
            raise ValueError("Legacy tool admission requires current provider binding")
        if self.connector == "atlassian" and self.context.legacy is not None:
            raise ValueError("Atlassian cannot carry legacy provider authority")
        return self


class DispatchRequest(WireModel):
    schema_version: Literal["1.0"]
    admission_id: Reference
    binding: OperationBinding
    binding_revision: Reference


class DispatchReceipt(WireModel):
    """Core receipt consumption, not a claim that the provider effect finished."""

    schema_version: Literal["1.0"]
    admission_id: Reference
    binding: OperationBinding
    binding_revision: Reference
    consumed_at_ms: Timestamp
    deadline_at_ms: Timestamp

    @model_validator(mode="after")
    def live_dispatch(self):
        if not self.consumed_at_ms < self.deadline_at_ms:
            raise ValueError("Dispatch authority has expired")
        return self


class CollectionPageRequest(WireModel):
    schema_version: Literal["1.0"]
    purpose: Literal["collection_read"]
    tenant_id: Reference
    product_id: Reference
    project_id: Reference
    cell_id: Reference
    grant_id: Reference
    operation_id: Reference
    attempt_id: Reference
    source_id: Reference
    binding_id: Reference
    binding_generation: Generation
    connection_id: Reference
    connection_revision: Reference
    connection_kind: Reference
    query_sha256: Digest
    entity_kind: Literal["repository", "pull_request", "board", "issue"]
    cursor: Reference | None = None
    limit: int = Field(strict=True, ge=1, le=100)
    issued_at_ms: Timestamp
    deadline_at_ms: Timestamp

    @model_validator(mode="after")
    def bounded_work(self):
        if not self.issued_at_ms < self.deadline_at_ms <= self.issued_at_ms + MAX_WORK_MILLISECONDS:
            raise ValueError("Collection page exceeds the shared operation budget")
        return self


class CollectionPage(WireModel):
    schema_version: Literal["1.0"]
    request: CollectionPageRequest
    provider_operation: Reference
    observed_at_ms: Timestamp
    source_data_sha256: Digest
    mapped_items_sha256: Digest
    items: tuple[dict, ...] = Field(max_length=100)
    continuation: Reference | None = None
    coverage: Literal["partial", "complete"]

    @model_validator(mode="after")
    def bounded_observation(self):
        if not self.request.issued_at_ms <= self.observed_at_ms < self.request.deadline_at_ms:
            raise ValueError("Collection observation is outside the authorized window")
        if len(self.items) > self.request.limit:
            raise ValueError("Collection page exceeds the requested limit")
        if (self.coverage == "partial") != (self.continuation is not None):
            raise ValueError("Collection continuation and coverage disagree")
        if self.continuation is not None and self.continuation == self.request.cursor:
            raise ValueError("Collection cursor has not advanced")
        try:
            encoded = json.dumps(self.items, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        except (TypeError, ValueError):
            raise ValueError("Collection items are not canonical JSON") from None
        if len(encoded) > 8 * 1024 * 1024 or hashlib.sha256(encoded).hexdigest() != self.mapped_items_sha256:
            raise ValueError("Collection mapped items digest or size differs")
        return self


def verify_collection_page(request: CollectionPageRequest, page: CollectionPage) -> None:
    if page.request != request:
        raise ValueError("Collection page differs from authorized request")


class ObserveRequest(WireModel):
    schema_version: Literal["1.0"]
    purpose: Literal["connection_observe"]
    binding: OperationBinding
    connector: Connector
    attempt_id: Reference
    config_revision: Digest
    signed_assertion: str = Field(min_length=1, max_length=16_384, repr=False)
    deadline_at_ms: Timestamp


class ObservedSite(WireModel):
    site_id: Reference
    scopes: tuple[Reference, ...] = Field(max_length=256)
    # Presentation only. Site IDs and observed scopes remain the sole authority;
    # display URLs must never be used as an API target or credential audience.
    display_name: str | None = Field(default=None, max_length=200)
    display_url: str | None = Field(default=None, max_length=2048)


class PolicyObserveRequest(WireModel):
    schema_version: Literal["1.0"]
    purpose: Literal["policy_observe"]
    binding: OperationBinding
    connector: Literal["atlassian"]
    connection_id: Reference
    binding_revision: Reference
    site_id: Reference
    config_revision: Digest
    probes: dict[str, dict]
    expected_results: dict[str, Digest]
    signed_assertion: str = Field(min_length=1, max_length=16_384, repr=False)
    deadline_at_ms: Timestamp

    @model_validator(mode="after")
    def bounded_reads(self):
        if (
            set(self.probes)
            != {
                "get_jira_issue",
                "search_jira",
                "get_confluence_page",
                "search_confluence",
            }
            or set(self.expected_results) != set(self.probes)
            or len(json.dumps(self.probes).encode()) > 8192
            or any(arguments.get("cloudId") != self.site_id for arguments in self.probes.values())
        ):
            raise ValueError("Four site-bound read-only policy probes are required")
        return self


class ConnectionObservation(WireModel):
    schema_version: Literal["1.0"]
    purpose: Literal["connection_observe"]
    binding: OperationBinding
    attempt_id: Reference
    config_revision: Digest
    provider_user_id: Reference
    sites: tuple[ObservedSite, ...] = Field(max_length=1000)
    granted_scopes: tuple[Reference, ...] = Field(max_length=256)
    observed_at_ms: Timestamp


class AdapterFailure(WireModel):
    schema_version: Literal["1.0"]
    code: Literal[
        "adapter_unavailable",
        "authority_unavailable",
        "identity_unavailable",
        "adapter_contract_mismatch",
    ]
    retryable: bool = Field(strict=True)


WIRE_TYPES = (
    LegacyBinding,
    AuthorizeRequest,
    Admission,
    DispatchRequest,
    DispatchReceipt,
    CollectionPageRequest,
    CollectionPage,
    ObserveRequest,
    PolicyObserveRequest,
    ConnectionObservation,
    AdapterFailure,
)


def contract_metadata() -> dict:
    """Non-user contract identity; contains no configured owners or providers."""
    schemas = {model.__name__: model.model_json_schema() for model in WIRE_TYPES}
    encoded = json.dumps(schemas, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return {
        "contract_version": CONTRACT_VERSION,
        "schema_sha256": hashlib.sha256(encoded).hexdigest(),
    }
