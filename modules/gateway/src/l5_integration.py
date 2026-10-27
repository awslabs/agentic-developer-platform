"""Host Security configuration using the current Product user's authority."""

import hashlib
import re
from datetime import UTC, datetime

import httpx
from fastapi import Depends, Header, HTTPException, Response
from l5_services.admission import reconcile_and_dispatch, retry_and_dispatch, submit_and_dispatch
from l5_services.api.bindings import BindingStore
from l5_services.api.configuration import ConfigurationStore, view
from l5_services.api.router import create_router
from l5_services.configuration_population import authorized_connection_refs, configuration_options
from l5_services.devops.access import authorize_browser_launch
from l5_services.devops_configuration import integration_readiness
from l5_services.dispatcher import dispatch_work
from l5_services.findings import ResultStore
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.devops_space import DevopsSpaceIntent
from l5_services.models.receipt import RunReceipt
from l5_services.models.setup import SetupWork
from l5_services.profile_handoff import link_configuration
from l5_services.run_access import RunStore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.auth.aws_connection_authority import verified_connection_evidence
from src.auth.dependencies import get_current_user
from src.auth.native_launch_revocation import require_native_launch_session
from src.product_onboarding.handoffs import link_l5_configuration
from src.product_onboarding.source_discovery import authorized_connections
from src.products import routes as product_routes
from src.products.models import ProductProjectBinding
from src.products.source_routes import permitted_source_refs, service_visible_bindings
from src.shared.database import get_db
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from src.shared.schemas.auth import TokenContext


def _record_refs(value):
    if isinstance(value, dict):
        if {"tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"} <= value.keys():
            yield value
        else:
            for child in value.values():
                yield from _record_refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from _record_refs(child)


async def _product_call(operation):
    try:
        return await operation
    except HTTPException as error:
        if error.status_code < 500:
            raise
    except httpx.HTTPStatusError as error:
        if error.response.status_code < 500:
            raise
    except httpx.TransportError:
        pass
    raise HTTPException(503, detail={"code": "dependency_unavailable", "retryable": True}) from None


