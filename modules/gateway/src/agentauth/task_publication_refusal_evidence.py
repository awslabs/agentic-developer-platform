"""Exact deployed-image evidence for a native GitHub ref-creation refusal.

A stopped callback and durable diagnostic qualify only a separate retained
publication audit. Earlier immutable Git-object writes may have succeeded.
"""

from __future__ import annotations

from src.agentauth.task_publication_evidence import _StoppedPublicationEvidence
from src.agentauth.task_publication_refusal_recovery import CLASSIFICATION, CONTRACT, MODE, SOURCE_HASHES, validate_diagnostic
from src.tasks.records import payload_digest


class RefCreationRefusalEvidence(_StoppedPublicationEvidence):
    def _read(self, basis):
        diagnostic = validate_diagnostic(basis["publication"].get("failure_diagnostic"))
        evidence = self._collect(basis, contract=CONTRACT)
        return {
            "contract": CONTRACT,
            "mode": MODE,
            "classification": CLASSIFICATION,
            "basis_sha256": payload_digest(basis),
            "sources": SOURCE_HASHES,
            "provider_http_status": 403,
            "diagnostic": diagnostic,
            "prior_git_objects": "may_exist",
            "no_effect_proven": False,
            "replay_permitted": False,
            "output": "unavailable",
            **evidence,
        }
