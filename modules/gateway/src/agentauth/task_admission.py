"""Compose authenticated Task admission into the single T1 transaction."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_budget import task_budget
from src.agentauth.task_model_binding import resolve_task_model
from src.agentauth.task_service_policy import TaskServicePolicyStore
from src.tasks.records import idempotency_partition, payload_digest, task_artifact_partition
from src.tasks.store import AcceptanceConditionError, AcceptanceRequest, IdempotencyConflictError, TaskStoreError


class TaskAdmissionError(Exception):
    def __init__(self, code, status):
        self.code, self.status = code, status
        super().__init__(code)


class TaskAdmission:
    def __init__(self, repository, *, policies=None, budget=None, model_resolver=resolve_task_model, clock=None, artifacts=None):
        self.repository = repository
        self.artifacts = artifacts
        self.policies = policies or TaskServicePolicyStore(table_name=repository.authority_table_name, client=repository._client)
        self.budget = budget or task_budget(repository)
        self.model_resolver = model_resolver
        self.clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def receipt(task, *, replayed):
        return {
            "schema_version": "1.0",
            "task_id": task["task_id"],
            "invocation_id": task["invocation_id"],
            "status": "accepted",
            "created_at": task["created_at"],
            "deadline_at": task["deadline_at"],
            "status_url": "/v1/tasks/" + task["task_id"],
            "events_url": "/v1/tasks/" + task["task_id"] + "/events",
            "request_id": task["dispatch_id"],
            "idempotent_replay": replayed,
        }

    async def admit(self, *, caller, submit, idempotency_key, db, limit_overrides=None):
        caller.require("adp-tasks/submit")
        # Internal schedules call this service directly, without the HTTP
        # ingress guard. Closing new intake must cover every admission path
        # while leaving existing Tasks' human authority and recovery intact.
        if os.environ.get("ADP_TASK_API_ADMISSION_ENABLED", "false").lower() != "true":
            raise TaskAdmissionError("prerequisite_unavailable", 503)
        policy = await run_in_threadpool(self.policies.get, tenant_id=caller.tenant_id, canonical_principal_id=caller.principal_id)
        if not policy or policy["status"] != "active" or "submit" not in policy["task_scopes"]:
            raise TaskAdmissionError("disallowed_scope", 403)
        if submit["persona"] not in policy["allowed_personas"]:
            raise TaskAdmissionError("disallowed_persona", 403)
        if limit_overrides is not None:
            # Internal callers may reduce enrolled limits, never extend them.
            # This is not a public SubmitRequest field or caller-supplied authority.
            from decimal import Decimal

            allowed = {"max_duration_minutes", "max_turns", "max_output_tokens_per_turn", "max_usd_per_task"}
            from decimal import InvalidOperation

            try:
                invalid = set(limit_overrides) - allowed or any(
                    isinstance(v, bool)
                    or not Decimal(str(v)).is_finite()
                    or Decimal(str(v)) <= 0
                    or (key != "max_usd_per_task" and type(v) is not int)
                    for key, v in limit_overrides.items()
                )
            except (InvalidOperation, TypeError, ValueError):
                invalid = True
            if invalid:
                raise TaskAdmissionError("invalid_limits", 422)
            policy = {**policy, "limits": {**policy["limits"]}}
            for key, value in limit_overrides.items():
                value = float(value) if key == "max_usd_per_task" else value
                policy["limits"][key] = min(policy["limits"][key], value)
        from src.agentauth.task_tool_policy import TaskToolPolicyError, freeze_tools

        try:
            tool_grants = freeze_tools(submit["persona"], policy)
        except TaskToolPolicyError:
            raise TaskAdmissionError("prerequisite_unavailable", 503) from None
        from src.agentauth.task_repository_policy import TaskRepositoryPolicyError, freeze_repository, repositories

        try:
            inputs = submit.get("inputs", {})
            selector = inputs.get("repository_binding")
            selected = repositories(policy).get(selector, {}) if isinstance(selector, str) else {}
            continuum_source = None
            if selected.get("continuum_branch_source"):
                from fastapi import HTTPException

                from src.l5_continuum_task_source import task_source

                try:
                    continuum_source = await task_source(caller=caller, submit=submit, idempotency_key=idempotency_key, db=db)
                except HTTPException as error:
                    raise TaskAdmissionError("disallowed_repository", 403 if error.status_code < 500 else 503) from None
            repository_binding = freeze_repository(inputs, policy, continuum_source=continuum_source)
        except (TaskRepositoryPolicyError, ValueError, TypeError):
            raise TaskAdmissionError("disallowed_repository", 403) from None

        from src.tasks.repository_authority import CODING_PERSONAS, require_coding_snapshot

        digest = payload_digest(submit)
        idem_key = idempotency_partition(tenant=caller.tenant_id, canonical_principal=caller.principal_id, idempotency_key=idempotency_key)
        existing = await run_in_threadpool(self.repository._read_idempotency, idem_key)
        if existing:
            from src.tasks.prepared_intent import SupersededRequestError, require_live_request

            try:
                require_live_request(existing)
            except SupersededRequestError:
                raise TaskAdmissionError("idempotency_conflict", 409) from None
            if existing["request_digest"] != digest:
                raise TaskAdmissionError("idempotency_conflict", 409)
            task = await run_in_threadpool(self.repository.read_task, existing["task_id"])
            if task is None:
                raise TaskStoreError("accepted task unavailable")
            return self.receipt(task, replayed=True)
        from src.agentauth.task_setup_policy import SETUP_PERSONAS

        setup_tools = frozenset()
        publication_target = None
        if "publication_repair" in submit.get("inputs", {}):
            from fastapi import HTTPException

            from src.l5_security_ci_repair import freeze_target

            try:
                publication_target = await freeze_target(
                    caller=caller, submit=submit, idempotency_key=idempotency_key, frozen=repository_binding, db=db
                )
            except HTTPException as error:
                raise TaskAdmissionError("publication_repair_unavailable", error.status_code) from None
            except (ValueError, KeyError, TypeError):
                raise TaskAdmissionError("publication_repair_unavailable", 409) from None
        setup_context = submit.get("inputs", {}).get("l5_setup")
        if submit["persona"] in SETUP_PERSONAS and isinstance(setup_context, dict) and setup_context.get("discovery"):
            from fastapi import HTTPException

            from src.l5_setup_task_scope import prepared_scope

            try:
                await prepared_scope(db, tenant=caller.tenant_id, principal=caller.principal_id, submit=submit, idempotency_key=idempotency_key)
            except HTTPException as error:
                raise TaskAdmissionError("setup_task_scope_unavailable", error.status_code) from None
            from src.agentauth.task_setup_policy import prepared_tools

            setup_tools = prepared_tools(setup_context)
            tool_grants = tuple(sorted(set(tool_grants) | setup_tools))
        if submit["persona"] == "agent-task-flow-supervisor":
            from fastapi import HTTPException

            from src.orchestration.supervisor_tool_scope import prepared_tools as supervisor_tools

            try:
                admitted = await supervisor_tools(
                    db, tenant=caller.tenant_id, principal=caller.principal_id, submit=submit, idempotency_key=idempotency_key
                )
            except HTTPException as error:
                raise TaskAdmissionError("supervisor_scope_unavailable", error.status_code) from None
            tool_grants = tuple(sorted(set(tool_grants) | admitted))
        if submit["persona"] in CODING_PERSONAS:
            await require_coding_snapshot(caller=caller, submit=submit, policy=policy, db=db)
        now = self.clock()
        deadline = now + timedelta(minutes=int(policy["limits"]["max_duration_minutes"]))
        from src.admin.persona_models.catalogue import persona_compatibility_class

        tool_profile = bool(tool_grants) and persona_compatibility_class(submit["persona"]) == "codex-sdk"

        human_owner = caller.principal_id.startswith("human:")
        project_scope = None
        if submit.get("product_id") or submit.get("project_id"):
            if not human_owner:
                raise TaskAdmissionError("project_owner_required", 403)
            from src.products.work_scope import ProjectScopeError, authorize_project_selection

            try:
                project_scope = await authorize_project_selection(
                    db,
                    user_id=caller.principal_id.removeprefix("human:"),
                    tenant_id=caller.tenant_id,
                    product_id=submit.get("product_id"),
                    project_id=submit.get("project_id"),
                )
            except ProjectScopeError:
                raise TaskAdmissionError("project_access_denied", 403) from None
        release_settings = None
        release_supervision = None
        if "release" in submit.get("inputs", {}):
            from src.agentauth.task_release_settings import freeze_release_settings

            release_settings = await freeze_release_settings(
                db, scope=project_scope, selection=submit["inputs"]["release"], repository=repository_binding
            )
            if submit["persona"] != "agent-task-gpt-developer" or not {"release.inspect", "release.dispatch"} <= set(tool_grants):
                raise TaskAdmissionError("release_tool_unavailable", 403)
        if "release_supervision" in submit.get("inputs", {}):
            if release_settings is None:
                raise TaskAdmissionError("release_supervision_unavailable", 403)
            from src.agentauth.task_release_settings import freeze_release_supervision

            release_supervision = await freeze_release_supervision(
                db, reference=submit["inputs"]["release_supervision"], scope=project_scope, principal=caller.principal_id
            )
        refs = []
        total_bytes = 0
        for artifact_id in submit.get("artifact_ids", []):
            artifact = await run_in_threadpool(self.repository._get, task_artifact_partition(artifact_id), "META")
            if (
                artifact is None
                or artifact.get("scope") != {"tenant": caller.tenant_id, "canonical_principal": caller.principal_id}
                or artifact.get("binding_state") != "unclaimed"
                or int(artifact.get("expires_at", 0)) <= int(now.timestamp())
            ):
                raise TaskAdmissionError("not_found", 404)
            total_bytes += int(artifact["size_bytes"])
            refs.append({key: artifact[key] for key in ("artifact_id", "version", "content_sha256", "content_type")})
        if total_bytes > 1048576:
            raise TaskAdmissionError("payload_too_large", 413)
        task_board = None
        if "task_board" in submit.get("inputs", {}):
            from src.tasks.board import BoardReference, prepare_board, selected_bytes
            from src.tasks.board_tools import TASK_BOARD_TOOLS
            from src.tasks.events import format_timestamp
            from src.tasks.read_store import TaskStoreError as ArtifactStoreError

            try:
                if persona_compatibility_class(submit["persona"]) != "codex-sdk":
                    raise ValueError("Task board requires an enrolled tools-capable agent")
                pointer = BoardReference.model_validate(submit["inputs"]["task_board"])
                if pointer.artifact_id not in submit.get("artifact_ids", []):
                    raise ValueError("Task board must be attached")
                artifacts = self.artifacts
                if artifacts is None:
                    from src.tasks.routes import get_store

                    artifacts = get_store()
                record = await run_in_threadpool(artifacts.load_artifact, artifact_id=pointer.artifact_id)
                if (
                    record is None
                    or record.tenant_id != caller.tenant_id
                    or record.owner_principal_id != caller.principal_id
                    or record.task_id is not None
                    or record.content_length > 32768
                ):
                    raise ValueError("Task board artifact is unavailable")
                content = await run_in_threadpool(artifacts.read_artifact, record=record)
                task_board = prepare_board(pointer=pointer.model_dump(), content=content, artifacts=refs, timestamp=format_timestamp(now))
                loaded = {pointer.artifact_id: (record.content_type, content)}
                for item in task_board["items"]:
                    for ref in item["input_refs"]:
                        if not ref["pointer"]:
                            continue
                        if ref["artifact_id"] not in loaded:
                            evidence = await run_in_threadpool(artifacts.load_artifact, artifact_id=ref["artifact_id"])
                            if (
                                evidence is None
                                or evidence.tenant_id != caller.tenant_id
                                or evidence.owner_principal_id != caller.principal_id
                                or evidence.task_id is not None
                                or evidence.content_sha256 != ref["content_sha256"]
                                or evidence.content_length > 262144
                            ):
                                raise ValueError("Board evidence artifact is unavailable")
                            data = await run_in_threadpool(artifacts.read_artifact, record=evidence)
                            if len(data) != evidence.content_length or hashlib.sha256(data).hexdigest() != ref["content_sha256"]:
                                raise ValueError("Board evidence bytes differ from their reference")
                            loaded[ref["artifact_id"]] = (evidence.content_type, data)
                        content_type, data = loaded[ref["artifact_id"]]
                        selected_bytes(data, content_type, ref["pointer"])
            except (ValueError, TypeError, KeyError):
                raise TaskAdmissionError("invalid_request", 400) from None
            except ArtifactStoreError:
                raise TaskAdmissionError("prerequisite_unavailable", 503) from None
            tool_grants = tuple(sorted(set(tool_grants) | TASK_BOARD_TOOLS))
            tool_profile = True
        from src.agentauth.task_model_input import TASK_MODEL_INPUT_REVISION
        from src.tasks.personas import TASK_PERSONAS

        profile = TASK_PERSONAS.get(submit["persona"])
        expected_model_version = policy.get("model_policy_versions", {}).get(submit["persona"], policy["model_policy_version"])
        if submit["persona"] == "agent-task-flow-supervisor" and human_owner:
            # Each check uses its consenting owner's current persona mapping.
            # The resolved version remains pinned in the Task grant and is
            # revalidated on every model call. This cannot select another model
            # or relax the enrolled allowlist, destination, or probe evidence.
            from sqlalchemy import select

            from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

            preference = await db.scalar(
                select(PersonaModelPreference).where(
                    PersonaModelPreference.org_id == caller.tenant_id,
                    PersonaModelPreference.principal_kind == "human",
                    PersonaModelPreference.principal_id == caller.principal_id.removeprefix("human:"),
                    PersonaModelPreference.persona_key == submit["persona"],
                )
            )
            preference = preference or await db.get(PersonaPlatformDefault, submit["persona"])
            if preference is not None:
                expected_model_version = str(preference.revision)
        input_transport = task_board is not None or (
            tool_profile and profile is not None and profile.harness_contract_revision == TASK_MODEL_INPUT_REVISION
        )
        binding = await self.model_resolver(
            db,
            tenant=caller.tenant_id,
            principal=caller.principal_id,
            deadline=deadline,
            expected_policy_version=expected_model_version,
            persona=submit["persona"],
            **({"responses_tools": True} if tool_profile else {}),
            **({"responses_input_transport": True} if input_transport else {}),
            **({"include_context": True} if human_owner else {}),
        )
        if human_owner:
            binding, owner_policy, _ = binding
            from src.tasks.human_authority import require_admission_headroom

            await require_admission_headroom(owner_policy.context, policy["limits"]["max_usd_per_task"])
        task_id, invocation_id, dispatch_id = "tsk_" + str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        envelope_refs = [{key: ref[key] for key in ("artifact_id", "version", "content_sha256")} for ref in refs]
        input_ref = {"record_type": "TASK", "input_digest": digest, **({"artifact_refs": envelope_refs} if refs else {})}
        assignment = {"grant_pk": "TENANT#" + caller.tenant_id, "grant_sk": f"TASK_RUN#{invocation_id}#GEN#0000000001", "generation": 1}
        envelope = {
            "schema_version": "1.0",
            "kind": "adp.task",
            "task_id": task_id,
            "invocation_id": invocation_id,
            "message_id": invocation_id,
            "dispatch_id": dispatch_id,
            "persona": submit["persona"],
            "request_digest": digest,
            "input_ref": input_ref,
            "assignment_ref": assignment,
        }
        immutable_input = {key: submit[key] for key in ("instructions", "inputs", "acceptance_criteria") if key in submit}
        immutable_input.update(input_digest=digest)
        if project_scope is not None:
            immutable_input["work_scope"] = asdict(project_scope)
        if release_settings is not None:
            immutable_input["release_settings"] = release_settings
        if release_supervision is not None:
            immutable_input["release_supervision"] = release_supervision
        if refs:
            immutable_input["artifacts"] = refs
        turn_limit = int(policy["limits"]["max_turns"])
        if binding["transport"] == "openai_responses":
            turn_limit = min(turn_limit, int(policy["limits"].get("codex_max_turns", turn_limit)), 100 if task_board is not None else 32)
        limits = {
            "max_turns": turn_limit,
            "max_output_tokens_per_turn": min(int(policy["limits"]["max_output_tokens_per_turn"]), 4096)
            if binding["transport"] == "openai_responses"
            else int(policy["limits"]["max_output_tokens_per_turn"]),
            "max_usd": float(policy["limits"]["max_usd_per_task"]),
            "deadline_at": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        from src.agentauth.task_harness import TaskHarnessError, assert_bootstrap_size, freeze_harness

        try:
            harness = freeze_harness(
                persona=submit["persona"],
                model_binding=binding,
                limits=limits,
                service_policy=policy,
                tool_grants=tool_grants,
                setup_tools=setup_tools,
                **({"repository_binding": repository_binding} if repository_binding is not None else {}),
                **({"task_board": True} if task_board is not None else {}),
            )
            if harness is not None:
                if task_board is not None:
                    from src.tasks.board import board_page

                    offset, pages = 0, 0
                    while offset is not None:
                        page = board_page(task_board, offset=offset, limit=32)
                        offset = page["next_offset"]
                        pages += 1
                    # Necessary baseline, not a prediction of completion: read
                    # the board, batch start/validate/done, and return a report.
                    if int(harness["policy"]["limits"]["maxTurns"]) < pages + 4:
                        raise TaskHarnessError("Task board exceeds the admitted minimum turn capacity")
                if json.loads(harness["snapshot"]["definition"])["completionPolicy"] == "validated-change":
                    from src.agentauth.task_completion_service import required_acceptance

                    try:
                        required_acceptance((repository_binding or {}).get("binding", {}), submit.get("acceptance_criteria", []))
                        required = {"repository.read", "repository.write", "repository.commit", "validation.run", "change.create"}
                        if not required.issubset(tool_grants):
                            raise TaskStoreError("Developer tools unavailable")
                    except TaskStoreError:
                        raise TaskHarnessError("Developer completion prerequisites unavailable") from None
                assert_bootstrap_size(harness, immutable_input=immutable_input, model_binding=binding, limits=limits)
        except TaskHarnessError:
            raise TaskAdmissionError("prerequisite_unavailable", 503) from None
        scope = hashlib.sha256(("task-nonterminal:tenant:" + caller.tenant_id).encode()).hexdigest()
        try:
            await run_in_threadpool(
                self.repository._client.put_item,
                TableName=self.repository.authority_table_name,
                Item={
                    "pk": {"S": "TASK_CAPACITY#" + scope},
                    "sk": {"S": "ACTIVE"},
                    "active_count": {"N": "0"},
                    "capacity_limit": {"N": "20"},
                    "reservations": {"M": {}},
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        reservation = await self.budget.reserve_admission(
            tenant=caller.tenant_id, principal=caller.principal_id, idempotency_key=idempotency_key, max_usd=limits["max_usd"], request_digest=digest
        )
        rate_scope = hashlib.sha256(
            ("task-rate:" + caller.tenant_id + ":" + caller.principal_id + ":" + now.strftime("%Y%m%d%H%M")).encode()
        ).hexdigest()
        request = AcceptanceRequest(
            task_id=task_id,
            invocation_id=invocation_id,
            dispatch_id=dispatch_id,
            tenant=caller.tenant_id,
            canonical_principal=caller.principal_id,
            idempotency_key=idempotency_key,
            persona=submit["persona"],
            tool_grants=tool_grants,
            repository_binding=repository_binding,
            publication_target=publication_target,
            harness=harness,
            request_payload=submit,
            task_board=task_board,
            deadline_at=deadline,
            grant_reference=assignment["grant_sk"],
            envelope=envelope,
            immutable_input=immutable_input,
            model_binding=binding,
            run_limits=limits,
            policy_version=int(policy["version"]),
            capacity_scope_hash=scope,
            capacity_limit=20,
            capacity_reservation_id=str(uuid.uuid4()),
            input_reference=input_ref,
            artifact_ids=tuple(submit.get("artifact_ids", [])),
            budget_reservation=reservation,
            submit_rate_scope_hash=rate_scope,
            submit_rate_window_end=int(now.timestamp()) + 120,
        )
        try:
            accepted = await run_in_threadpool(self.repository.accept, request)
        except AcceptanceConditionError as exc:
            # A definitive cancelled transaction and absent idempotency record
            # proves no provider could have spent this reservation.
            await self.budget.abort_admission(reservation)
            from src.tasks.prepared_intent import SupersededRequestError

            if isinstance(exc, SupersededRequestError):
                raise TaskAdmissionError("idempotency_conflict", 409) from None
            if "rate" in str(exc):
                raise TaskAdmissionError("rate_limited", 429) from None
            if "capacity" in str(exc):
                raise TaskAdmissionError("queue_full", 429) from None
            raise TaskAdmissionError("prerequisite_unavailable", 503) from None
        except IdempotencyConflictError:
            # A concurrent successful acceptance owns the same reservation ID.
            # Never release it from the losing conflicting request.
            raise TaskAdmissionError("idempotency_conflict", 409) from None
        # Unknown outcomes retain the upper-bound hold. A retry reads the same
        # idempotency row; it must never release a possibly committed task's cap.
        task = await run_in_threadpool(self.repository.read_task, accepted.task_id)
        return self.receipt(task, replayed=accepted.replayed)
