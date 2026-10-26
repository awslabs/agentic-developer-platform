"""Security Agent binding operations and durable setup receipts."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import rfc8785
import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from l5_services.models.binding import Binding
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork


def _digest(value):
    return sha256(rfc8785.dumps(value)).hexdigest()


def _intent_hash(intent):
    payload = {"operation_id": intent.operation_id, "scope": intent.scope,
               "configuration_id": intent.configuration_id, "request": intent.request,
               "authorization": intent.authorization}
    if intent.binding_generation is not None:
        payload["binding_generation"] = intent.binding_generation
    if intent.owned_resource_receipt is not None:
        payload["owned_resource_receipt"] = intent.owned_resource_receipt
    return _digest(payload)


def view_binding(binding):
    result = {"binding_id": binding.binding_id, "scope": binding.scope,
              "configuration_id": binding.configuration_id, "revision": binding.revision,
              "generation": binding.generation, "state": binding.state, "ownership": binding.ownership,
              "connection_ref": binding.connection_ref, "gaps": binding.gaps,
              "readiness": binding.readiness}
    if binding.native_resource_ref is not None:
        result["native_resource_ref"] = binding.native_resource_ref
    if binding.provider_identity is not None:
        result["provider_identity"] = binding.provider_identity
    return result


def view_operation(operation):
    result = {"operation_id": operation.operation_id, "action": operation.action,
              "state": operation.state, "revision": operation.revision, "gaps": operation.gaps}
    if operation.binding_id is not None:
        result["binding_id"] = operation.binding_id
    if operation.readback_ref is not None:
        result["readback_ref"] = operation.readback_ref
    return result


class BindingStore:
    def __init__(self, session, tenant_id, product_id, project_id, service_id):
        self.session = session
        self.tenant_id = tenant_id
        self.product_id = product_id
        self.project_id = project_id
        self.service_id = service_id

    def _scope(self, model):
        if (model.product_id, model.project_id, model.service_id) != (self.product_id, self.project_id, self.service_id):
            raise HTTPException(404, detail={"code": "not_found"})
        return model

    async def binding(self, binding_id):
        binding = await self.session.get(Binding, (self.tenant_id, binding_id))
        if binding is None:
            raise HTTPException(404, detail={"code": "not_found"})
        self._scope(binding)
        await self.session.refresh(binding)
        return binding

    async def operation(self, operation_id):
        intent = await self.session.get(SetupIntent, (self.tenant_id, operation_id))
        if intent is None:
            raise HTTPException(404, detail={"code": "not_found"})
        self._scope(intent)
        if intent.intent_hash != _intent_hash(intent):
            raise HTTPException(409, detail={"code": "setup_intent_changed"})
        return await self.session.get(BindingOperation, (self.tenant_id, operation_id))

    async def list_bindings(self):
        return (await self.session.scalars(select(Binding).where(
            Binding.tenant_id == self.tenant_id, Binding.product_id == self.product_id,
            Binding.project_id == self.project_id, Binding.service_id == self.service_id,
        ).order_by(Binding.binding_id).limit(100))).all()

    async def start(self, request, key, verified):
        action = request.get("action")
        if action in {"check", "update", "suspend", "resume", "unlink", "cleanup"}:
            raise HTTPException(422, detail={"code": "precondition_required"})
        if (action == "link" and set(request) == {"action", "configuration_revision", "native_resource_ref"}
                and isinstance(request["native_resource_ref"], dict)):
            reference = request["native_resource_ref"]
        elif action == "create" and set(request) == {"action", "configuration_revision"}:
            reference = None
        else:
            raise HTTPException(422, detail={"code": "validation_error"})
        if reference is not None and (set(reference) != {
                "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"
        } or not all(isinstance(value, str) and value for value in reference.values())):
            raise HTTPException(422, detail={"code": "validation_error"})
        connection = verified["connection_ref"]
        if (reference is not None and (reference["tenant_id"], reference["project_id"], reference["source_connection_id"])
                != (self.tenant_id, self.project_id, connection["source_connection_id"])):
            raise HTTPException(404, detail={"code": "not_found"})
        if request.get("configuration_revision") != verified["configuration_revision"]:
            raise HTTPException(412, detail={"code": "precondition_failed"})
        original = await self.session.scalar(select(SetupIntent).where(
            SetupIntent.tenant_id == self.tenant_id, SetupIntent.product_id == self.product_id,
            SetupIntent.project_id == self.project_id, SetupIntent.service_id == self.service_id,
            SetupIntent.actor_id == verified["authorization"]["actor_id"], SetupIntent.idempotency_key == key,
        ))
        if original is not None:
            if (original.request != request or original.configuration_id != verified["configuration_id"]
                    or original.scope != verified["scope"]
                    or original.authorization["delegation_id"] != verified["authorization"]["delegation_id"]
                    or original.authorization["delegation_revision"] != verified["authorization"]["delegation_revision"]):
                raise HTTPException(409, detail={"code": "idempotency_conflict"})
            return await self.operation(original.operation_id)

        operation_id = str(uuid4())
        intent = SetupIntent(tenant_id=self.tenant_id, operation_id=operation_id,
                             product_id=self.product_id, project_id=self.project_id, service_id=self.service_id,
                             actor_id=verified["authorization"]["actor_id"], idempotency_key=key,
                             configuration_id=verified["configuration_id"], scope=verified["scope"],
                             request=request, binding_generation=1, authorization=verified["authorization"],
                             intent_hash="")
        intent.intent_hash = _intent_hash(intent)
        operation = BindingOperation(tenant_id=self.tenant_id, operation_id=operation_id,
                                     action=action, state="accepted", revision=1, gaps=[], attempts=0)
        work = SetupWork(tenant_id=self.tenant_id, work_id=str(uuid4()), operation_id=operation_id,
                         generation=1, due_at=datetime.now(UTC), attempts=0)
        self.session.add_all((intent, operation, work))
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None

        return operation

    async def control(self, request, key, etag, verified):
        action = request.get("action")
        expected = {"action", "configuration_revision", "binding_id"}
        if action == "cleanup":
            expected.add("owned_cleanup_confirmed")
        if (action not in {"check", "update", "suspend", "resume", "unlink", "cleanup"}
                or set(request) != expected or (action == "cleanup" and request["owned_cleanup_confirmed"] is not True)
                or not isinstance(request.get("binding_id"), str) or not request["binding_id"]):
            raise HTTPException(422, detail={"code": "validation_error"})
        if etag is None:
            raise HTTPException(428, detail={"code": "precondition_required"})
        binding = await self.binding(request["binding_id"])
        if (binding.configuration_id != verified["configuration_id"] or binding.scope != verified["scope"]
                or binding.connection_ref != verified["connection_ref"] or binding.provider_identity is None
                or any(binding.provider_identity.get(field) != verified[field]
                       for field in ("account_id", "role_arn", "region"))):
            raise HTTPException(404, detail={"code": "not_found"})
        original = await self.session.scalar(select(SetupIntent).where(
            SetupIntent.tenant_id == self.tenant_id, SetupIntent.product_id == self.product_id,
            SetupIntent.project_id == self.project_id, SetupIntent.service_id == self.service_id,
            SetupIntent.actor_id == verified["authorization"]["actor_id"], SetupIntent.idempotency_key == key))
        if original is not None:
            if original.request != request or original.configuration_id != verified["configuration_id"]:
                raise HTTPException(409, detail={"code": "idempotency_conflict"})
            return await self.operation(original.operation_id)
        if etag != f'"{binding.revision}"' or request["configuration_revision"] != verified["configuration_revision"]:
            raise HTTPException(412, detail={"code": "precondition_failed"})
        if binding.state in {"cleaned", "cleanup_pending"} or (binding.state == "unlinked" and action != "cleanup"):
            raise HTTPException(409, detail={"code": "binding_not_active"})
        receipt = None
        if action == "cleanup":
            receipt = binding.creation_receipt
            if binding.ownership != "adp_created" or not isinstance(receipt, dict):
                raise HTTPException(403, detail={"code": "ownership_required"})
            source = await self.session.get(SetupIntent, (self.tenant_id, receipt.get("operation_id")))
            if (source is None or source.configuration_id != binding.configuration_id
                    or source.scope != binding.scope or source.intent_hash != _intent_hash(source)
                    or source.intent_hash != receipt.get("intent_hash") or source.request.get("action") != "create"
                    or receipt.get("native_resource_ref") != binding.native_resource_ref
                    or receipt.get("provider_identity") != binding.provider_identity):
                raise HTTPException(403, detail={"code": "ownership_required"})
        operation_id = str(uuid4())
        generation = binding.generation + 1
        changed = await self.session.execute(update(Binding).where(
            Binding.tenant_id == self.tenant_id, Binding.binding_id == binding.binding_id,
            Binding.revision == binding.revision, Binding.generation == binding.generation,
        ).values(revision=Binding.revision + 1, generation=generation,
                 state={"suspend": "suspended", "unlink": "unlinking", "cleanup": "cleanup_pending"}.get(action, "checking")),
            execution_options={"synchronize_session": False})
        if changed.rowcount != 1:
            await self.session.rollback()
            raise HTTPException(412, detail={"code": "precondition_failed"})
        intent = SetupIntent(tenant_id=self.tenant_id, operation_id=operation_id,
                             product_id=self.product_id, project_id=self.project_id, service_id=self.service_id,
                             actor_id=verified["authorization"]["actor_id"], idempotency_key=key,
                             configuration_id=binding.configuration_id, scope=binding.scope,
                             request=request, binding_generation=generation, authorization=verified["authorization"],
                             owned_resource_receipt=receipt, intent_hash="")
        intent.intent_hash = _intent_hash(intent)
        operation = BindingOperation(tenant_id=self.tenant_id, operation_id=operation_id,
                                     binding_id=binding.binding_id, action=action, state="accepted", revision=1,
                                     gaps=[], attempts=0)
        work = SetupWork(tenant_id=self.tenant_id, work_id=str(uuid4()), operation_id=operation_id,
                         generation=generation, due_at=datetime.now(UTC), attempts=0)
        self.session.add_all((intent, operation, work))
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None
        return operation

    async def _pinned_intent(self, operation_id, verified):
        await self.operation(operation_id)
        intent = await self.session.get(SetupIntent, (self.tenant_id, operation_id))
        if (intent.configuration_id != verified["configuration_id"]
                or intent.scope != verified["scope"]
                or intent.request["configuration_revision"] != verified["configuration_revision"]
                or intent.authorization["delegation_id"] != verified["authorization"]["delegation_id"]
                or intent.authorization["delegation_revision"] != verified["authorization"]["delegation_revision"]
                or (intent.request["action"] == "link" and intent.request["native_resource_ref"]["source_connection_id"]
                    != verified["connection_ref"]["source_connection_id"])):
            raise HTTPException(409, detail={"code": "stale_delegation_or_attempt"})
        return intent

    async def finish_link(self, operation_id, verified, provider):
        intent = await self._pinned_intent(operation_id, verified)
        operation = await self.operation(operation_id)
        if operation.state not in {"accepted", "running", "waiting"}:
            return operation
        claimed = await self.session.execute(update(BindingOperation).where(
            BindingOperation.tenant_id == self.tenant_id, BindingOperation.operation_id == operation_id,
            BindingOperation.state.in_(("accepted", "running", "waiting")),
        ).values(state="running", revision=BindingOperation.revision + 1,
                 attempts=BindingOperation.attempts + 1), execution_options={"synchronize_session": False})
        await self.session.commit()
        if claimed.rowcount != 1:
            return await self.operation(operation_id)
        operation = await self.operation(operation_id)
        reference = intent.request["native_resource_ref"]
        try:
            native = await provider.read(reference, verified)
        except (ConnectionError, TimeoutError, httpx.TransportError):
            operation.state = "waiting"
            operation.gaps = ["native_readback_unavailable"]
            operation.revision += 1
            await self.session.commit()
            return operation
        if (not isinstance(native, dict) or native.get("native_resource_ref") != reference
                or native.get("provider_identity", {}).get("region") != verified["region"]
                or native.get("provider_identity", {}).get("account_id") != verified["account_id"]
                or native.get("provider_identity", {}).get("role_arn") != verified["role_arn"]):
            operation.state = "blocked"
            operation.gaps = ["native_scope_mismatch"]
            operation.revision += 1
            await self.session.commit()
            raise HTTPException(404, detail={"code": "not_found"})

        existing = await self.session.scalar(select(Binding).where(
            Binding.tenant_id == self.tenant_id, Binding.configuration_id == intent.configuration_id,
            Binding.connection_key == _digest(verified["connection_ref"]), Binding.native_key == _digest(reference),
        ))
        connection = verified["connection_ref"]
        if existing is None:
            existing = Binding(tenant_id=self.tenant_id, binding_id=str(uuid4()),
                               product_id=self.product_id, project_id=self.project_id, service_id=self.service_id,
                               configuration_id=intent.configuration_id, scope=intent.scope,
                               revision=1, generation=1, state=native["state"], ownership="customer_linked",
                               connection_ref=connection, connection_key=_digest(connection),
                               native_resource_ref=native["native_resource_ref"], native_key=_digest(native["native_resource_ref"]),
                               provider_identity=native["provider_identity"], readiness=native.get("readiness", []),
                               gaps=native.get("gaps", []))
            self.session.add(existing)
        operation.binding_id = existing.binding_id
        operation.state = "succeeded"
        operation.gaps = []
        operation.revision += 1
        work = await self.session.scalar(select(SetupWork).where(
            SetupWork.tenant_id == self.tenant_id, SetupWork.operation_id == operation_id))
        work.completed_at = datetime.now(UTC)
        await self.session.commit()
        return operation

    async def finish_create(self, operation_id, verified, provider):
        intent = await self._pinned_intent(operation_id, verified)
        operation = await self.operation(operation_id)
        if intent.request["action"] != "create" or operation.state == "succeeded":
            return operation
        if operation.state == "accepted":
            claimed = await self.session.execute(update(BindingOperation).where(
                BindingOperation.tenant_id == self.tenant_id,
                BindingOperation.operation_id == operation_id,
                BindingOperation.state == "accepted",
            ).values(state="running", revision=BindingOperation.revision + 1,
                     attempts=BindingOperation.attempts + 1),
                execution_options={"synchronize_session": False})
            await self.session.commit()
            if claimed.rowcount != 1:
                return await self.operation(operation_id)
            operation.state = "running"
            try:
                native = await provider.create(intent, verified)
            except (ConnectionError, TimeoutError, httpx.TransportError):
                native = None
        elif operation.state in {"running", "outcome_unknown", "waiting"}:
            if operation.reconcile_checks >= 3:
                return operation
            operation.reconcile_checks += 1
            operation.state = "outcome_unknown"
            await self.session.commit()
            try:
                native = await provider.reconcile(intent, verified, operation.native_candidate_id)
            except (ConnectionError, TimeoutError, httpx.TransportError):
                native = None
        else:
            return operation

        receipt = native.get("creation_receipt") if isinstance(native, dict) else None
        reference = native.get("native_resource_ref") if isinstance(native, dict) else None
        if isinstance(native, dict) and isinstance(native.get("candidate_id"), str):
            operation.native_candidate_id = native["candidate_id"]
        if (not isinstance(receipt, dict) or not isinstance(reference, dict)
                or receipt.get("intent_hash") != intent.intent_hash
                or receipt.get("operation_id") != intent.operation_id
                or receipt.get("native_resource_ref") != reference
                or native.get("provider_identity") != receipt.get("provider_identity")
                or any(native.get("provider_identity", {}).get(field) != verified[field]
                       for field in ("account_id", "role_arn", "region"))
                or (reference.get("tenant_id"), reference.get("project_id"),
                    reference.get("source_connection_id")) != (self.tenant_id, self.project_id,
                                                               verified["connection_ref"]["source_connection_id"])):
            operation.state = "outcome_unknown"
            operation.revision += 1
            operation.gaps = ["native_identity_unconfirmed"]
            await self.session.commit()
            return operation

        connection = verified["connection_ref"]
        existing = await self.session.scalar(select(Binding).where(
            Binding.tenant_id == self.tenant_id, Binding.configuration_id == intent.configuration_id,
            Binding.connection_key == _digest(connection), Binding.native_key == _digest(reference),
        ))
        if existing is not None and existing.creation_receipt != receipt:
            operation.state = "outcome_unknown"
            operation.revision += 1
            operation.gaps = ["native_ownership_conflict"]
            await self.session.commit()
            return operation
        if existing is None:
            existing = Binding(tenant_id=self.tenant_id, binding_id=str(uuid4()),
                               product_id=self.product_id, project_id=self.project_id, service_id=self.service_id,
                               configuration_id=intent.configuration_id, scope=intent.scope,
                               revision=1, generation=1, state=native["state"], ownership="adp_created",
                               connection_ref=connection, connection_key=_digest(connection),
                               native_resource_ref=reference, native_key=_digest(reference),
                               provider_identity=native["provider_identity"], creation_receipt=receipt,
                               readiness=native.get("readiness", []), gaps=native.get("gaps", []))
            self.session.add(existing)
        operation.binding_id = existing.binding_id
        operation.native_resource_ref = reference
        operation.creation_receipt = receipt
        operation.state = "succeeded"
        operation.gaps = []
        operation.revision += 1
        work = await self.session.scalar(select(SetupWork).where(
            SetupWork.tenant_id == self.tenant_id, SetupWork.operation_id == operation_id))
        work.completed_at = datetime.now(UTC)
        await self.session.commit()
        return operation

    async def request_reconcile(self, operation_id, reason, key, verified):
        intent = await self._pinned_intent(operation_id, verified)
        operation = await self.operation(operation_id)
        if intent.request["action"] != "create" or operation.state == "succeeded":
            raise HTTPException(409, detail={"code": "reconcile_not_available"})
        if operation.reconcile_key == key:
            if operation.reconcile_reason != reason:
                raise HTTPException(409, detail={"code": "idempotency_conflict"})
            return operation
        if operation.state not in {"running", "outcome_unknown"} or operation.reconcile_checks >= 3:
            raise HTTPException(409, detail={"code": "reconcile_not_available"})
        current_work = await self.session.scalar(select(SetupWork).where(
            SetupWork.tenant_id == self.tenant_id, SetupWork.operation_id == operation_id,
        ).order_by(SetupWork.generation.desc()))
        now = datetime.now(UTC)
        if (current_work.completed_at is None and current_work.lease_until is not None
                and current_work.lease_until.replace(tzinfo=UTC) > now):
            raise HTTPException(409, detail={"code": "setup_attempt_in_progress"})
        current_work.completed_at = now
        self.session.add(SetupWork(tenant_id=self.tenant_id, work_id=str(uuid4()), operation_id=operation_id,
                                   generation=current_work.generation + 1, due_at=now, attempts=0))
        operation.reconcile_key = key
        operation.reconcile_reason = reason
        operation.state = "waiting"
        operation.revision += 1
        await self.session.commit()
        return operation

    async def finish_control(self, operation_id, verified, provider):
        intent = await self._pinned_intent(operation_id, verified)
        operation = await self.operation(operation_id)
        binding = await self.binding(operation.binding_id)
        if (binding.generation != intent.binding_generation or binding.connection_ref != verified["connection_ref"]
                or binding.provider_identity is None
                or any(binding.provider_identity.get(field) != verified[field]
                       for field in ("account_id", "role_arn", "region"))):
            raise HTTPException(409, detail={"code": "stale_binding_generation"})
        if operation.state != "accepted":
            return operation
        claimed = await self.session.execute(update(BindingOperation).where(
            BindingOperation.tenant_id == self.tenant_id, BindingOperation.operation_id == operation_id,
            BindingOperation.state == "accepted",
        ).values(state="running", revision=BindingOperation.revision + 1,
                 attempts=BindingOperation.attempts + 1), execution_options={"synchronize_session": False})
        await self.session.commit()
        if claimed.rowcount != 1:
            return await self.operation(operation_id)
        operation = await self.operation(operation_id)
        action = intent.request["action"]
        target_state = binding.state
        readiness = binding.readiness
        gaps = binding.gaps
        try:
            if action in {"check", "update", "resume"}:
                native = await provider.read(binding.native_resource_ref, verified)
                if (native.get("native_resource_ref") != binding.native_resource_ref
                        or any(native.get("provider_identity", {}).get(field) != verified[field]
                               for field in ("account_id", "role_arn", "region"))):
                    raise ValueError("native_scope_mismatch")
                target_state = native["state"]
                readiness = native.get("readiness", [])
                gaps = native.get("gaps", [])
            elif action == "cleanup":
                if intent.owned_resource_receipt != binding.creation_receipt:
                    raise ValueError("ownership_required")
                absent = await provider.cleanup(binding.native_resource_ref, verified, intent.owned_resource_receipt)
                if not absent:
                    raise ValueError("native_absence_unverified")
                target_state = "cleaned"
            elif action == "unlink":
                target_state = "unlinked"
        except (ConnectionError, TimeoutError, httpx.TransportError, ValueError, PermissionError) as error:
            operation.state = "failed"
            operation.gaps = ([str(error)] if isinstance(error, ValueError) else
                              ["native_scope_mismatch"] if isinstance(error, PermissionError) else
                              ["native_readback_unavailable"])
            if action == "cleanup":
                target_state = "cleanup_failed"
            operation.revision += 1
            work = await self.session.scalar(select(SetupWork).where(
                SetupWork.tenant_id == self.tenant_id, SetupWork.operation_id == operation_id))
            work.blocked_at = datetime.now(UTC)
            work.last_error = operation.gaps[0]
            changed = await self.session.execute(update(Binding).where(
                Binding.tenant_id == self.tenant_id, Binding.binding_id == binding.binding_id,
                Binding.generation == intent.binding_generation,
            ).values(state=target_state, revision=Binding.revision + 1),
                execution_options={"synchronize_session": False})
            if changed.rowcount != 1:
                operation.gaps = ["stale_binding_generation"]
            await self.session.commit()
            return operation
        changed = await self.session.execute(update(Binding).where(
            Binding.tenant_id == self.tenant_id, Binding.binding_id == binding.binding_id,
            Binding.generation == intent.binding_generation,
        ).values(state=target_state, readiness=readiness, gaps=gaps, revision=Binding.revision + 1),
            execution_options={"synchronize_session": False})
        operation.state = "succeeded" if changed.rowcount == 1 else "blocked"
        operation.gaps = [] if changed.rowcount == 1 else ["stale_binding_generation"]
        operation.revision += 1
        work = await self.session.scalar(select(SetupWork).where(
            SetupWork.tenant_id == self.tenant_id, SetupWork.operation_id == operation_id))
        if changed.rowcount == 1:
            work.completed_at = datetime.now(UTC)
        else:
            work.blocked_at = datetime.now(UTC)
            work.last_error = "stale_binding_generation"
        await self.session.commit()
        return operation


def create_bindings_router(backend_dependency):
    router = APIRouter(tags=["l5-security"])

    @router.post("/binding-operations", operation_id="startBindingOperation", status_code=202)
    async def start_binding(product_id: str, project_id: str, service_id: str, body: dict, response: Response,
                            idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                            if_match: str | None = Header(None, alias="If-Match"),
                            backend=Depends(backend_dependency)):
        if service_id != "security":
            raise HTTPException(404, detail={"code": "not_found"})
        if not idempotency_key or re.fullmatch(r"[A-Za-z0-9_-]{16,128}", idempotency_key) is None:
            raise HTTPException(428 if not idempotency_key else 422, detail={"code": "precondition_required" if not idempotency_key else "validation_error"})
        operation = await backend.start_binding(product_id, project_id, service_id, body, idempotency_key, if_match)
        response.headers["ETag"] = f'"{operation.revision}"'
        response.headers["Cache-Control"] = "no-store"
        return view_operation(operation)

    @router.get("/binding-operations/{operation_id}", operation_id="getBindingOperation")
    async def get_operation(product_id: str, project_id: str, service_id: str, operation_id: str,
                            backend=Depends(backend_dependency)):
        if service_id != "security":
            raise HTTPException(404, detail={"code": "not_found"})
        return view_operation(await backend.get_binding_operation(product_id, project_id, service_id, operation_id))

    @router.post("/binding-operations/{operation_id}/reconcile", operation_id="reconcileBindingOperation", status_code=202)
    async def reconcile_binding(product_id: str, project_id: str, service_id: str, operation_id: str,
                                body: dict, response: Response,
                                idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                                backend=Depends(backend_dependency)):
        if service_id != "security":
            raise HTTPException(404, detail={"code": "not_found"})
        if not idempotency_key or re.fullmatch(r"[A-Za-z0-9_-]{16,128}", idempotency_key) is None:
            raise HTTPException(428 if not idempotency_key else 422,
                                detail={"code": "precondition_required" if not idempotency_key else "validation_error"})
        if set(body) != {"reason"} or not isinstance(body["reason"], str) or not 1 <= len(body["reason"].strip()) <= 1000:
            raise HTTPException(422, detail={"code": "validation_error"})
        operation = await backend.reconcile_binding(product_id, project_id, service_id, operation_id,
                                                     body["reason"], idempotency_key)
        response.headers["ETag"] = f'"{operation.revision}"'
        response.headers["Cache-Control"] = "no-store"
        return view_operation(operation)

    @router.get("/bindings", operation_id="listBindings")
    async def list_bindings(product_id: str, project_id: str, service_id: str, response: Response,
                            backend=Depends(backend_dependency)):
        if service_id != "security":
            raise HTTPException(404, detail={"code": "not_found"})
        bindings = await backend.list_bindings(product_id, project_id, service_id)
        response.headers["ETag"] = f'"{_digest([(item.binding_id, item.revision) for item in bindings])}"'
        response.headers["Cache-Control"] = "no-store"
        return {"items": [view_binding(binding) for binding in bindings]}

    @router.get("/bindings/{binding_id}", operation_id="getBinding")
    async def get_binding(product_id: str, project_id: str, service_id: str, binding_id: str, response: Response,
                          backend=Depends(backend_dependency)):
        if service_id != "security":
            raise HTTPException(404, detail={"code": "not_found"})
        binding = await backend.get_binding(product_id, project_id, service_id, binding_id)
        response.headers["ETag"] = f'"{binding.revision}"'
        response.headers["Cache-Control"] = "no-store"
        return view_binding(binding)

    return router
