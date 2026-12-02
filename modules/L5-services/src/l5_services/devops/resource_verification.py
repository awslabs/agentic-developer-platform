"""Journal association submission separately from read-only resource preflight."""

import asyncio

from sqlalchemy import update

from l5_services.adapters.devops.aws_access import AccessDenied
from l5_services.models.devops_space import DevopsSpaceIntent
from l5_services.devops.resource_scope import policy_digest


def association_journal(observation):
    """Old incomplete checks remain uncertain; absence alone is not replay authority."""
    previous = observation or {}
    journal = previous.get("association_journal")
    if journal is not None:
        if (isinstance(journal, dict) and journal.get("version") == 1
                and journal.get("state") in {"not_submitted", "submission_started", "observed", "legacy_unknown"}):
            return dict(journal)
        raise AccessDenied("association_journal_invalid")
    if previous.get("association_id"):
        return {"version": 1, "state": "observed", "association_id": previous["association_id"]}
    if previous:
        return {"version": 1, "state": "legacy_unknown", "legacy_reason": previous.get("reason") or "legacy_resource_observation"}
    return {"version": 1, "state": "not_submitted"}


def recover_legacy_preflight(journal, proof, *, receipt, attempt_id, scope_fingerprint):
    """Only a broker-verified historical preflight proof can resolve old ambiguity."""
    if proof is None or journal["state"] != "legacy_unknown":
        return journal
    unsigned = {key: value for key, value in proof.items() if key != "digest"}
    if (proof.get("version") != 1 or proof.get("kind") != "legacy_managed_reader_preflight"
            or proof.get("retry_operation_id") != attempt_id
            or proof.get("original_setup_operation_id") != receipt.operation_id
            or proof.get("binding_id") != receipt.selection["binding_id"]
            or proof.get("scope_fingerprint") != scope_fingerprint
            or len(proof.get("audit_ids", [])) != 6 or not proof.get("history")
            or proof.get("digest") != policy_digest(unsigned)):
        raise AccessDenied("resource_preflight_recovery_changed")
    return {"version": 1, "state": "not_submitted", "recovery": proof,
            "previous": journal}


def replacement_journal(observation, selection):
    """Admit one reviewed update after an observed prior association.

    An incomplete update retains its submission marker. A new owner request
    alone can never erase uncertainty about a previous provider mutation.
    """
    journal = association_journal(observation)
    prior = selection.replace_association
    if (prior and journal["state"] == "observed"
            and observation.get("association_id") == prior["association_id"]
            and observation.get("role_arn") == prior["role_arn"]
            and observation.get("association_status") == "valid"):
        return {"version": 1, "state": "not_submitted", "operation": "update_association",
                "previous_association": prior, "previous_observation_sha256": policy_digest(observation)}
    return journal


class AssociationSubmission:
    def __init__(self, sessions, receipt, pending, attempt_id):
        self.sessions = sessions
        self.receipt = receipt
        self.pending = pending
        self.attempt_id = attempt_id
        self.journal = dict(pending["association_journal"])
        self.loop = asyncio.get_running_loop()

    @property
    def reconcile_only(self):
        return self.journal["state"] != "not_submitted"

    async def started(self):
        if self.reconcile_only:
            raise AccessDenied("association_outcome_unknown")
        journal = {**self.journal, "version": 1, "state": "submission_started", "attempt_id": self.attempt_id,
                   "scope_fingerprint": self.pending["scope_fingerprint"],
                   "native_space_id": self.receipt.native_space_id}
        async with self.sessions() as session:
            changed = await session.execute(update(DevopsSpaceIntent).where(
                DevopsSpaceIntent.tenant_id == self.receipt.tenant_id,
                DevopsSpaceIntent.operation_id == self.receipt.operation_id,
                DevopsSpaceIntent.state == self.receipt.state,
                DevopsSpaceIntent.configuration_revision == self.receipt.configuration_revision,
                DevopsSpaceIntent.resource_observation["verification_id"].as_string()
                == self.pending["verification_id"],
                DevopsSpaceIntent.resource_observation["association_journal"]["state"].as_string()
                == "not_submitted",
            ).values(resource_observation={**self.pending, "association_journal": journal}))
            await session.commit()
            if changed.rowcount != 1:
                raise AccessDenied("resource_verification_changed_before_submission")
        self.journal = journal

    def before_call(self, operation):
        if operation in {"associate_service", "update_association"}:
            pending = asyncio.run_coroutine_threadsafe(self.started(), self.loop)
            try:
                pending.result(timeout=12)
            except BaseException:
                pending.cancel()
                raise

    def client(self, client):
        # Installed clients journal after the per-call authority check, immediately
        # before the SDK invocation. A rejected broker refresh is not a submission.
        guarded = getattr(client, "_l5_with_before_call", None)
        if guarded is not None:
            return guarded(self.before_call)
        before_call = self.before_call

        class JournaledClient:
            def __getattr__(self, name):
                method = getattr(client, name)
                if name not in {"associate_service", "update_association"}:
                    return method

                def invoke(*args, **kwargs):
                    before_call(name)
                    return method(*args, **kwargs)

                return invoke

        return JournaledClient()

    def observed(self, observation):
        if observation.get("association_id"):
            self.journal = {**self.journal, "state": "observed",
                            "association_id": observation["association_id"]}
        return {**observation, "association_journal": self.journal}
