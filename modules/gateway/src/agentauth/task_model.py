"""One durable, budgeted model invocation per canonical Task turn."""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_budget import task_budget
from src.agentauth.task_model_binding import resolve_task_model
from src.agentauth.task_turns import TaskTurnStore
from src.budget.enforcement_service import BudgetEnforcementService
from src.budget.pricing_decisions import price_completed_usage
from src.chat_logging.service import ChatLoggingService
from src.orchestration.provider_quotes import confirm_quote_spendable, quote_request
from src.proxy.bedrock_signing import bedrock_destination_signer
from src.proxy.pricing_capture import PricingCapture
from src.shared.config import get_settings
from src.tasks.records import base_item, model_operation_sort_key, payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _serialize
from src.usage.service import UsageService

logger = logging.getLogger(__name__)

_RECEIPT_FIELDS = {
    "schema_version",
    "task_id",
    "turn_id",
    "operation_status",
    "handoff",
    "request_digest",
    "model_id",
    "claimed_at",
    "completed_at",
    "usage",
    "reservation_status",
    "automatic_replay_permitted",
    "content",
    "stop_reason",
    "error_code",
    "responses_response",
}


def _valid_response_block(block, request):
    if not isinstance(block, dict):
        return False
    if set(block) == {"type", "text"} and block["type"] == "text":
        return isinstance(block["text"], str)
    from pydantic import ValidationError

    from src.agentauth.task_runtime_routes import ModelThinking, ModelToolUse

    try:
        if block.get("type") == "thinking":
            ModelThinking.model_validate(block)
            return True
        if "tools" not in request:
            return False
        tool = ModelToolUse.model_validate(block)
    except ValidationError:
        return False
    return tool.name in {item["name"] for item in request["tools"]}


def messages_response_content(document, request):
    """Validate and retain provider blocks for lossless conversation history.

    Bedrock can return signed thinking even without a requested tool or thinking
    mode. It remains opaque conversation state; it must never become progress
    or report text. The child extracts text for JSON parsing but returns these
    original blocks in subsequent assistant messages.
    Unknown or malformed blocks still fail, and token usage is accounted from
    the complete provider response by the caller.
    """
    content = document.get("content")
    # A provider refusal may deliberately contain no content and zero output
    # tokens. It is still a known response whose input usage must be settled.
    if (
        not isinstance(content, list)
        or (not content and document.get("stop_reason") != "refusal")
        or any(not _valid_response_block(block, request) for block in content)
    ):
        raise TaskStoreError("task provider returned unsupported content")
    return content


async def invoke_task_messages(db, *, identity, binding, target, request, operation_id, before_send=None):
    credentials = None
    if not target.is_platform:
        from src.tasks.human_authority import principal_owner

        _, owner_id = principal_owner(identity.canonical_principal)
        credentials = await bedrock_destination_signer.get_credentials(db, target, user_id=owner_id)
    kwargs = {
        "region_name": target.region or get_settings().aws_region,
        "config": Config(connect_timeout=5, read_timeout=120, retries={"total_max_attempts": 1}),
    }
    if credentials:
        kwargs.update(
            aws_access_key_id=credentials.access_key_id,
            aws_secret_access_key=credentials.secret_access_key,
            aws_session_token=credentials.session_token,
        )
    client = boto3.client("bedrock-runtime", **kwargs)
    capture = PricingCapture(request_id=operation_id, original_model=binding["model_id"])
    capture.forwarded(client, binding["model_id"])
    body = json.dumps({"anthropic_version": "bedrock-2023-05-31", **request}, separators=(",", ":"))

    def invoke():
        if before_send is not None:
            before_send()
        response = client.invoke_model(modelId=binding["model_id"], contentType="application/json", accept="application/json", body=body)
        raw = response["body"].read(65537)
        response["body"].close()
        if len(raw) > 65536:
            raise TaskStoreError("model response exceeds task frame bound")
        return json.loads(raw), response

    document, metadata = await run_in_threadpool(invoke)
    content = messages_response_content(document, request)
    usage = document.get("usage", {})
    if any(type(usage.get(field)) is not int or usage[field] < 0 for field in ("input_tokens", "output_tokens")):
        raise TaskStoreError("task provider usage unavailable")
    if usage["output_tokens"] > request["max_tokens"]:
        raise TaskStoreError("task provider output exceeded bound")
    capture.response(document, metadata)
    stop_reason = document.get("stop_reason")
    has_tool = any(block["type"] == "tool_use" for block in content)
    allowed_stops = {"end_turn", "max_tokens", "stop_sequence", "refusal"}
    if "tools" in request:
        allowed_stops.add("tool_use")
    if not capture.provider_request_id or stop_reason not in allowed_stops or (stop_reason == "tool_use") != has_tool:
        raise TaskStoreError("task provider completion receipt unavailable")
    decision = await price_completed_usage(
        request_id=operation_id, org_id=identity.tenant, raw_usage=capture.raw_usage, evidence=capture.routing, api_format="anthropic"
    )
    return {
        "content": content,
        "stop_reason": document.get("stop_reason"),
        "usage": {key: usage[key] for key in ("input_tokens", "output_tokens")},
        "price": decision,
        "provider_request_id": capture.provider_request_id,
    }


