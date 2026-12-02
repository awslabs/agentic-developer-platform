"""Evaluation and measurement definitions inherit immutable native plan acceptance."""

import copy
import hashlib
import json

import pytest
from pydantic import ValidationError

from src.orchestration.compile import HASH_EXCLUDED_FIELDS, HASH_OMITTED_WHEN_ABSENT, plan_hash
from src.orchestration.proposal import LoopProposal
from tests.orchestration.test_proposal import make_proposal


def proposal_document():
    document = make_proposal().model_dump(mode="json")
    document["intent_ref"] = "8887"
    document["nodes"][0].update(issue_ref="8888", repository_identity="aws-e/adp", requirement_revision="a" * 64)
    return document


def binding():
    return {"campaign_id": "controlled-campaign", "source_revision": "b" * 40, "document_sha256": "c" * 64, "requirement_revision": "a" * 64}


@pytest.fixture(params=["devlake_measurement_plan", "devlake_evaluation_contract"])
def binding_key(request):
    return request.param


def test_absent_measurement_binding_preserves_legacy_serialization_and_hash(binding_key):
    proposal = LoopProposal.model_validate(proposal_document())
    document = proposal.model_dump(mode="json", exclude=HASH_EXCLUDED_FIELDS)
    assert binding_key not in document
    for key in HASH_OMITTED_WHEN_ABSENT - {binding_key}:
        if document.get(key) is None:
            document.pop(key, None)
    for node in document["nodes"]:
        if node.get("evaluation") is None:
            node.pop("evaluation", None)
    expected = hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert plan_hash(proposal) == expected
    explicit_none = LoopProposal.model_validate({**proposal_document(), binding_key: None})
    assert explicit_none.model_dump(mode="json") == proposal.model_dump(mode="json")
    assert plan_hash(explicit_none) == expected


@pytest.mark.parametrize("field,value", [("campaign_id", "different-campaign"), ("source_revision", "d" * 40), ("document_sha256", "e" * 64)])
def test_every_measurement_binding_change_changes_native_plan_identity(field, value, binding_key):
    document = {**proposal_document(), binding_key: binding()}
    proposal = LoopProposal.model_validate(document)
    assert proposal.model_dump(mode="json")[binding_key] == binding()
    assert plan_hash(proposal) != plan_hash(LoopProposal.model_validate(proposal_document()))
    document[binding_key][field] = value
    assert plan_hash(LoopProposal.model_validate(document)) != plan_hash(proposal)


def test_requirement_amendment_changes_identity_and_must_match_all_s01_nodes(binding_key):
    document = {**proposal_document(), binding_key: binding()}
    original = plan_hash(LoopProposal.model_validate(document))
    document[binding_key]["requirement_revision"] = "f" * 64
    with pytest.raises(ValidationError):
        LoopProposal.model_validate(document)
    document["nodes"][0]["requirement_revision"] = "f" * 64
    assert plan_hash(LoopProposal.model_validate(document)) != original
    second = copy.deepcopy(document["nodes"][0])
    second.update(address=second["address"] + "-other", requirement_revision="a" * 64)
    document["nodes"].append(second)
    with pytest.raises(ValidationError):
        LoopProposal.model_validate(document)


@pytest.mark.parametrize("change", [{"intent_ref": "foreign"}, {"nodes": []}])
def test_binding_cannot_authorize_foreign_or_missing_requirements(change, binding_key):
    with pytest.raises(ValidationError):
        LoopProposal.model_validate({**proposal_document(), binding_key: binding(), **change})


@pytest.mark.parametrize("change", [{"campaign_id": "../foreign"}, {"source_revision": "main"}, {"document_sha256": "c" * 40}, {"approved": True}])
def test_binding_rejects_mutable_unbounded_or_asserted_approval_fields(change, binding_key):
    with pytest.raises(ValidationError):
        LoopProposal.model_validate({**proposal_document(), binding_key: {**binding(), **change}})


def test_binding_cannot_use_another_repositorys_issue(binding_key):
    document = proposal_document()
    document["nodes"][0]["repository_identity"] = "other/repository"
    with pytest.raises(ValidationError):
        LoopProposal.model_validate({**document, binding_key: binding()})


def test_definition_bindings_have_distinct_native_plan_identities():
    measurement = LoopProposal.model_validate({**proposal_document(), "devlake_measurement_plan": binding()})
    evaluation = LoopProposal.model_validate({**proposal_document(), "devlake_evaluation_contract": binding()})
    combined = LoopProposal.model_validate({**proposal_document(), "devlake_measurement_plan": binding(), "devlake_evaluation_contract": binding()})
    assert len({plan_hash(measurement), plan_hash(evaluation), plan_hash(combined)}) == 3
