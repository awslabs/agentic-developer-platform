"""Version-one wire checks independent of any parser or storage engine."""

import pytest
from pydantic import ValidationError

from adp_platform_common.understanding import (
    MAX_UNDERSTANDING_RECORDS,
    IndexReceipt,
    IndexRequest,
    L5UnderstandingAdmission,
    UnderstandingAdmission,
    UnderstandingRecord,
)


def test_inline_publication_supports_small_repositories_and_retains_a_hard_cap():
    records = [record(product="product-a", source="repo-one", native=f"symbol-{index}", revision="r1", version="v1")
               for index in range(MAX_UNDERSTANDING_RECORDS + 1)]
    payload = {
        "source_revision": "r1", "source_hash": "a" * 64, "binding_generation": 1,
        "producer": "structure", "producer_version": "1", "configuration_revision": 1,
        "artifacts": [{key: records[0]["evidence_refs"][0][key]
                       for key in ("bucket", "object_key", "version_id", "sha256")}],
        "records": records[:1307],
    }
    assert len(UnderstandingAdmission.model_validate(payload).records) == 1307
    payload["records"] = records[:MAX_UNDERSTANDING_RECORDS]
    assert len(UnderstandingAdmission.model_validate(payload).records) == MAX_UNDERSTANDING_RECORDS
    payload["records"] = records
    with pytest.raises(ValidationError):
        UnderstandingAdmission.model_validate(payload)


def record(*, product, source, native, revision, version):
    return {
        "record_id": f"{product}/{source}/{native}/{revision}",
        "kind": "entity",
        "record_revision": 1,
        "native_ref": {
            "tenant_id": "tenant-one", "product_id": product, "source_id": source,
            "native_id": native, "native_revision": revision,
        },
        "payload": {"display_name": "shared-name"},
        "evidence_refs": [{
            "bucket": "fixture", "object_key": f"{product}/{source}/record",
            "version_id": version, "sha256": "a" * 64, "start": 3, "end": 8,
        }],
        "origin": "extracted", "coverage": {"status": "complete"},
    }


def test_qualified_identity_and_evidence():
    first = UnderstandingRecord.model_validate(
        record(product="product-a", source="repo-one", native="symbol", revision="r1", version="v1")
    )
    second = UnderstandingRecord.model_validate(
        record(product="product-a", source="repo-one", native="symbol", revision="r2", version="v2")
    )
    other = UnderstandingRecord.model_validate(
        record(product="product-b", source="repo-two", native="symbol", revision="r1", version="v3")
    )
    assert len({item.record_id for item in (first, second, other)}) == 3
    assert len({item.evidence_refs[0].version_id for item in (first, second, other)}) == 3
    assert {item.payload["display_name"] for item in (first, second, other)} == {"shared-name"}


@pytest.mark.parametrize("field,value", [
    ("schema_version", 2),
    ("origin", "unknown"),
    ("evidence_refs", []),
    ("native_ref", {"native_id": "symbol"}),
])
def test_missing_or_unqualified_evidence_is_rejected(field, value):
    candidate = record(product="product-a", source="repo-one", native="symbol", revision="r1", version="v1")
    candidate[field] = value
    with pytest.raises(ValidationError):
        UnderstandingRecord.model_validate(candidate)


def test_span_and_edge_are_bounded():
    candidate = record(product="product-a", source="repo-one", native="symbol", revision="r1", version="v1")
    candidate["evidence_refs"][0]["end"] = 3
    with pytest.raises(ValidationError):
        UnderstandingRecord.model_validate(candidate)
    candidate["evidence_refs"][0]["end"] = 8
    candidate.update(kind="edge", from_id="first", to_id="second", relation_type="calls")
    assert UnderstandingRecord.model_validate(candidate).relation_type == "calls"
    del candidate["to_id"]
    with pytest.raises(ValidationError):
        UnderstandingRecord.model_validate(candidate)


def test_index_request_and_receipt_freeze_source_revisions():
    request = IndexRequest(project_id="project-a", profile_revision="r2",
                           sources=[{"source_id": "source-a", "binding_generation": 3,
                                     "native_revision": "sha1"}], configuration_revision=4,
                           idempotency_key="retry-a")
    receipt = IndexReceipt(operation_id="operation-a", project_id=request.project_id,
                           profile_revision=request.profile_revision, sources=request.sources,
                           configuration_revision=request.configuration_revision,
                           run_ids={"source-a": "run-a"}, state="queued",
                           status_url="/agent-context/products/product-a/index-requests/operation-a")
    assert receipt.sources == request.sources
    assert receipt.schema_version == 1


def test_admission_rejects_unlisted_or_mismatched_artifacts():
    native = record(product="product-a", source="repo-one", native="symbol", revision="r1", version="v1")
    payload = {
        "source_revision": "r1", "source_hash": "a" * 64, "binding_generation": 1,
        "producer": "structural", "producer_version": "1", "configuration_revision": 1,
        "artifacts": [{key: native["evidence_refs"][0][key]
                       for key in ("bucket", "object_key", "version_id", "sha256")}],
        "records": [native],
    }
    assert UnderstandingAdmission.model_validate(payload).records[0].native_ref.native_id == "symbol"
    payload["artifacts"][0]["sha256"] = "b" * 64
    with pytest.raises(ValidationError):
        UnderstandingAdmission.model_validate(payload)
    payload["artifacts"][0]["sha256"] = "a" * 64
    payload["records"].append(native)
    with pytest.raises(ValidationError):
        UnderstandingAdmission.model_validate(payload)


def test_l5_receipt_evidence_is_versioned_and_bounded():
    item = record(product="product-a", source="native-key", native="native-result", revision="2", version="unused")
    item["evidence_refs"] = [{"record_key": "native-key", "record_revision": "2",
                              "receipt_id": "receipt-one", "contribution_hash": "a" * 64,
                              "start": 0, "end": 16}]
    payload = {"contribution_id": "contribution-one", "records": [item]}
    assert L5UnderstandingAdmission.model_validate(payload).records[0].evidence_refs[0].receipt_id == "receipt-one"
    payload["records"][0]["evidence_refs"][0]["end"] = 0
    with pytest.raises(ValidationError):
        L5UnderstandingAdmission.model_validate(payload)
    payload["records"][0]["evidence_refs"][0]["end"] = 16
    payload["records"].append(item)
    with pytest.raises(ValidationError):
        L5UnderstandingAdmission.model_validate(payload)
