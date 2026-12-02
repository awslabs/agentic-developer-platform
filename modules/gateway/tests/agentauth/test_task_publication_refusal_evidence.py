"""Prospective 403 evidence cannot be relabeled as historical no-status proof."""

import copy

import pytest

from src.agentauth import task_publication_evidence as historical_module
from src.agentauth import task_publication_refusal_recovery as recovery_module
from src.agentauth.task_publication_recovery import validate_proof as validate_historical
from src.agentauth.task_publication_refusal_evidence import RefCreationRefusalEvidence
from tests.agentauth.test_task_publication_evidence import change_event, historical, recovery, trace_warning  # noqa: F401

DIAGNOSTIC = {
    "category": "refused",
    "http_status": 403,
    "response": {
        "accepted_permissions": "contents=write;contents=write,workflows=write",
        "reason": "resource_not_accessible_by_integration",
        "request_id": "DE29:155762:4402EA4:DA9E63E:6AFA914D",
    },
    "stage": "ref_create",
}


@pytest.fixture
def prospective(historical):  # noqa: F811
    h = historical
    h.basis["contract"] = recovery_module.CONTRACT
    h.basis["publication"]["failure_diagnostic"] = copy.deepcopy(DIAGNOSTIC)
    change_event(h.callback, value={"exception_type": "ProviderRequestError"})
    h.refusal = RefCreationRefusalEvidence(
        aws=h.aws,
        artifacts=h.artifacts,
        account=h.account,
        region="us-east-1",
        log_group="fixture",
        gateway_request_id=h.request_id,
        worker_namespace="workers",
        gateway_namespace="gateway",
        worker_image=h.worker_image,
        gateway_image=h.gateway_image,
    )
    return h


@pytest.mark.asyncio
async def test_ref_refusal_uses_exact_native_diagnostic_and_thirteen_reviewed_sources(prospective):
    h = prospective
    trace_warning(h)
    proof = await h.refusal.read(h.basis)
    recovery_module.validate_proof(proof, h.basis)
    assert proof["contract"] == recovery_module.CONTRACT
    assert proof["mode"] == recovery_module.MODE
    assert proof["classification"] == "ref_creation_refused"
    assert proof["diagnostic"] == h.basis["publication"]["failure_diagnostic"] == DIAGNOSTIC
    assert proof["provider_http_status"] == 403
    assert proof["prior_git_objects"] == "may_exist"
    assert proof["no_effect_proven"] is False and proof["replay_permitted"] is False and proof["output"] == "unavailable"
    assert proof["basis_sha256"] == historical_module.payload_digest(h.basis)
    assert "historical_contract" not in proof
    assert proof["publisher"]["exception_type"] == "ProviderRequestError"
    assert proof["request_evidence"]["worker"]["count"] == 1
    assert proof["request_evidence"]["gateway"]["count"] == 4
    assert proof["request_evidence"]["operation"]["count"] == 2
    assert proof["manifest_sha256"] == h.manifest_digest
    assert proof["image_provenance"]["image"] == h.gateway_image
    assert proof["worker_image_provenance"]["image"] == h.worker_image
    assert h.images.call_args_list[0].kwargs["expected"] == recovery_module.SOURCE_HASHES
    assert h.images.call_args_list[1].kwargs["expected"] == {}
    assert len(proof["sources"]) == 13
    assert set(proof["sources"]) == set(historical_module.SOURCE_HASHES) | {
        "app/src/agentauth/task_publication_diagnostics.py",
        "app/src/agentauth/github_response_diagnostics.py",
    }
    assert proof["sources"] != historical_module.SOURCE_HASHES
    with pytest.raises(ValueError):
        validate_historical(proof, h.basis)


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["OperationRefusedError", "ProviderUnavailableError", "TimeoutError", "ValueError"])
async def test_ref_refusal_rejects_other_callback_contracts(prospective, callback):
    change_event(prospective.callback, value={"exception_type": callback})
    with pytest.raises(ValueError, match="exact stopped serial operation"):
        await prospective.refusal.read(prospective.basis)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["image_sources", "unknown_operation", "worker_identity", "manifest_digest"])