async def write_task_usage_event(*, context, identity, binding, decision, usage, latency_ms):
    """Await the existing budget-tracker transport; persist no conversation text."""
    logger_service = ChatLoggingService()
    if not logger_service.enabled:
        raise TaskStoreError("task usage settlement transport unavailable")
    timestamp = datetime.now(UTC)
    document = logger_service._build_chat_log(
        request_id=decision.request_id,
        timestamp=timestamp,
        org_id=identity.tenant,
        user_id=context.user_id,
        team_id=context.team_id,
        department_id=context.department_id,
        root_human_id="",
        account_type=context.account_type,
        model=binding["model_id"],
        api_format="openai" if binding["transport"] == "openai_responses" else "anthropic",
        latency_ms=latency_ms,
        scrubbed_request={},
        scrubbed_response={"model": binding["model_id"], "usage": usage},
        scrub_level="basic",
        total_redactions=0,
        pii_types_found=[],
        patterns_matched=[],
        headers_scrubbed=[],
        pricing_decision=decision.to_dict(),
    )
    written = await logger_service._get_s3_writer().write_log(
        log_data=document.model_dump(mode="json"),
        org_id=identity.tenant,
        user_id=context.user_id,
        request_id=decision.request_id,
        timestamp=timestamp,
    )
    if not written:
        raise TaskStoreError("task usage settlement event unavailable")


