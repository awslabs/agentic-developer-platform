"""Stopped ref refusal audit for publication-only Product authority.

This prospective contract does not admit a successor Task, replay an old send,
claim that immutable Git objects are absent, or fabricate a publication result.
"""

from __future__ import annotations

import re

from src.agentauth import task_publication_recovery as historical
from src.agentauth.task_publication_diagnostics import PublicationDiagnostic
from src.tasks.records import payload_digest

CONTRACT = "task-stopped-ref-refusal-publication-v1"
MODE = "reviewed_ref_create_refusal_contract"
CLASSIFICATION = "ref_creation_refused"
AUDIT_KEY = "PUBLICATION_RECOVERY#ref-create-403-v1"
# Reviewed deployed publisher, before workflow inheritance was adopted. Future
# implementations need their own reviewed evidence basis, not operator hashes.
SOURCE_HASHES = {
    "app/src/agentauth/task_background.py": "d07c400c735c2d2c186c9b2934cf26c2119ff7ecd594edd7ecf2cca25f727e33",
    "app/src/agentauth/task_repository_scope.py": "aca9d76eb2d4ee1a2765221e731bd62ee4312193b291780b0a1effa289d79328",
    "app/src/agentauth/task_repository_source.py": "0867fe6ee0d614baec27edf2cf1185d08fac6eedbf8e8514c4b5d9b952cde879",
    "app/src/agentauth/github_operation_service.py": "7e8731ca5eddeeffb94e35d0c437df090eaaa1ed07cb7e5fe7d4a73fb4022b4c",
    "app/src/agentauth/task_tool_receipts.py": "53fa4480b3e6eb7e87490c20f1e062461e8817c81f1b422a9ce027a91e4663c0",
    "app/src/agentauth/task_repository_policy.py": "7fae7e004cf4cfb39144f9f2dd71235322bf9d82d43161d323bad3c60a2b8dc3",
    "app/src/agentauth/task_publication_service.py": "a6e2e3c005c20a1dbb186c76f354c1ce599effe374f3b963cea708a1bdbffad2",
    "app/src/agentauth/task_publication_background.py": "a790dc1d943909a99967597a8a41b6ff79d5c460e97231ee62c3db5e8e99010b",
    "app/src/agentauth/task_repository_publication.py": "1a5bc4beac1b74aeca5c97825bcd7ffce0ab6ee69a71ae9ee1d39d4fdbe25342",
    "app/src/agentauth/github_provider.py": "1691f77b0df12ef9e968d6a6a892c2c779817ecabca9e0a18b015fcfc5cb8151",
    "app/src/agentauth/task_tool_routes.py": "2f564d86e9fce2b18b10534b071cbeb94650e30db70bdd0b413031b6f1da07f4",
    "app/src/agentauth/task_publication_diagnostics.py": "a3d71bf7a07f6d9cb3e95dbaa44985a9c3320d715fd10bdd86fa3e4eed1e496a",
    "app/src/agentauth/github_response_diagnostics.py": "134624b89180cc9d87c6f82bf124d06fb3be954399b40f6acffce300cb309eac",
}


def validate_diagnostic(value):
    parsed = PublicationDiagnostic.model_validate(value).model_dump()
    if (
        parsed != value
        or parsed["stage"] != "ref_create"
        or parsed["category"] != "refused"
        or type(parsed["http_status"]) is not int
        or parsed["http_status"] != 403
        or set(parsed.get("response", {})) != {"reason", "request_id", "accepted_permissions"}
        or parsed["response"]["reason"] != "resource_not_accessible_by_integration"
        or not parsed["response"]["request_id"]
        or not parsed["response"]["accepted_permissions"]
    ):
        raise ValueError("Exact typed GitHub ref-creation refusal is required")
    return parsed


def _basis(task, grant, operations, validation, events, artifact, *, now=None):
    return historical._stopped_basis(
        task,
        grant,
        operations,
        validation,
        events,
        artifact,
        now=now,
        contract=CONTRACT,
        audit_key=AUDIT_KEY,
        diagnostic_validator=validate_diagnostic,
    )


def validate_proof(proof, basis):
    diagnostic = validate_diagnostic(basis["publication"]["failure_diagnostic"])
    if (
        proof.get("contract") != CONTRACT
        or proof.get("mode") != MODE
        or proof.get("classification") != CLASSIFICATION
        or proof.get("basis_sha256") != payload_digest(basis)
        or proof.get("sources") != SOURCE_HASHES
        or proof.get("provider_http_status") != 403
        or proof.get("diagnostic") != diagnostic
        or proof.get("prior_git_objects") != "may_exist"
        or proof.get("no_effect_proven") is not False
        or proof.get("replay_permitted") is not False
        or proof.get("output") != "unavailable"
        or proof.get("publisher", {}).get("exception_type") != "ProviderRequestError"
        or proof.get("publisher", {}).get("operation_key") != "publication:" + basis["publication"]["request_digest"]
        or proof.get("image_provenance", {}).get("sources") != SOURCE_HASHES
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", proof.get("image_provenance", {}).get("manifest_sha256", ""))
        or proof.get("manifest_sha256") != basis["publication"]["binding"]["artifact_digest"]
    ):
        raise ValueError("Trusted stopped ref-refusal evidence is required")
    stopped = historical.instant(proof["publisher"]["stopped_at"])
    if not historical.instant(basis["tool"]["claimed_at"]) <= stopped <= historical.instant(
        basis["tool"]["completed_at"]
    ) or stopped >= historical.instant(basis["publication"]["deadline_at"]):
        raise ValueError("Publisher completion callback is outside its original tool window")


def publication_closure(*, repository, task, grant, operations, validation, tool):
    return historical._closure(
        repository=repository,
        task=task,
        grant=grant,
        operations=operations,
        validation=validation,
        tool=tool,
        audit_key=AUDIT_KEY,
        basis_reader=_basis,
        proof_validator=validate_proof,
    )


async def reconcile_publication(
    repository, *, task_id, validation_table, evidence, visibility, reason, apply=False, expected_snapshot=None, budget=None
):
    return await historical._reconcile_publication(
        repository,
        task_id=task_id,
        validation_table=validation_table,
        evidence=evidence,
        visibility=visibility,
        reason=reason,
        apply=apply,
        expected_snapshot=expected_snapshot,
        budget=budget,
        audit_key=AUDIT_KEY,
        classification=CLASSIFICATION,
        basis_reader=_basis,
        proof_validator=validate_proof,
        closure_reader=publication_closure,
        diagnostic_present=True,
    )