class GatewayConfigurationBackend:
    def __init__(self, db: AsyncSession, actor: TokenContext, *, publish=None, delegation_id=None, devops_integration_observer=None):
        self.db = db
        self.actor = actor
        self.delegation_id = delegation_id
        self.grant = None
        self.store = ConfigurationStore(db, actor.org_id, actor.user_id)
        self.sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        self.publish = publish
        self.devops_integration_observer = devops_integration_observer

    async def binding_store(self, product_id, project_id, service_id):
        await self.current(product_id, project_id, service_id)
        return BindingStore(self.db, self.store.tenant_id, product_id, project_id, service_id)

    async def list_bindings(self, product_id, project_id, service_id):
        return await (await self.binding_store(product_id, project_id, service_id)).list_bindings()

    async def get_binding(self, product_id, project_id, service_id, binding_id):
        return await (await self.binding_store(product_id, project_id, service_id)).binding(binding_id)

    async def get_binding_operation(self, product_id, project_id, service_id, operation_id):
        return await (await self.binding_store(product_id, project_id, service_id)).operation(operation_id)

    async def binding_authority(self, product_id, project_id, service_id):
        configuration, version = await self.current(product_id, project_id, service_id)
        if service_id != "security" or self.actor.account_type != "human" or configuration.owner_id != self.actor.user_id:
            raise HTTPException(404, detail={"code": "not_found"})
        connection = version.settings.get("connection_ref")
        region = version.settings.get("region")
        if not isinstance(connection, dict) or not isinstance(region, str) or not region:
            raise HTTPException(409, detail={"code": "connection_not_selected"})
        credential = await self.db.get(UserCredential, connection.get("record_id"))
        if (
            credential is None
            or credential.id != connection.get("source_connection_id")
            or credential.org_id != self.store.tenant_id
            or credential.service != "aws"
            or credential.credential_type != "aws_role"
            or credential.aws_verified_version_id != connection.get("record_revision")
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        available = await _product_call(authorized_connections(self.db, self.actor))
        if connection not in [item.get("record_ref") for item, _ in available]:
            raise HTTPException(404, detail={"code": "not_found"})
        try:
            verified_connection_evidence(credential)
        except HTTPException as exc:
            raise HTTPException(503, detail={"code": "selected_connection_unavailable"}) from exc
        selected_account = (credential.scopes or {}).get("account_id")
        selected_role = (credential.scopes or {}).get("role_arn")
        if (
            not isinstance(selected_account, str)
            or re.fullmatch(r"[0-9]{12}", selected_account) is None
            or not isinstance(selected_role, str)
            or re.fullmatch(rf"arn:aws:iam::{selected_account}:role/.+", selected_role) is None
        ):
            raise HTTPException(503, detail={"code": "selected_connection_unavailable"})
        grant = await self.db.scalar(
            select(CredentialServiceDelegation).where(
                CredentialServiceDelegation.tenant_id == self.store.tenant_id,
                CredentialServiceDelegation.product_id == product_id,
                CredentialServiceDelegation.project_id == project_id,
                CredentialServiceDelegation.credential_id == credential.id,
                CredentialServiceDelegation.created_by == self.actor.user_id,
                CredentialServiceDelegation.service_id == "l5-worker",
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > datetime.now(UTC),
            )
        )
        session_ref = {**connection, "record_type": "credential"}
        if grant is None or "credential:session" not in grant.operations or session_ref not in grant.sources:
            raise HTTPException(403, detail={"code": "delegation_denied"})
        store = BindingStore(self.db, self.store.tenant_id, product_id, project_id, service_id)
        verified = {
            "configuration_id": configuration.configuration_id,
            "configuration_revision": version.revision,
            "scope": view(configuration, version)["scope"],
            "connection_ref": connection,
            "account_id": selected_account,
            "region": region,
            "role_arn": selected_role,
            "authorization": {
                "actor_id": self.actor.user_id,
                "delegation_id": grant.id,
                "delegation_revision": grant.revision,
                "authorized_at": datetime.now(UTC).isoformat(),
            },
        }
        return store, verified

    async def dispatch_binding(self, operation):
        work = await self.db.scalar(
            select(SetupWork)
            .where(
                SetupWork.tenant_id == self.store.tenant_id,
                SetupWork.operation_id == operation.operation_id,
                SetupWork.completed_at.is_(None),
            )
            .order_by(SetupWork.generation.desc())
        )
        if self.publish is not None and work is not None:
            await dispatch_work(self.sessions, self.store.tenant_id, work.work_id, self.publish, work_model=SetupWork)

    async def start_binding(self, product_id, project_id, service_id, request, key, if_match=None):
        store, verified = await self.binding_authority(product_id, project_id, service_id)
        if request.get("action") in {"check", "update", "suspend", "resume", "unlink", "cleanup"}:
            operation = await store.control(request, key, if_match, verified)
        else:
            operation = await store.start(request, key, verified)
        await self.dispatch_binding(operation)
        return operation

    async def reconcile_binding(self, product_id, project_id, service_id, operation_id, reason, key):
        store, verified = await self.binding_authority(product_id, project_id, service_id)
        operation = await store.request_reconcile(operation_id, reason, key, verified)
        await self.dispatch_binding(operation)
        return operation

    async def launch_browser(self, product_id, project_id, binding_id, configuration_revision, request):
        if (
            self.actor.account_type != "human"
            or self.actor.auth_source != "jwt"
            or self.actor.token_use != "access"
            or self.actor.expires_at is None
            or self.actor.expires_at.astimezone(UTC) <= datetime.now(UTC)
        ):
            raise HTTPException(401, detail={"code": "session_required"})
        await require_native_launch_session(request.headers.get("Authorization", ""))
        try:
            limit = await request.app.state.ratelimit_service.consume_tool_rate_limit(
                self.actor,
                "l5-devops-browser-launch",
            )
        except Exception:
            raise HTTPException(503, detail={"code": "rate_limit_unavailable"}) from None
        if not limit.allowed:
            raise HTTPException(429, detail={"code": "rate_limited"}, headers={"Retry-After": str(max(1, limit.retry_after_seconds or 1))})
        member, product, project = await _product_call(
            product_routes.scoped_product(
                self.db,
                self.actor,
                product_id,
                project_id,
            )
        )
        if product.archived_at is not None or project.archived_at is not None:
            raise HTTPException(404, detail={"code": "not_found"})
        configuration, version = await self.store.current(product_id, project_id, "devops")
        relationship = await self.relationship(product_id, project_id)
        if relationship is None:
            raise HTTPException(404, detail={"code": "not_found"})
        receipts = (
            await self.db.scalars(
                select(DevopsSpaceIntent).where(
                    DevopsSpaceIntent.tenant_id == self.actor.org_id,
                    DevopsSpaceIntent.configuration_revision == configuration_revision,
                    DevopsSpaceIntent.selection["binding_id"].as_string() == binding_id,
                )
            )
        ).all()
        if len(receipts) != 1:
            raise HTTPException(404, detail={"code": "not_found"})
        authorize_browser_launch(
            self.actor,
            member,
            configuration,
            version,
            receipts[0],
            product_id=product_id,
            project_id=project_id,
            binding_id=binding_id,
            configuration_revision=configuration_revision,
            relationship_revision=relationship.relationship_revision,
            action_allowed=False,
        )
        raise HTTPException(503, detail={"code": "launch_policy_unavailable"})

    async def admission_authority(self, product_id, project_id, service_id):
        await self.current(product_id, project_id, service_id)
        raise HTTPException(503, detail={"code": "work_authority_unavailable"})

    async def submit(self, product_id, project_id, service_id, run_input, idempotency_key):
        verified, source_client = await self.admission_authority(product_id, project_id, service_id)
        return await submit_and_dispatch(self.db, self.sessions, source_client, self.publish, run_input, verified, idempotency_key)

    async def run_store(self, product_id, project_id, service_id):
        await self.profile(product_id, project_id)
        relationship = await self.relationship(product_id, project_id)
        if relationship is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return RunStore(self.db, self.actor.org_id, product_id, project_id, service_id, self.actor.user_id, str(relationship.relationship_revision))

    async def run_source_rights(self, project_id, runs):
        allowed = await _product_call(permitted_source_refs(self.db, self.actor, project_id))
        return [
            run
            for run in runs
            if all(
                source.get("tenant_id") == self.actor.org_id
                and source.get("project_id") == project_id
                and (source.get("source_connection_id"), source.get("record_id")) in allowed
                for source in run.input.get("sources", [])
            )
        ]

    async def get_run(self, product_id, project_id, service_id, run_id):
        store = await self.run_store(product_id, project_id, service_id)
        run = await store.get(run_id)
        if run not in await self.run_source_rights(project_id, [run]):
            raise HTTPException(404, detail={"code": "not_found"})
        return run

    async def list_runs(self, product_id, project_id, service_id, cursor=None):
        store = await self.run_store(product_id, project_id, service_id)
        return await self.run_source_rights(project_id, await store.list(cursor=cursor))

    async def result_store(self, product_id, project_id, service_id):
        return ResultStore(
            self.db,
            await self.list_runs(product_id, project_id, service_id),
            actor_id=self.actor.user_id if self.actor.account_type == "human" else None,
        )

    async def cancel_run(self, product_id, project_id, service_id, run_id, reason, idempotency_key):
        await self.get_run(product_id, project_id, service_id, run_id)
        store = await self.run_store(product_id, project_id, service_id)
        return await store.cancel_queued(run_id, reason, idempotency_key)

    async def reconcile_run(self, product_id, project_id, service_id, run_id, reason, idempotency_key):
        await self.get_run(product_id, project_id, service_id, run_id)
        store = await self.run_store(product_id, project_id, service_id)
        return await reconcile_and_dispatch(store, self.sessions, self.publish, run_id, reason, idempotency_key)

    async def retry_run(self, product_id, project_id, service_id, run_id, reason, idempotency_key):
        await self.get_run(product_id, project_id, service_id, run_id)
        store = await self.run_store(product_id, project_id, service_id)
        await store.owned(run_id)
        receipt = await self.db.get(RunReceipt, store.receipt_key("retry", idempotency_key))
        if receipt is None:
            await store.retryable(run_id)
        verified, source_client = await self.admission_authority(product_id, project_id, service_id)
        return await retry_and_dispatch(self.db, self.sessions, source_client, self.publish, verified, run_id, reason, idempotency_key)

    async def profile(self, product_id: str, project_id: str) -> dict:
        if self.actor.account_type == "service":
            grant, _, _ = await _product_call(
                product_routes.scoped_product(
                    self.db,
                    self.actor,
                    product_id,
                    project_id,
                    self.delegation_id,
                )
            )
            self.grant = grant
            self.store = ConfigurationStore(self.db, grant.tenant_id, grant.created_by)
        return await _product_call(
            product_routes.get_profile(
                product_id,
                project_id,
                Response(),
                self.db,
                self.actor,
                self.delegation_id,
            )
        )

    async def relationship(self, product_id: str, project_id: str):
        return await self.db.scalar(
            select(ProductProjectBinding).where(
                ProductProjectBinding.tenant_id == self.store.tenant_id,
                ProductProjectBinding.product_id == product_id,
                ProductProjectBinding.project_id == project_id,
                ProductProjectBinding.valid_to.is_(None),
            )
        )

    async def current(self, product_id, project_id, service_id):
        await self.profile(product_id, project_id)
        configuration, version = await self.store.current(product_id, project_id, service_id)
        relationship = await self.relationship(product_id, project_id)
        if relationship is None or configuration.relationship_revision != str(relationship.relationship_revision):
            raise HTTPException(404, detail={"code": "not_found"})
        await self.authorize_sources(version, project_id)
        return configuration, version

    async def source_rights(self, project_id):
        if self.actor.account_type == "service":
            if self.grant is None or self.grant.project_id != project_id:
                raise HTTPException(404, detail={"code": "not_found"})
            return {
                (binding.installation_id or binding.credential_id, binding.native_id)
                for binding in await service_visible_bindings(self.db, self.grant)
            }
        return await _product_call(permitted_source_refs(self.db, self.actor, project_id))

    async def authorize_sources(self, version, project_id):
        await self.authorize_settings(version.settings, project_id)

    async def authorize_settings(self, settings, project_id):
        allowed = await self.source_rights(project_id)
        for reference in settings.get("source_refs", []):
            if (
                reference.get("tenant_id") != self.store.tenant_id
                or reference.get("project_id") != project_id
                or (reference.get("source_connection_id"), reference.get("record_id")) not in allowed
            ):
                raise HTTPException(404, detail={"code": "not_found"})
        connection = settings.get("connection_ref")
        if connection is not None and self.actor.account_type == "human":
            connections = await _product_call(authorized_connections(self.db, self.actor))
            allowed_connections = {connection_id for connection_id, _ in allowed}
            available = {
                "coverage": "complete",
                "next_cursor": None,
                "items": [item for item, _ in connections if item.get("connection_ref", {}).get("id") in allowed_connections],
            }
            if connection not in authorized_connection_refs(available, self.store.tenant_id, project_id):
                raise HTTPException(404, detail={"code": "not_found"})
        devops = settings.get("devops")
        if devops is not None:
            connections = await _product_call(authorized_connections(self.db, self.actor)) if self.actor.account_type == "human" else []
            allowed_connections = {connection_id for connection_id, _ in allowed}
            available = {
                "coverage": "complete",
                "next_cursor": None,
                "items": [item for item, _ in connections if item.get("connection_ref", {}).get("id") in allowed_connections],
            }
            connection_refs = authorized_connection_refs(available, self.store.tenant_id, project_id)
            for reference in _record_refs(devops):
                if reference.get("tenant_id") != self.store.tenant_id or reference.get("project_id") != project_id:
                    raise HTTPException(404, detail={"code": "not_found"})
                if reference.get("record_type") == "connection":
                    permitted = (
                        reference in connection_refs
                        if self.actor.account_type == "human"
                        else reference.get("source_connection_id") == reference.get("record_id")
                        and reference.get("record_id") in {connection_id for connection_id, _ in allowed}
                    )
                else:
                    permitted = (reference.get("source_connection_id"), reference.get("record_id")) in allowed
                if not permitted:
                    raise HTTPException(404, detail={"code": "not_found"})

    async def get(self, product_id, project_id, service_id):
        return view(*await self.current(product_id, project_id, service_id))

    async def version(self, product_id, project_id, service_id, revision):
        configuration, _ = await self.current(product_id, project_id, service_id)
        historical = await self.db.get(ConfigurationVersion, (self.store.tenant_id, configuration.configuration_id, revision))
        if historical is None or (
            self.actor.account_type == "human"
            and configuration.owner_id != self.actor.user_id
            and historical.settings.get("visibility") != "product_team"
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        await self.authorize_sources(historical, project_id)
        return view(configuration, historical)

    async def check(self, product_id, project_id, service_id):
        configuration, version = await self.current(product_id, project_id, service_id)
        result = {"ready": version.state == "ready" and configuration.handoff_state == "linked", "gaps": version.gaps, "provider_contacted": False}
        if service_id == "devops":
            observations = []
            if self.devops_integration_observer is not None:
                observations = await self.devops_integration_observer(
                    self.store.tenant_id, product_id, project_id, version.settings, version.revision
                )
                result["provider_contacted"] = True
            result["integrations"] = integration_readiness(version.settings, observations, configuration_revision=version.revision)
            result["ready"] = result["ready"] and all(
                item["status"] == "ready" and not item.get("events", {}).get("requested_mode_unavailable") for item in result["integrations"]
            )
        return result

    async def options(self, product_id, project_id, service_id):
        profile = await self.profile(product_id, project_id)
        _, _, available = await self.profile_inputs(profile, product_id, project_id, service_id)
        return configuration_options(profile, available, service_id)

    async def handoff(self, configuration, version, product_id, project_id, idempotency_key):
        product_capabilities = ["devops"] if configuration.service_id == "devops" else version.settings["capabilities"]
        relationship = await self.relationship(product_id, project_id)
        if relationship is None or configuration.relationship_revision != str(relationship.relationship_revision):
            raise HTTPException(404, detail={"code": "not_found"})
        profile_ref = version.settings["profile_ref"]
        if profile_ref["source_connection_id"] != relationship.source_connection_id:
            raise HTTPException(404, detail={"code": "not_found"})
        reference = {
            "tenant_id": self.store.tenant_id,
            "project_id": project_id,
            "source_connection_id": relationship.source_connection_id,
            "record_type": "l5_configuration",
            "record_id": configuration.configuration_id,
            "record_revision": str(version.revision),
        }

        async def read_profile():
            return await self.profile(product_id, project_id)

        async def patch_profile(patch, revision, key):
            request_key = hashlib.sha256(f"{key}:{revision}".encode()).hexdigest()
            await link_l5_configuration(
                self.db,
                self.actor,
                product_id,
                project_id,
                reference,
                product_capabilities,
                revision,
                request_key,
            )

        key = hashlib.sha256(f"{self.actor.org_id}:{configuration.configuration_id}:{idempotency_key}".encode()).hexdigest()
        try:
            configuration.handoff_state = await link_configuration(
                read_profile,
                patch_profile,
                reference,
                product_capabilities,
                key,
            )
        except ValueError:
            configuration.handoff_state = "pending"
        await self.db.commit()
        return view(configuration, version)

    async def retry_handoff(self, product_id, project_id, service_id, idempotency_key, if_match):
        if self.actor.account_type != "human":
            raise HTTPException(404, detail={"code": "not_found"})
        configuration, version = await self.current(product_id, project_id, service_id)
        if if_match != f'"{version.hash}"':
            raise HTTPException(412, detail={"code": "stale_revision"})
        return await self.handoff(configuration, version, product_id, project_id, idempotency_key)

    async def profile_inputs(self, profile, product_id, project_id, service_id="security"):
        relationship = await self.relationship(product_id, project_id)
        if relationship is None:
            raise HTTPException(404, detail={"code": "not_found"})
        profile_ref = {
            "tenant_id": self.actor.org_id,
            "project_id": project_id,
            "source_connection_id": relationship.source_connection_id,
            "record_type": "product",
            "record_id": product_id,
            "record_revision": str(profile["revision"]),
        }
        allowed = await _product_call(permitted_source_refs(self.db, self.actor, project_id))
        connections = [
            source
            for source, _ in await _product_call(authorized_connections(self.db, self.actor))
            if any(connection_id == source["connection_ref"]["id"] for connection_id, _ in allowed)
        ]
        configuration = profile.get("configuration") or {}
        if service_id == "devops":
            candidates = (configuration.get("advanced") or {}).get("environments") or []
        else:
            basic = configuration.get("basic") or {}
            candidates = [reference for field in ("repositories", "documents") for reference in basic.get(field) or []]
        available = {
            "coverage": "complete",
            "next_cursor": None,
            "items": [
                {
                    "connection_ref": connection["connection_ref"],
                    "record_ref": connection.get("record_ref"),
                    "resources": [
                        reference
                        for reference in candidates
                        if (reference.get("source_connection_id"), reference.get("record_id")) in allowed
                        and reference.get("source_connection_id") == connection["connection_ref"]["id"]
                    ],
                }
                for connection in connections
            ],
        }
        return relationship, profile_ref, available

    async def refresh(self, product_id, project_id, service_id, profile_ref, idempotency_key, if_match):
        if self.actor.account_type != "human":
            raise HTTPException(404, detail={"code": "not_found"})
        configuration, previous = await self.current(product_id, project_id, service_id)
        profile = await self.profile(product_id, project_id)
        _, current_ref, available = await self.profile_inputs(profile, product_id, project_id, service_id)
        if profile_ref != current_ref:
            raise HTTPException(412, detail={"code": "stale_profile_revision"})
        configuration, version = await self.store.refresh(
            configuration,
            previous,
            profile,
            current_ref,
            available,
            if_match,
        )
        return await self.handoff(configuration, version, product_id, project_id, idempotency_key)

    async def save(self, product_id, project_id, service_id, settings, idempotency_key, if_none_match, if_match):
        if self.actor.account_type != "human":
            raise HTTPException(404, detail={"code": "not_found"})
        if if_none_match == "*":
            profile = await self.profile(product_id, project_id)
            relationship, profile_ref, available = await self.profile_inputs(profile, product_id, project_id, service_id)
            choices = {key: value for key, value in settings.items() if key != "profile_ref"}
            replay = await self.store.replay_create(product_id, project_id, service_id, idempotency_key, settings)
            if replay is not None:
                configuration, version = await self.current(product_id, project_id, service_id)
                if configuration.configuration_id != replay[0].configuration_id:
                    raise HTTPException(409, detail={"code": "idempotency_conflict"})
                await self.authorize_sources(replay[1], project_id)
                if service_id == "devops" and configuration.handoff_state != "linked" and version.revision == replay[1].revision:
                    return await self.handoff(configuration, version, product_id, project_id, idempotency_key)
                return view(*replay)
            if "profile_ref" in settings and settings["profile_ref"] != profile_ref:
                raise HTTPException(422, detail={"code": "invalid_profile_ref"})
            if service_id == "devops":
                await self.authorize_settings(settings, project_id)
            configuration, version = await self.store.create(
                product_id,
                project_id,
                service_id,
                relationship.relationship_revision,
                profile,
                profile_ref,
                available,
                choices,
                idempotency_key,
                request_settings=settings,
            )
        else:
            configuration, previous = await self.current(product_id, project_id, service_id)
            pinned_revision = int(previous.settings["profile_ref"]["record_revision"])
            profile = await _product_call(
                product_routes.get_revision(
                    product_id,
                    project_id,
                    pinned_revision,
                    Response(),
                    self.db,
                    self.actor,
                )
            )
            _, pinned_ref, available = await self.profile_inputs(profile, product_id, project_id, service_id)
            if pinned_ref != previous.settings["profile_ref"]:
                raise HTTPException(409, detail={"code": "refresh_required"})
            if service_id == "devops":
                await self.authorize_settings(settings, project_id)
            configuration, version = await self.store.edit(
                configuration,
                previous,
                profile,
                available,
                settings,
                if_match,
            )
        return await self.handoff(configuration, version, product_id, project_id, idempotency_key)


def backend(
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
    x_l5_delegation_id: str | None = Header(None, alias="X-L5-Delegation-ID"),
):
    return GatewayConfigurationBackend(db, actor, delegation_id=x_l5_delegation_id)


router = create_router(backend)