class TaskModel:
    def __init__(
        self,
        repository,
        *,
        db,
        budget=None,
        readiness=resolve_task_model,
        provider=None,
        enforcement=None,
        usage_writer=None,
        event_writer=write_task_usage_event,
        clock=None,
    ):
        self.repository, self.db = repository, db
        self.budget = budget or task_budget(repository)
        self.readiness, self.provider = readiness, provider
        self.enforcement = enforcement or BudgetEnforcementService(db_session=db)
        self.usage_writer = usage_writer or UsageService(db).log_request
        self.event_writer = event_writer
        self.clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def receipt(operation):
        return {name: value for name, value in operation.items() if name in _RECEIPT_FIELDS}

    def _read(self, task_id, turn_id):
        return self.repository._get(task_ops_partition(task_id), model_operation_sort_key(turn_id))

    def _current(self, identity):
        task = self.repository.read_task(identity.task_id)
        if task is None or (task["invocation_id"], int(task["generation"]), task.get("runtime_attempt_id")) != (
            identity.invocation_id,
            identity.generation,
            identity.runtime_attempt_id,
        ):
            raise TaskStoreError("model attempt changed")
        if task["state"] not in {"accepted", "queued", "running", "waiting_for_input"}:
            raise TaskStoreError("task cannot invoke a model")
        if task["deadline_at"] <= self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"):
            raise TaskStoreError("task model deadline elapsed")
        self.repository.resolve_work(task["dispatch_id"], expected_kind="dispatch")
        return task

    def _claim(self, *, identity, turn_id, digest, model_id, max_turns=None, tool_history=None, input_transport=None):
        task = self._current(identity)
        if tool_history is not None:
            from src.agentauth.task_service_policy import TaskServicePolicyStore
            from src.agentauth.task_tool_receipts import TaskToolReceipts
            from src.agentauth.task_tool_routes import authorize_tool

            policies = TaskServicePolicyStore(table_name=self.repository.authority_table_name, client=self.repository._client)
            journal = TaskToolReceipts(
                self.repository,
                authorize=lambda current, tool: authorize_tool(self.repository, policies, current, tool),
                catalogue=tool_history["catalogue"],
                clock=self.clock,
            )
            journal.verify_history(identity=identity, turn_id=turn_id, history=tool_history["history"])
        turn = next((turn for turn in TaskTurnStore(self.repository).list_turns(identity.task_id) if turn["turn_id"] == turn_id), None)
        if turn is None:
            raise TaskStoreError("model turn has not been committed")
        if max_turns is not None and int(turn["turn_number"]) > max_turns:
            raise TaskStoreError("model turn exceeds frozen persona budget")
        operation = base_item(
            partition=task_ops_partition(identity.task_id), sort_key=model_operation_sort_key(turn_id), record_type="TASK_OPS", scope=task["scope"]
        ) | {
            "task_id": identity.task_id,
            "turn_id": turn_id,
            "operation_status": "pending",
            "handoff": "not_started",
            "request_digest": digest,
            **({"model_input_transport": input_transport} if input_transport is not None else {}),
            "model_id": model_id,
            "claimed_at": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "automatic_replay_permitted": False,
            "usage": None,
            "reservation_status": "unknown",
            "owner_token": str(uuid.uuid4()),
            "invocation_id": identity.invocation_id,
            "generation": identity.generation,
            "runtime_attempt_id": identity.runtime_attempt_id,
        }
        transaction = [
            {
                "Put": {
                    "TableName": self.repository.table_name,
                    "Item": _serialize(operation),
                    "ConditionExpression": "attribute_not_exists(event_id)",
                }
            },
            {
                "Update": {
                    "TableName": self.repository.table_name,
                    "Key": _serialize({"event_id": task_partition(identity.task_id), "arrived_at": "META"}),
                    "UpdateExpression": "SET #version = :next",
                    "ConditionExpression": "#version = :version AND runtime_attempt_id = :attempt",
                    "ExpressionAttributeNames": {"#version": "version"},
                    "ExpressionAttributeValues": _serialize(
                        {":next": int(task["version"]) + 1, ":version": int(task["version"]), ":attempt": identity.runtime_attempt_id}
                    ),
                }
            },
        ]
        transaction.extend(self.repository._authority_condition_checks(snapshot=task, runtime_attempt_id=identity.runtime_attempt_id))
        try:
            self.repository._client.transact_write_items(TransactItems=transaction)
            return operation, True
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            existing = self._read(identity.task_id, turn_id)
            if existing and existing["request_digest"] == digest:
                return existing, False
            raise TaskStoreError("model operation claim refused") from None

    def _command_handoff_items(self, operation, updated, task):
        from src.tasks.task_commands import model_handoff_items

        return model_handoff_items(self.repository, operation, updated, task, now=self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"))

    def _save(self, operation, *, authorize_identity=None, **updates):
        updated = {**operation, **updates}
        # Provider evidence belongs to the claimed operation even if cancellation
        # revoked live authority while the provider was processing it. It cannot
        # change task outcome or authorize another provider call.
        for _ in range(3):
            task = self._current(authorize_identity) if authorize_identity else self.repository.read_task(operation["task_id"])
            authority_checks = (
                self.repository._authority_condition_checks(snapshot=task, runtime_attempt_id=authorize_identity.runtime_attempt_id)
                if authorize_identity
                else []
            )
            command_items = self._command_handoff_items(operation, updated, task)
            try:
                self.repository._client.transact_write_items(
                    TransactItems=[
                        {
                            "Put": {
                                "TableName": self.repository.table_name,
                                "Item": _serialize(updated),
                                "ConditionExpression": "owner_token = :owner AND request_digest = :digest AND operation_status = :previous",
                                "ExpressionAttributeValues": _serialize(
                                    {
                                        ":owner": operation["owner_token"],
                                        ":digest": operation["request_digest"],
                                        ":previous": operation["operation_status"],
                                    }
                                ),
                            }
                        },
                        {
                            "Update": {
                                "TableName": self.repository.table_name,
                                "Key": _serialize({"event_id": task_partition(operation["task_id"]), "arrived_at": "META"}),
                                "UpdateExpression": "SET #version = :next, event_sequence = :events",
                                "ConditionExpression": "#version = :version AND event_sequence = :old_events",
                                "ExpressionAttributeNames": {"#version": "version"},
                                "ExpressionAttributeValues": _serialize(
                                    {
                                        ":version": int(task["version"]),
                                        ":next": int(task["version"]) + 1,
                                        ":events": int(task["event_sequence"]) + len(command_items) // 2,
                                        ":old_events": int(task["event_sequence"]),
                                    }
                                ),
                            }
                        },
                    ]
                    + command_items
                    + authority_checks
                )
                return updated
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
        raise TaskStoreError("model receipt persistence unavailable")

    async def execute(self, *, identity, turn_id, request_digest, request, sdk_request=False, responses_request=False, input_transport=None):
        if sdk_request and responses_request:
            raise TaskStoreError("ambiguous model transport")
        if responses_request:
            from src.agentauth.task_responses_profiles import responses_input_profile

            responses_input_profile(tools="tools" in request, input_transport=input_transport is not None).request.model_validate(request)
        if payload_digest(request) != request_digest:
            raise TaskStoreError("model request digest mismatch")
        task = await run_in_threadpool(self._current, identity)
        if sdk_request and task["persona"] not in {
            "agent-task-cyber",
            "agent-task-claude-developer",
            "agent-task-codex-developer",
            "agent-task-flow-supervisor",
        }:
            raise TaskStoreError("SDK model request requires an SDK Task persona")
        import rfc8785

        from src.agentauth.task_model_input import TASK_MODEL_INPUT_MAX_BYTES, TASK_MODEL_INPUT_POLICY, TASK_MODEL_INPUT_REQUEST_SHAPE

        grant = await run_in_threadpool(
            self.repository._get_authority, "TENANT#" + identity.tenant, f"TASK_RUN#{identity.invocation_id}#GEN#{identity.generation:010d}"
        )
        extended = grant["model_binding"].get("request_shape_version") == TASK_MODEL_INPUT_REQUEST_SHAPE
        if extended:
            canonical = rfc8785.dumps(request)
            if (
                not responses_request
                or grant.get("harness", {}).get("model_input_transport") != TASK_MODEL_INPUT_POLICY
                or input_transport != {"version": 1, "byte_length": len(canonical), "content_sha256": request_digest}
                or len(canonical) > TASK_MODEL_INPUT_MAX_BYTES
            ):
                raise TaskStoreError("model input transport binding or quota differs")
        elif input_transport is not None or len(json.dumps(request, ensure_ascii=False).encode()) > 65536:
            raise TaskStoreError("model request exceeds task frame bound")
        existing = await run_in_threadpool(self._read, identity.task_id, turn_id)
        if existing:
            if existing["request_digest"] != request_digest:
                raise TaskStoreError("model turn already has another request")
            return self.receipt(existing)
        transport = "openai_responses" if responses_request else "anthropic_messages"
        if grant["model_binding"].get("transport") != transport:
            raise TaskStoreError("task model transport does not match grant")
        if responses_request:
            from src.agentauth.task_responses_profiles import responses_profile

            admitted_profile = responses_profile(grant["model_binding"].get("request_shape_version"))
            if admitted_profile != responses_input_profile(tools="tools" in request, input_transport=input_transport is not None):
                raise TaskStoreError("task Responses request profile differs from admission")
        max_persona_turns = None
        tool_history = None
        tool_profile = False
        if responses_request:
            from src.admin.persona_models.catalogue import persona_compatibility_class

            if persona_compatibility_class(task["persona"]) != "codex-sdk":
                raise TaskStoreError("Responses requires an admitted Codex persona")
            from src.agentauth.task_harness import TaskHarnessError, validate_harness

            try:
                harness = validate_harness(
                    grant.get("harness"), persona=task["persona"], model_binding=grant["model_binding"], limits=grant["limits"]
                )
            except TaskHarnessError:
                raise TaskStoreError("Responses harness binding unavailable") from None
            declared = harness.get("tools", [])
            tool_profile = bool(declared)
            if tool_profile != ("tools" in request):
                raise TaskStoreError("Responses tool profile differs from frozen admission")
            if declared:
                expected_namespace = [
                    {
                        "type": "namespace",
                        "name": "mcp__adp",
                        "description": "Authorized ADP tools.",
                        "tools": [tool["definition"] for tool in declared],
                    }
                ]
                if request["tools"] != expected_namespace or not {tool["permission"] for tool in declared}.issubset(grant.get("tool_grants", [])):
                    raise TaskStoreError("Responses tools differ from protected catalogue")
                tool_history = {
                    "catalogue": {tool["permission"]: tool["definition"]["name"] for tool in declared},
                    "history": [item for item in request["input"] if item.get("type") in {"function_call", "function_call_output"}]
                    if isinstance(request["input"], list)
                    else [],
                }
            frozen_policy = harness["policy"]
            if request["reasoning"]["effort"] not in frozen_policy["allowedEfforts"]:
                raise TaskStoreError("Responses effort is not admitted")
            if int(self.clock().timestamp() * 1000) >= frozen_policy["deadlineMs"]:
                raise TaskStoreError("Responses persona deadline expired")
            max_persona_turns = frozen_policy["limits"]["maxTurns"]
        output_field = "max_output_tokens" if responses_request else "max_tokens"
        if request[output_field] > int(grant["limits"]["max_output_tokens_per_turn"]):
            raise TaskStoreError("task model output bound exceeded")
        binding, policy, target = await self.readiness(
            self.db,
            tenant=identity.tenant,
            principal=identity.canonical_principal,
            deadline=datetime.fromisoformat(task["deadline_at"].replace("Z", "+00:00")),
            expected_policy_version=grant["model_binding"]["model_policy_version"],
            include_context=True,
            persona=task["persona"],
            **({"responses_tools": True} if tool_profile else {}),
            **({"responses_input_transport": True} if extended else {}),
        )
        # Admission records the then-current pricing evidence. A validated
        # pricing refresh may reach gateway processes between admission and a
        # model turn; it must not change the authorized model or policy. Each
        # operation below still quotes current rates and reserves that quote
        # against the original Task cap before any provider handoff.
        current_pricing = binding.get("pricing_evidence_version")
        admitted_pricing = grant["model_binding"].get("pricing_evidence_version")
        expected_binding = {**grant["model_binding"], "pricing_evidence_version": current_pricing}
        if (
            not isinstance(admitted_pricing, str)
            or not admitted_pricing
            or not isinstance(current_pricing, str)
            or not current_pricing
            or binding != expected_binding
        ):
            raise TaskStoreError("task model binding changed")
        if extended:
            from src.agentauth.task_model_input import require_context_capacity

            require_context_capacity(binding["model_id"], request)
        operation, owned = await run_in_threadpool(
            self._claim,
            identity=identity,
            turn_id=turn_id,
            digest=request_digest,
            model_id=binding["model_id"],
            max_turns=max_persona_turns,
            tool_history=tool_history,
            **({"input_transport": input_transport} if input_transport is not None else {}),
        )
        if not owned:
            return self.receipt(operation)
        started = time.monotonic()
        sent = False
        reserved = False
        independent_task_reserved = False
        error_code = "model_access_denied"
        context = policy.context
        try:
            work_scope = grant["input"].get("work_scope")
            if work_scope is not None:
                from src.products.work_scope import ProjectAttribution, authorize_project_selection, bind_run

                await authorize_project_selection(
                    self.db,
                    user_id=identity.canonical_principal.removeprefix("human:"),
                    tenant_id=identity.tenant,
                    product_id=work_scope["product_id"],
                    project_id=work_scope["project_id"],
                )
                context._project_attribution = await bind_run(
                    self.db,
                    scope=ProjectAttribution(**work_scope),
                    run_id=identity.invocation_id,
                    owner_user_id=identity.canonical_principal.removeprefix("human:"),
                )
                await self.db.commit()
            posture_denial = await self.enforcement.prepare_enforcement_context(context, None)
            if posture_denial is not None:
                error_code = "budget_exceeded"
                raise TaskStoreError("model budget policy unavailable")
            quote_body = json.dumps({"model": binding["model_id"], **request}, separators=(",", ":")).encode()
            quote = await quote_request(quote_body, "/openai/v1/responses" if responses_request else "/v1/messages")
            budget_target = replace(self.budget._target(scope="task:" + identity.task_id, cap=grant["limits"]["max_usd"]), entity_type="run")
            context._policy_quote, context._policy_estimated_cost, context._policy_request_id = quote, quote.total_usd, turn_id
            if context._budget_enforcement_enabled:
                await self.budget._initialize(budget_target)
                context._policy_flow_target = budget_target
            else:
                # Global OFF lifts hierarchy financial stalls, but the Task's
                # explicit allowance remains hard. Do not observe this bounded
                # meter as unbounded or settle it again with hierarchy usage.
                context._policy_flow_target = None
                if await confirm_quote_spendable(quote) is not None:
                    raise TaskStoreError("model quote expired")
                error_code = "budget_exceeded"
                await self.budget.reserve_model_target(operation_id=turn_id, target=budget_target, amount=quote.total_usd)
                independent_task_reserved = reserved = True
                error_code = "model_access_denied"
            verdict = await self.enforcement.check_budget_hierarchy(context, quote.total_usd, request_id=turn_id)
            if not verdict.allowed:
                error_code = "budget_exceeded"
                raise TaskStoreError("model budget refused")
            reserved = True
            if await confirm_quote_spendable(quote) is not None:
                raise TaskStoreError("model quote expired")
            await run_in_threadpool(self._current, identity)
            operation = await run_in_threadpool(self._save, operation, authorize_identity=identity, reservation_status="reserved", handoff="prepared")
            from src.agentauth.task_responses import invoke_task_responses

            def before_send():
                nonlocal sent
                # Native adapters call this immediately before the first
                # network effect. Preparation/validation cannot imply a send.
                sent = True

            provider = self.provider or (invoke_task_responses if responses_request else invoke_task_messages)
            if self.provider is not None:
                # A substituted adapter has no proven send boundary.
                before_send()
            result = await provider(
                self.db,
                identity=identity,
                binding=binding,
                target=target,
                request=request,
                operation_id=turn_id,
                **({"before_send": before_send} if self.provider is None else {}),
            )
            decision = result["price"]
            measured_cost = Decimal(decision.ledger_cost_usd)
            # Missing pricing facts retain the full upper bound, never a guessed
            # zero. The stored pricing decision explicitly records its confidence.
            charged = measured_cost if decision.confidence == "verified" else quote.maximum_cost_usd
            if charged > quote.maximum_cost_usd or charged < 0:
                raise TaskStoreError("provider price exceeds reserved bound")
            receipt_usage = {**result["usage"], "estimated_usd": float(charged)}
            operation = await run_in_threadpool(
                self._save,
                operation,
                operation_status="confirmed",
                handoff="confirmed",
                completed_at=self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
                usage=receipt_usage,
                content=result["content"],
                stop_reason=result["stop_reason"],
                **({"responses_response": result["responses_response"]} if responses_request else {}),
                **({"discarded_response_sha256": result["discarded_response_sha256"]} if "discarded_response_sha256" in result else {}),
                reservation_status="reserved",
                pricing_decision=decision.to_dict(),
                provider_request_id=result["provider_request_id"],
            )
            if decision.confidence != "verified":
                return self.receipt(operation)  # Exact usage exists; unknown price retains the full hold.
            await self.usage_writer(
                context=context,
                model=binding["model_id"],
                input_tokens=result["usage"]["input_tokens"],
                output_tokens=result["usage"]["output_tokens"],
                cost_usd=charged,
                latency_ms=int((time.monotonic() - started) * 1000),
                status_code=200,
                request_id=turn_id,
                agent_run_id=identity.invocation_id,
                pricing_decision=decision,
                reservation_usage_known=True,
                provider_request_id=result["provider_request_id"],
                bedrock_account_id=target.account_id,
                destination_region=target.region or get_settings().aws_region,
            )
            await self.event_writer(
                context=context,
                identity=identity,
                binding=binding,
                decision=decision,
                usage=result["usage"],
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            operation = await run_in_threadpool(self._save, operation, usage_logged=True)
            await self.enforcement.reconcile_reservation(
                context,
                turn_id,
                binding["model_id"],
                result["usage"]["input_tokens"],
                result["usage"]["output_tokens"],
                actual_cost_usd=charged,
                usage_known=True,
            )
            if independent_task_reserved:
                await self.budget.settle_model(operation_id=turn_id, target=budget_target, actual_usd=charged)
            else:
                await self.budget.verify_settlement(turn_id, charged, [budget_target])
            operation = await run_in_threadpool(self._save, operation, reservation_status="settled")
            return self.receipt(operation)
        except Exception as exc:
            logger.warning(
                "Task model operation interrupted",
                extra={"task_id": identity.task_id, "turn_id": turn_id, "exception_type": type(exc).__name__, "provider_may_have_started": sent},
            )
            if operation["operation_status"] == "confirmed":
                return self.receipt(operation)  # Never discard a durable provider receipt.
            if reserved and not sent:
                try:
                    await self.enforcement.reconcile_reservation(
                        context, turn_id, binding["model_id"], 0, 0, actual_cost_usd=Decimal(0), usage_known=True
                    )
                finally:
                    if independent_task_reserved:
                        await self.budget.settle_model(operation_id=turn_id, target=budget_target, actual_usd=Decimal(0))
                    else:
                        await self.budget.verify_settlement(turn_id, Decimal(0), [budget_target])
            operation = await run_in_threadpool(
                self._save,
                operation,
                operation_status="unknown" if sent else "rejected",
                handoff="unknown" if sent else "not_started",
                error_code="model_outcome_unknown" if sent else error_code,
                reservation_status="unknown" if sent else ("reserved" if reserved else "not_reserved"),
                usage=None,
            )
            return self.receipt(operation)