async def test_ref_refusal_preserves_shared_image_inventory_and_manifest_fences(prospective, fault):
    h = prospective
    if fault == "image_sources":
        h.images.side_effect = ValueError("deployed source hash differs")
    elif fault == "unknown_operation":
        h.rows[h.operation].append(copy.deepcopy(h.callback))
    elif fault == "worker_identity":
        change_event(h.worker, pod={"pod_id": "foreign"})
    elif fault == "manifest_digest":
        h.artifacts.read_artifact.return_value = b"changed"
    with pytest.raises(ValueError):
        await h.refusal.read(h.basis)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["status", "stage", "category", "missing_response", "extra_field", "permissions", "reason", "request_id"])
async def test_ref_refusal_requires_exact_typed_native_diagnostic(prospective, fault):
    h = prospective
    diagnostic = h.basis["publication"]["failure_diagnostic"]
    if fault == "status":
        diagnostic["http_status"] = 404
    elif fault == "stage":
        diagnostic["stage"] = "pull_request_create"
    elif fault == "category":
        diagnostic["category"] = "transport_unavailable"
    elif fault == "missing_response":
        del diagnostic["response"]
    elif fault == "extra_field":
        diagnostic["inferred_permission"] = "workflows"
    elif fault == "permissions":
        diagnostic["response"]["accepted_permissions"] = "workflows=write;contents=write"
    elif fault == "reason":
        diagnostic["response"]["reason"] = "resource_not_accessible_by_personal_access_token"
    elif fault == "request_id":
        diagnostic["response"]["request_id"] = "not-a-provider-request-id"
    with pytest.raises(ValueError):
        await h.refusal.read(h.basis)
    assert not h.reader.call_count and not h.images.call_count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["diagnostic", "basis_diagnostic", "basis_inventory", "sources", "image_sources", "callback", "status", "prior_objects"]
)
async def test_ref_refusal_proof_rejects_source_callback_and_diagnostic_drift(prospective, fault):
    h = prospective
    proof = copy.deepcopy(await h.refusal.read(h.basis))
    if fault in {"diagnostic", "basis_diagnostic"}:
        diagnostic = proof["diagnostic"] if fault == "diagnostic" else h.basis["publication"]["failure_diagnostic"]
        diagnostic["response"]["request_id"] = "AAAA:1:2:3:4"
    elif fault == "basis_inventory":
        h.basis["operations_sha256"] = "0" * 64
    elif fault == "sources":
        proof["sources"] = historical_module.SOURCE_HASHES
    elif fault == "image_sources":
        proof["image_provenance"]["sources"] = historical_module.SOURCE_HASHES
    elif fault == "callback":
        proof["publisher"]["exception_type"] = "OperationRefusedError"
    elif fault == "status":
        proof["provider_http_status"] = None
    elif fault == "prior_objects":
        proof["prior_git_objects"] = "absent"
    with pytest.raises(ValueError):
        recovery_module.validate_proof(proof, h.basis)


@pytest.mark.asyncio
async def test_historical_adapter_rejects_prospective_basis_without_relabeling(prospective):
    with pytest.raises(ValueError, match="Historical evidence cannot admit"):
        await prospective.evidence.read(prospective.basis)
    assert not prospective.reader.call_count


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["callback", "status", "diagnostic"])
async def test_historical_contract_rejects_new_failure_fields(historical, fault):  # noqa: F811
    h = historical
    if fault == "callback":
        change_event(h.callback, value={"exception_type": "ProviderRequestError"})
        with pytest.raises(ValueError):
            await h.evidence.read(h.basis)
    elif fault == "diagnostic":
        h.basis["publication"]["failure_diagnostic"] = DIAGNOSTIC
        with pytest.raises(ValueError):
            await h.evidence.read(h.basis)
    else:
        proof = await h.evidence.read(h.basis)
        proof["provider_http_status"] = 403
        with pytest.raises(ValueError):
            validate_historical(proof, h.basis)
