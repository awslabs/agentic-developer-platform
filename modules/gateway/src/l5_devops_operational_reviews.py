"""Product-owned custom SRE setup, bounded admission and native reconciliation."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from uuid import NAMESPACE_URL, uuid4, uuid5

from botocore.exceptions import ClientError
from fastapi import HTTPException
from l5_services.adapters.devops.operational_reviews import OperationalReviewAdapter
from l5_services.api.configuration import view
from l5_services.devops.operational_reviews import (
    OperationalReviewDefinition,
    OperationalReviewSchedule,
    canonical_digest,
    review_prompt,
    scheduled_expression,
    validate_resources,
    validate_settings,
)
from l5_services.models.devops_operational_review import DevopsOperationalReview, DevopsOperationalReviewRun
from l5_services.models.run import Run
from l5_services.models.work import Work
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.auth.l5_delegation import issue_l5_work_delegation
from src.auth.l5_execution_scope import require_execution_scope
from src.budget.devops_budget import require_devops_budget
from src.l5_backend_devops import DevopsService
from src.l5_devops_resources import require_workload_refs
from src.l5_devops_review_preflight import authority_selection, predecessor_proofs, recheck_authority
from src.l5_service_identity import worker_id
from src.shared.models.vault import CredentialServiceDelegation, UserCredential


def error(code, message, status=409):
    return HTTPException(status, detail={"code": code, "message": message})


def aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def failure(exception):
    if isinstance(exception, ClientError):
        details = exception.response.get("Error") or {}
        return {
            "code": details.get("Code", "provider_error"),
            "operation": exception.operation_name,
            "message": details.get("Message", "AWS rejected the operation")[:2000],
        }
    return {"code": "operational_review_readback_unverified", "message": str(exception)[:2000]}


def definition_view(row):
    return {
        "review_id": row.review_id,
        "name": row.name,
        "state": row.state,
        "binding_id": row.binding_id,
        "configuration_revision": row.configuration_revision,
        "definition": row.definition,
        "native_asset_ref": row.native_asset_ref,
        "last_error": row.last_error,
        "created_at": aware(row.created_at).isoformat(),
    }


def run_view(row):
    return {
        "run_id": row.run_id,
        "review_id": row.review_id,
        "state": row.state,
        "scheduled_at": aware(row.scheduled_at).isoformat(),
        "native_trigger_id": row.native_trigger_id,
        "native_task_id": row.native_task_id,
        "native_execution_id": row.native_execution_id,
        "cleanup_state": row.cleanup_state,
        "result_id": row.result_id,
        "last_error": row.last_error,
        "max_cost": row.request["max_cost"],
    }


def native_policy(binding, expires, *, write=False):
    identity = binding.provider_identity
    arn = f"arn:aws:aidevops:{identity['region']}:{identity['account_id']}:agentspace/{binding.native_resource_ref['record_id']}"
    actions = [
        "GetAgentSpace",
        "GetAsset",
        "GetAssetFile",
        "ListAssets",
        "GetTrigger",
        "ListTriggers",
        "ListGoals",
        "ListBacklogTasks",
        "GetBacklogTask",
        "ListExecutions",
        "ListJournalRecords",
        "ListRecommendations",
        "GetRecommendation",
    ]
    if write:
        actions += ["CreateAsset", "CreateTrigger", "UpdateTrigger"]
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["aidevops:" + item for item in actions],
                    "Resource": arn,
                    "Condition": {
                        "DateLessThan": {"aws:CurrentTime": aware(expires).isoformat()},
                        "StringEquals": {"aws:RequestedRegion": identity["region"]},
                    },
                }
            ],
        },
        separators=(",", ":"),
    )


class OperationalReviewService:
    def __init__(self, backend, *, clock=None):
        self.backend, self.db = backend, backend.db
        self.clock = clock or (lambda: datetime.now(UTC))
        self.devops = DevopsService(backend)

    async def authority(self, product_id, project_id, binding_id, *, execute=False):
        config, version = await self.devops.current(product_id, project_id)
        binding = await self.devops.binding(config, version, binding_id)
        grant = None
        if execute:
            try:
                validate_settings(version.settings)
            except ValueError as exc:
                raise error("operational_review_configuration_required", str(exc)) from None
            if (
                not version.settings.get("enabled")
                or "prevention" not in version.settings.get("capabilities", [])
                or (version.settings.get("devops") or {}).get("paused")
            ):
                raise error("operational_review_not_enabled", "Enable the read-only operational review capability first.")
            candidates = (
                await self.db.scalars(
                    select(CredentialServiceDelegation)
                    .where(
                        CredentialServiceDelegation.tenant_id == self.backend.actor.org_id,
                        CredentialServiceDelegation.product_id == product_id,
                        CredentialServiceDelegation.project_id == project_id,
                        CredentialServiceDelegation.credential_id == binding.connection_ref["record_id"],
                        CredentialServiceDelegation.created_by == self.backend.actor.user_id,
                        CredentialServiceDelegation.service_id == worker_id("devops"),
                        CredentialServiceDelegation.parent_delegation_id.is_(None),
                        CredentialServiceDelegation.operation_id.is_(None),
                        CredentialServiceDelegation.revoked_at.is_(None),
                        CredentialServiceDelegation.expires_at > self.clock(),
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
            candidates = [
                item
                for item in candidates
                if "prevention" in item.capabilities
                and "credential:session" in item.operations
                and item.binding_generation == binding.generation
                and {**binding.connection_ref, "record_type": "credential"} in item.sources
                and (item.execution_scope or {}).get("purpose") != "devops_native_ui"
            ]
            if len(candidates) != 1:
                raise error("delegation_denied", "Authorize the current operational review selection.", 403)
            grant = candidates[0]
            await require_execution_scope(self.db, grant, check_binding=True, binding_id=binding_id, binding_generation=binding.generation)
        return config, version, binding, grant

    async def adapter(self, binding, grant, operation_id, *, write=False):
        provider = await self.devops.selected_provider(
            binding,
            action_id=operation_id,
            expires_at=grant.expires_at,
            session_policy=native_policy(binding, min(aware(grant.expires_at), self.clock() + timedelta(minutes=15)), write=write),
        )
        identity = binding.provider_identity
        space_id = binding.native_resource_ref["record_id"]
        space_arn = f"arn:aws:aidevops:{identity['region']}:{identity['account_id']}:agentspace/{space_id}"
        return OperationalReviewAdapter(self.devops.native(provider), space_id, space_arn=space_arn, clock=self.clock)

    async def list(self, product_id, project_id, binding_id):
        await self.authority(product_id, project_id, binding_id)
        reviews = (
            await self.db.scalars(
                select(DevopsOperationalReview)
                .where(
                    DevopsOperationalReview.tenant_id == self.backend.actor.org_id,
                    DevopsOperationalReview.product_id == product_id,
                    DevopsOperationalReview.project_id == project_id,
                    DevopsOperationalReview.binding_id == binding_id,
                )
                .order_by(DevopsOperationalReview.created_at)
            )
        ).all()
        result = []
        for review in reviews:
            runs = (
                await self.db.scalars(
                    select(DevopsOperationalReviewRun)
                    .where(
                        DevopsOperationalReviewRun.tenant_id == review.tenant_id,
                        DevopsOperationalReviewRun.review_id == review.review_id,
                    )
                    .order_by(DevopsOperationalReviewRun.scheduled_at.desc())
                    .limit(100)
                )
            ).all()
            result.append({**definition_view(review), "runs": [run_view(row) for row in runs]})
        return {"reviews": result, "schedule_mode": "bounded_once"}

    async def selected(self, binding, review_id):
        row = await self.db.get(DevopsOperationalReview, (binding.tenant_id, review_id), populate_existing=True)
        if row is None or (row.product_id, row.project_id, row.binding_id) != (binding.product_id, binding.project_id, binding.binding_id):
            raise error("not_found", "Operational review not found.", 404)
        if row.binding_generation != binding.generation or row.native_space_id != binding.native_resource_ref["record_id"]:
            raise error("operational_review_binding_changed", "The review belongs to an earlier native space binding.")
        return row

    async def create(self, product_id, project_id, binding_id, body, key, if_match):
        body = OperationalReviewDefinition.model_validate(body)
        config, version, binding, grant = await self.authority(product_id, project_id, binding_id, execute=True)
        if body.configuration_revision != version.revision or if_match != f'"{version.hash}"':
            raise error("stale_revision", "Refresh this configuration before setting up a review.", 412)
        refs = await require_workload_refs(
            self.db,
            tenant_id=binding.tenant_id,
            project_id=project_id,
            owner_id=config.owner_id,
            settings=version.settings,
            binding_id=binding_id,
            diagnostic_actions=body.tools,
        )
        try:
            validate_resources(body.model_dump(), binding.provider_identity, [ref["record_id"] for ref in refs])
        except ValueError as exc:
            raise error("operational_review_scope_invalid", str(exc), 422) from None
        definition = body.model_dump()
        identifier = str(
            uuid5(NAMESPACE_URL, canonical_digest([binding.tenant_id, product_id, project_id, binding_id, self.backend.actor.user_id, "review", key]))
        )
        row = await self.db.get(DevopsOperationalReview, (binding.tenant_id, identifier))
        if row is not None:
            if row.definition_hash != canonical_digest(definition):
                raise error("idempotency_conflict", "This setup key already identifies a different review.")
            return definition_view(row)
        same_name = await self.db.scalar(
            select(DevopsOperationalReview).where(
                DevopsOperationalReview.tenant_id == binding.tenant_id,
                DevopsOperationalReview.binding_id == binding_id,
                DevopsOperationalReview.name == body.name,
            )
        )
        if same_name is not None:
            raise error("operational_review_exists", "Use the existing review rather than creating a duplicate.")
        adapter = await self.adapter(binding, grant, identifier, write=True)
        row = DevopsOperationalReview(
            tenant_id=binding.tenant_id,
            review_id=identifier,
            product_id=product_id,
            project_id=project_id,
            binding_id=binding_id,
            binding_generation=binding.generation,
            configuration_revision=version.revision,
            name=body.name,
            definition=definition,
            definition_hash=canonical_digest(definition),
            prompt=review_prompt(definition, binding.scope, identifier),
            native_space_id=binding.native_resource_ref["record_id"],
            state="effect_started",
            created_at=self.clock(),
        )
        self.db.add(row)
        await self.db.commit()
        try:
            row.native_asset_ref = await run_in_threadpool(adapter.create, row)
            row.state, row.last_error = "ready", None
        except Exception as exc:
            row.state, row.last_error = "outcome_unknown", failure(exc)
        await self.db.commit()
        return definition_view(row)

    async def reconcile_definition(self, product_id, project_id, binding_id, review_id):
        _, _, binding, grant = await self.authority(product_id, project_id, binding_id, execute=True)
        row = await self.selected(binding, review_id)
        adapter = await self.adapter(binding, grant, review_id)
        try:
            observed = await run_in_threadpool(adapter.reconcile, row)
            if observed is None:
                row.state, row.last_error = (
                    "outcome_unknown",
                    {
                        "code": "native_review_asset_not_found",
                        "message": "No exact native custom review was found. Creation has not been replayed.",
                    },
                )
            else:
                if row.native_asset_ref is not None and row.native_asset_ref != observed:
                    raise ValueError("native custom agent changed after verified setup")
                row.native_asset_ref, row.state, row.last_error = observed, "ready", None
        except Exception as exc:
            row.state, row.last_error = "outcome_unknown", failure(exc)
        await self.db.commit()
        return definition_view(row)

    async def schedule(self, product_id, project_id, binding_id, review_id, body, key, if_match):
        if not callable(self.backend.publish) or self.backend.sessions is None:
            raise error("operational_review_worker_unavailable", "The DevOps background collector is not installed.", 503)
        body = OperationalReviewSchedule.model_validate(body)
        config, version, binding, grant = await self.authority(product_id, project_id, binding_id, execute=True)
        if body.configuration_revision != version.revision or if_match != f'"{version.hash}"':
            raise error("stale_revision", "Refresh this configuration before scheduling a review.", 412)
        review = await self.selected(binding, review_id)
        if review.state != "ready" or not review.native_asset_ref:
            raise error("operational_review_not_ready", "Reconcile the native custom agent before scheduling it.")
        selected_authority = authority_selection(config, version, binding, grant, review)
        now = self.clock()
        scheduled = body.scheduled_at.astimezone(UTC)
        request = body.model_dump(mode="json")
        run_id = str(uuid5(NAMESPACE_URL, canonical_digest([binding.tenant_id, review_id, self.backend.actor.user_id, "run", key])))
        existing = await self.db.get(DevopsOperationalReviewRun, (binding.tenant_id, run_id))
        if existing is not None:
            if existing.request_hash != canonical_digest(request):
                raise error("idempotency_conflict", "This schedule key already identifies a different run.")
            return run_view(existing)
        try:
            scheduled_expression(scheduled, now)
            max_polls = (version.settings.get("limits") or {}).get("max_polls")
            if type(max_polls) is not int or not 1 <= max_polls <= 60:
                raise ValueError("review observation requires the configured bound of one to sixty polls")
            amount = Decimal(body.max_cost)
            if not amount.is_finite() or amount <= 0 or amount > Decimal(version.settings["limits"]["max_cost"]):
                raise ValueError("review allowance must fit the configured per-run limit")
            deadline = scheduled + timedelta(minutes=75)
            if deadline >= aware(grant.expires_at) or ceil((deadline - now).total_seconds()) > 86400:
                raise ValueError("consent must cover the schedule, native one-hour invocation and 15-minute collection window within 24 hours")
        except ValueError as exc:
            raise error("operational_review_schedule_invalid", str(exc), 422) from None
        # A retained definition can outlive unrelated configuration revisions.
        # Its resources and actions must still be in the current verified scope.
        refs = await require_workload_refs(
            self.db,
            tenant_id=binding.tenant_id,
            project_id=project_id,
            owner_id=config.owner_id,
            settings=version.settings,
            binding_id=binding_id,
            diagnostic_actions=review.definition["tools"],
        )
        try:
            validate_resources(review.definition, binding.provider_identity, [ref["record_id"] for ref in refs])
        except ValueError as exc:
            raise error("operational_review_scope_invalid", str(exc), 422) from None
        reader = await self.adapter(binding, grant, run_id, write=False)
        observed = await run_in_threadpool(reader.asset, review)
        if observed != review.native_asset_ref:
            raise error("operational_review_asset_changed", "The native review definition changed.")
        scope = view(config, version)["scope"]
        limits = {**version.settings["limits"], "max_cost": body.max_cost}

        async def replay():
            return await self.db.get(DevopsOperationalReviewRun, (binding.tenant_id, run_id), populate_existing=True)

        existing = await require_devops_budget(self.db, limits, scope, now, replay)
        if existing is not None:
            if existing.request_hash != canonical_digest(request):
                raise error("idempotency_conflict", "This schedule key already identifies a different run.")
            return run_view(existing)
        predecessors = await predecessor_proofs(self, binding, review, reader)
        # Provider reads may span multiple pages. Re-read the current native
        # gates before admitting anything; the expired predecessors are never
        # resumed or modified by the separately authorized new schedule.
        config, version, binding, grant, review = await recheck_authority(self, selected_authority, scheduled, deadline)
        adapter = await self.adapter(binding, grant, run_id, write=True)
        credential = await self.db.get(UserCredential, binding.connection_ref["record_id"], populate_existing=True)
        if credential is None:
            raise error("delegation_denied", "The selected AWS connection is no longer available.", 403)
        child = await issue_l5_work_delegation(
            self.db,
            self.backend.actor,
            grant,
            credential,
            binding,
            binding.connection_ref,
            [],
            "prevention",
            ceil((deadline - now).total_seconds()),
            "submit",
            "operational-review:" + key,
        )
        admission = {
            "scope": scope,
            "service_id": "devops",
            "configuration_id": config.configuration_id,
            "configuration_revision": version.revision,
            "configuration_hash": version.hash,
            "binding_id": binding_id,
            "binding_generation": binding.generation,
            "actor_id": self.backend.actor.user_id,
            "actor_type": "human",
            "admitted_at": now.isoformat(),
            "causal_origin": "operational_review",
            "connection_ref": binding.connection_ref,
            "native_space_ref": binding.native_resource_ref,
            "provider_identity": binding.provider_identity,
            "limits": limits,
            "delegation_id": child.id,
            "delegation_version": child.revision,
            "review_id": review_id,
            "native_asset_ref": review.native_asset_ref,
            "definition_hash": review.definition_hash,
            "scheduled_at": scheduled.isoformat(),
            **({"predecessor_retirement": predecessors} if predecessors else {}),
        }
        run = Run(
            tenant_id=binding.tenant_id,
            run_id=run_id,
            product_id=product_id,
            project_id=project_id,
            service_id="devops",
            configuration_id=config.configuration_id,
            configuration_revision=version.revision,
            binding_id=binding_id,
            binding_generation=binding.generation,
            trigger_id="operational-review:" + review_id,
            input={
                "service_id": "devops",
                "configuration_revision": version.revision,
                "binding_id": binding_id,
                "capability": "prevention",
                "operational_review_id": review_id,
                "sources": [],
            },
            admission=admission,
            scope=scope,
            state="submitted",
            provider_state="unknown",
            deadline_at=deadline,
            origin="adp_submitted",
        )
        row = DevopsOperationalReviewRun(
            tenant_id=binding.tenant_id,
            run_id=run_id,
            review_id=review_id,
            request=request,
            request_hash=canonical_digest(request),
            scheduled_at=scheduled,
            state="effect_started",
            cleanup_state="not_created",
        )
        self.db.add(run)
        await self.db.flush()
        self.db.add(row)
        # Persist collection work with submission intent. If the process dies
        # after AWS accepts the trigger, the worker reconciles its exact identity.
        work_id = str(uuid4())
        work = Work(tenant_id=binding.tenant_id, work_id=work_id, run_id=run_id, kind="operational_review", generation=1, step=0, due_at=scheduled)
        self.db.add(work)
        await self.db.commit()
        attempted = False
        try:
            # The durable intent precedes AWS effects. Recheck after that
            # commit and hold the selected authority rows through submission.
            await recheck_authority(self, selected_authority, scheduled, deadline, lock=True)
            attempted = True
            row.native_trigger_id = await run_in_threadpool(adapter.create_trigger, review, row)
            row.state, row.cleanup_state = "scheduled", "pending"
            run.provider_state = "running"
            run.monitoring = {"operational_review": run_view(row)}
        except Exception as exc:
            if attempted:
                row.state, row.last_error = "outcome_unknown", failure(exc)
            else:
                # Known no-create outcome: do not enqueue a reconciler for a
                # submission that current consent/configuration prohibited.
                row.state, run.state, run.provider_state = "failed", "blocked", "not_started"
                row.last_error = exc.detail if isinstance(exc, HTTPException) else failure(exc)
                work.completed_at = self.clock()
                run.monitoring = {"operational_review": run_view(row)}
        await self.db.commit()
        from l5_services.dispatcher import dispatch_work

        if attempted:
            await dispatch_work(self.backend.sessions, binding.tenant_id, work_id, self.backend.publish, now=self.clock(), service_id="devops")
        return run_view(row)

    async def reconcile_run(self, product_id, project_id, binding_id, review_id, run_id):
        _, _, binding, _ = await self.authority(product_id, project_id, binding_id, execute=True)
        await self.selected(binding, review_id)
        row = await self.db.get(DevopsOperationalReviewRun, (binding.tenant_id, run_id), populate_existing=True)
        run = await self.db.get(Run, (binding.tenant_id, run_id), populate_existing=True)
        if row is None or row.review_id != review_id or run is None:
            raise error("not_found", "Operational review run not found.", 404)
        # SQL-owned worker rows provide automatic readback, including when the
        # browser closes. This request never creates or resumes native work.
        return run_view(row)
