"""Owner-authorized GitLab registration with durable, non-replayed native writes."""

import json
import os
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Header, HTTPException
from l5_services.api.configuration import view
from l5_services.devops import gitlab_provider as native_gitlab
from l5_services.devops.code_risk import effective_depth
from l5_services.models.setup import BindingOperation, SetupIntent
from l5_services.run_input import RecordRef
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from src.internal.l5_devops_policy import space_arn
from src.l5_backend_devops import DevopsService
from src.l5_devops_reads import gitlab_source, pages, unavailable
from src.products.gitlab_snapshots import blob_bytes
from src.shared.config import get_settings


class GitlabSetup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    configuration_revision: int = Field(ge=1)
    credential_revision: int = Field(ge=1)
    repository_ref: RecordRef
    automatic_review: Literal[False] = False
    verification_testing: bool = True
    review_depth: Literal["static-analysis", "verification-testing"] = "verification-testing"
    acknowledge_credential_export: Literal[True]


class InspectChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    configuration_revision: int = Field(ge=1)
    repository_ref: RecordRef
    change_number: int = Field(ge=1, le=2147483647)


async def inspect_change(backend, product_id, project_id, binding_id, body):
    service = DevopsService(backend)
    configuration, version = await service.current(product_id, project_id)
    if body.configuration_revision != version.revision:
        raise unavailable("stale_revision", "Refresh the current setup before selecting a merge request.")
    await service.binding(configuration, version, binding_id)
    reference = body.repository_ref.model_dump()
    async with gitlab_source(backend, product_id, project_id, reference) as (project, read, _, _):
        mr = await read(f"merge_requests/{body.change_number}")
        diff = mr.get("diff_refs") or {}
        if (
            mr.get("iid") != body.change_number
            or mr.get("state") != "opened"
            or mr.get("source_project_id") != project["id"]
            or mr.get("target_project_id") != project["id"]
            or mr.get("sha") != reference["record_revision"]
            or diff.get("head_sha") != reference["record_revision"]
            or not re.fullmatch(r"[a-f0-9]{40}", str(diff.get("base_sha", "")))
            or not mr.get("target_branch")
            or not isinstance(mr["target_branch"], str)
            or mr.get("web_url") != project["web_url"] + f"/-/merge_requests/{body.change_number}"
        ):
            raise unavailable(
                "code_review_candidate_not_selected",
                "Select this open merge request's candidate commit in the Product repository, then refresh setup.",
            )
        base = await read("repository/commits/" + diff["base_sha"])
        target = await read("repository/branches/" + quote(mr["target_branch"], safe=""))
        target_revision = (target.get("commit") or {}).get("id")
        if base.get("id") != diff["base_sha"] or not re.fullmatch(r"[a-f0-9]{40}", str(target_revision)):
            raise unavailable("code_review_target_unverified", "The target branch could not be verified.")
        policy = await read("repository/files/.aws-code-review.yaml", params={"ref": target_revision})
        if policy.get("file_path") != ".aws-code-review.yaml" or policy.get("commit_id") != target_revision:
            raise unavailable("code_review_depth_policy_unverified", "Set the review policy on the target branch.")
        raw, _ = blob_bytes(policy, limit=65536, digest_field="blob_id")
        try:
            depth = effective_depth(raw, target_branch=mr["target_branch"])
        except ValueError as error:
            raise unavailable(str(error), "Set a supported review depth in the target branch's .aws-code-review.yaml.") from None
        after = await read(f"merge_requests/{body.change_number}")
        after_target = await read("repository/branches/" + quote(mr["target_branch"], safe=""))
        if any(
            after.get(key) != mr.get(key)
            for key in ("iid", "sha", "state", "diff_refs", "source_project_id", "target_project_id", "target_branch", "source_branch", "web_url")
        ) or ((after_target.get("commit") or {}).get("id") != target_revision):
            raise unavailable("code_review_change_changed", "The merge request or target branch changed during verification. Check it again.")
        return {
            "repository_ref": reference,
            "base_revision": diff["base_sha"],
            "head_revision": diff["head_sha"],
            "change_number": body.change_number,
            "source_branch": mr.get("source_branch"),
            "target_branch": mr["target_branch"],
            "reference_url": mr["web_url"],
            "review_depth": depth["effective_depth"],
            "target_revision": target_revision,
        }


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def setup_policy(binding, spec, expires_at, *, write):
    identity = binding.provider_identity
    prefix = f"arn:aws:aidevops:{identity['region']}:{identity['account_id']}"
    condition = {
        "StringEquals": {"aws:RequestedRegion": identity["region"]},
        "DateLessThan": {"aws:CurrentTime": expires_at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")},
    }
    statements = [
        {"Effect": "Allow", "Action": "aidevops:ListServices", "Resource": "*", "Condition": condition},
        # Each read action uses its AWS-defined resource type. Grouping these
        # exact typed ARNs saves duplicate conditions within STS's 2048 limit;
        # no read or write action receives a new wildcard resource.
        {
            "Effect": "Allow",
            "Action": ["aidevops:GetService", "aidevops:ListAssociations", "aidevops:GetAssociation"],
            "Resource": [prefix + ":service/*", space_arn(binding), space_arn(binding) + "/association/*"],
            "Condition": condition,
        },
    ]
    if write:
        tagging = {
            **condition,
            "StringEquals": {
                **condition["StringEquals"],
                "aws:RequestTag/adp-provider-purpose": "devops-code-risk",
                "aws:RequestTag/adp-provider-fingerprint": spec["fingerprint"],
            },
            "ForAllValues:StringEquals": {"aws:TagKeys": ["adp-provider-purpose", "adp-provider-fingerprint"]},
        }
        statements.extend(
            [
                {"Effect": "Allow", "Action": "aidevops:RegisterService", "Resource": "*", "Condition": tagging},
                {"Effect": "Allow", "Action": "aidevops:TagResource", "Resource": prefix + ":service/*", "Condition": tagging},
                {"Effect": "Allow", "Action": "aidevops:AssociateService", "Resource": space_arn(binding), "Condition": condition},
            ]
        )
    return json.dumps({"Version": "2012-10-17", "Statement": statements}, separators=(",", ":"))


async def endpoint_metadata(canonical):
    environment = os.environ.get("L5_DEPLOYMENT_ENV")
    if environment not in {"dev", "test", "prod"}:
        raise unavailable("devops_gitlab_endpoint_unconfigured", "Install the managed GitLab integration endpoint.")
    name = f"/adp/{environment}/gitlab/integration-endpoint"
    client = boto3.client("ssm", region_name=get_settings().aws_region, config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 0}))
    try:
        response = await run_in_threadpool(client.get_parameter, Name=name)
        parameter = response.get("Parameter") or {}
        metadata = json.loads(parameter.get("Value", "{}"))
        if (
            parameter.get("Name") != name
            or metadata.get("version") != 1
            or metadata.get("canonical_url") != canonical
            or metadata.get("origin_path") != "/gitlab"
            or not metadata.get("distribution_id")
            or not metadata.get("origin_id")
        ):
            raise ValueError()
        native_gitlab.target_url(metadata["endpoint_url"])
        return metadata
    except (ClientError, BotoCoreError, ValueError, KeyError):
        raise unavailable("devops_gitlab_endpoint_unverified", "Verify the managed integration endpoint deployment metadata.") from None


async def credential_selection(backend, product_id, reference, credential_revision, project, connection):
    # Import lazily: this API consumes the dedicated credential lifecycle owned
    # by the managed GitLab connector, never the owner's OAuth/developer token.
    from src.gitlab.integration_credentials import selected_credential

    row, secret = await selected_credential(backend.db, backend.actor, product_id, int(reference["record_id"]))
    if (
        row.revision != credential_revision
        or row.repository != project["path_with_namespace"]
        or secret.get("instance") != connection.instance_url
        or secret.get("project_id") != project["id"]
        or secret.get("user_id") != row.agent_user_id
    ):
        raise unavailable("devops_gitlab_credential_changed", "Refresh the dedicated repository credential selection.")
    metadata = await endpoint_metadata(connection.instance_url)
    endpoint = native_gitlab.target_url(metadata["endpoint_url"])
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        observed = []
        for url in (connection.instance_url, endpoint):
            response = await client.get(url + f"/api/v4/projects/{project['id']}", headers={"PRIVATE-TOKEN": secret["token"]})
            if response.status_code != 200 or len(response.content) > 1024 * 1024:
                raise unavailable(
                    "devops_gitlab_credential_read_denied", "The dedicated credential cannot read the exact repository at both endpoints."
                )
            observed.append(response.json())
    fields = ("id", "path_with_namespace", "web_url", "http_url_to_repo", "namespace")
    if any(any(observed_project.get(field) != project.get(field) for field in fields) for observed_project in observed):
        raise unavailable("devops_gitlab_endpoint_identity_unverified", "The native endpoint does not resolve to the Product repository.")
    configuration = native_gitlab.repository_configuration(
        reference, project, connection.instance_url, native_endpoint=endpoint, native_project=observed[1]
    )
    identifier = digest([backend.actor.org_id, product_id, project["id"], "aws_devops_code_review", row.revision, row.agent_user_id])
    return configuration, endpoint, identifier, secret["token"]


async def claim(db, operation, before, after, receipt):
    result = await db.execute(
        update(BindingOperation)
        .where(
            BindingOperation.tenant_id == operation.tenant_id,
            BindingOperation.operation_id == operation.operation_id,
            BindingOperation.state == before,
            BindingOperation.revision == operation.revision,
        )
        .values(state=after, revision=operation.revision + 1, creation_receipt=receipt)
    )
    if result.rowcount != 1:
        await db.rollback()
        raise unavailable("devops_gitlab_setup_pending", "Another request is reconciling this setup operation.")
    await db.commit()
    await db.refresh(operation)


async def read_registration(native, spec, service_id):
    result = await run_in_threadpool(native.get_service, serviceId=service_id)
    service = result.get("service") or {}
    tags = result.get("tags") or {}
    if (
        service.get("serviceId") != service_id
        or not native_gitlab.service_matches(service, spec)
        or tags.get("adp-provider-fingerprint") != spec["fingerprint"]
        or tags.get("adp-provider-purpose") != "devops-code-risk"
    ):
        raise unavailable("devops_gitlab_registration_readback_mismatch", "Native registration ownership or identity changed.")
    return service


def safe_result(operation):
    return {
        "operation_id": operation.operation_id,
        "state": operation.state,
        "revision": operation.revision,
        "gaps": operation.gaps,
        "selection": operation.readback_ref,
        "native": operation.creation_receipt or {},
    }


async def verified_setup(backend, product_id, project_id, binding, selected, repository, connection, native):
    """Bind admission to the owner-created repository connection, not saved IDs.

    Candidate commits can advance without registering the repository again. The
    original identity, binding generation, switches and native fingerprint must
    still match; a copied project ID/path at another GitLab host is insufficient.
    """
    metadata = await endpoint_metadata(connection.instance_url)
    origin = native_gitlab.target_url(metadata["endpoint_url"])
    if native_gitlab.target_url(selected.native_endpoint) != origin:
        raise unavailable("code_review_endpoint_unverified", "The saved review endpoint is not this Product's managed GitLab endpoint.")
    scope = {"tenant_id": backend.actor.org_id, "product_id": product_id, "project_id": project_id, "binding_id": binding.binding_id}
    reference = selected.repository_ref.model_dump()
    rows = (
        await backend.db.execute(
            select(SetupIntent, BindingOperation)
            .join(
                BindingOperation, (BindingOperation.tenant_id == SetupIntent.tenant_id) & (BindingOperation.operation_id == SetupIntent.operation_id)
            )
            .where(
                SetupIntent.tenant_id == backend.actor.org_id,
                SetupIntent.product_id == product_id,
                SetupIntent.project_id == project_id,
                SetupIntent.actor_id == backend.actor.user_id,
                SetupIntent.service_id == "devops",
                SetupIntent.configuration_id == binding.configuration_id,
                BindingOperation.binding_id == binding.binding_id,
                BindingOperation.action == "connect_gitlab_code_review",
                BindingOperation.state == "succeeded",
            )
            .limit(101)
        )
    ).all()
    if len(rows) > 100:
        raise unavailable("code_review_setup_unverified", "The exact original repository setup receipt could not be selected.")
    matches = []
    for intent, operation in rows:
        receipt = operation.creation_receipt or {}
        if (receipt.get("service_id"), receipt.get("association_id")) == (selected.registration_id, selected.association_id):
            matches.append((intent, operation))
    if len(matches) != 1:
        raise unavailable("code_review_setup_unverified", "Connect this repository through the current Product owner's recorded setup.")
    intent, operation = matches[0]
    request = intent.request or {}
    spec = (intent.authorization or {}).get("spec") or {}
    original_ref = request.get("repository_ref") or {}
    expected_repository = {
        "projectId": str(repository["id"]),
        "projectPath": repository["path_with_namespace"],
        "instanceIdentifier": origin.removeprefix("https://"),
    }
    try:
        expected_spec = native_gitlab.registration_spec(scope, expected_repository, origin, spec.get("credential_id"))
        body = GitlabSetup.model_validate({key: value for key, value in request.items() if key not in {"action", "binding_id"}})
    except ValueError:
        raise unavailable("code_review_setup_unverified", "The original repository setup receipt is invalid.") from None
    expected_selection = {
        "repository_ref": original_ref,
        "provider": "gitlab",
        "registration_id": selected.registration_id,
        "association_id": selected.association_id,
        "native_endpoint": origin,
        "automatic_review": False,
        "verification_testing": body.verification_testing,
        "review_depth": body.review_depth,
    }
    if (
        intent.binding_generation != binding.generation
        or intent.scope != binding.scope
        or (intent.authorization or {}).get("purpose") != "devops_gitlab_code_review"
        or intent.intent_hash != digest(request)
        or request.get("action") != "connect_gitlab_code_review"
        or request.get("binding_id") != binding.binding_id
        or spec != expected_spec
        or intent.operation_id != str(uuid5(NAMESPACE_URL, "adp:devops:gitlab:" + expected_spec["fingerprint"]))
        or any(original_ref.get(key) != reference.get(key) for key in ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id"))
        or operation.readback_ref != expected_selection
        or selected.automatic_review is not False
        or selected.verification_testing != body.verification_testing
    ):
        raise unavailable("code_review_setup_unverified", "The saved repository selection differs from its original scoped setup receipt.")
    await read_registration(native, spec, selected.registration_id)
    return {
        "operation_id": intent.operation_id,
        "fingerprint": spec["fingerprint"],
        "binding_id": binding.binding_id,
        "binding_generation": binding.generation,
        "native_space_id": binding.native_resource_ref["record_id"],
        "registration_id": selected.registration_id,
        "association_id": selected.association_id,
        "repository": expected_repository,
        "endpoint": origin,
        "distribution_id": metadata["distribution_id"],
    }


async def journal(backend, configuration, version, binding, body, key, spec):
    db = backend.db
    request = {"action": "connect_gitlab_code_review", "binding_id": binding.binding_id, **body.model_dump()}
    # The same scope+credential+repository gets the same identity even if a
    # concurrent caller invents another idempotency key.
    operation_id = str(uuid5(NAMESPACE_URL, "adp:devops:gitlab:" + spec["fingerprint"]))
    intent = await db.get(SetupIntent, (configuration.tenant_id, operation_id), populate_existing=True)
    existing_key = await db.scalar(
        select(SetupIntent).where(
            SetupIntent.tenant_id == configuration.tenant_id,
            SetupIntent.product_id == configuration.product_id,
            SetupIntent.project_id == configuration.project_id,
            SetupIntent.service_id == "devops",
            SetupIntent.actor_id == backend.actor.user_id,
            SetupIntent.idempotency_key == key,
        )
    )
    if existing_key is not None and existing_key.operation_id != operation_id:
        raise unavailable("idempotency_conflict", "This key belongs to a different setup operation.")
    if intent is None:
        intent = SetupIntent(
            tenant_id=configuration.tenant_id,
            operation_id=operation_id,
            product_id=configuration.product_id,
            project_id=configuration.project_id,
            service_id="devops",
            actor_id=backend.actor.user_id,
            idempotency_key=key,
            configuration_id=configuration.configuration_id,
            scope=view(configuration, version)["scope"],
            request=request,
            binding_generation=binding.generation,
            authorization={"purpose": "devops_gitlab_code_review", "configuration_hash": version.hash, "spec": spec},
            intent_hash=digest(request),
        )
        operation = BindingOperation(
            tenant_id=intent.tenant_id,
            operation_id=operation_id,
            binding_id=binding.binding_id,
            action="connect_gitlab_code_review",
            state="pending",
            revision=1,
            gaps=[],
            attempts=0,
            reconcile_checks=0,
            creation_receipt={},
        )
        db.add(intent)
        try:
            await db.flush()
            db.add(operation)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise unavailable(
                "devops_gitlab_setup_pending", "The same native setup was admitted concurrently; read its recorded operation."
            ) from None
    else:
        if (
            intent.intent_hash != digest(request)
            or intent.actor_id != backend.actor.user_id
            or intent.binding_generation != binding.generation
            or intent.authorization.get("spec") != spec
            or intent.authorization.get("configuration_hash") != version.hash
        ):
            raise unavailable("devops_gitlab_setup_selection_changed", "Reconcile the original recorded setup before selecting another one.")
        operation = await db.get(BindingOperation, (intent.tenant_id, operation_id), populate_existing=True)
        if operation is None:
            raise unavailable("devops_gitlab_setup_journal_incomplete", "Restore the original operation journal before continuing.")
    return operation


async def native_steps(db, operation, native, spec, token, space_id, body, *, reconcile_only=False):
    receipt = dict(operation.creation_receipt or {})
    if operation.state == "pending":
        existing = await run_in_threadpool(pages, native.list_services, "services", filterServiceType="gitlab", maxResults=100)
        if any(item.get("name") == spec["name"] for item in existing):
            raise unavailable("devops_gitlab_registration_ownership_unknown", "An unjournaled native registration already uses this identity.")
        if reconcile_only:
            return safe_result(operation)
        receipt["registration_submitted_at"] = datetime.now(UTC).isoformat()
        await claim(db, operation, "pending", "registering", receipt)
        # Both native calls lack clientToken. The committed registering state
        # is a permanent no-replay fence if the response is lost.
        accepted = await run_in_threadpool(native_gitlab.register, native, spec, token=token)
        receipt["service_id"] = accepted["service_id"]
        await claim(db, operation, "registering", "registered", receipt)
    elif operation.state == "registering":
        candidates = await run_in_threadpool(pages, native.list_services, "services", filterServiceType="gitlab", maxResults=100)
        candidates = [item for item in candidates if native_gitlab.service_matches(item, spec)]
        if len(candidates) != 1:
            raise unavailable("devops_gitlab_registration_outcome_unknown", "Keep the original operation; registration cannot be replayed.")
        await read_registration(native, spec, candidates[0]["serviceId"])
        receipt["service_id"] = candidates[0]["serviceId"]
        await claim(db, operation, "registering", "registered", receipt)
    service_id = receipt.get("service_id")
    if not service_id:
        raise unavailable("devops_gitlab_setup_journal_incomplete", "The original native service receipt is missing.")
    await read_registration(native, spec, service_id)
    if operation.state == "registered":
        existing = await run_in_threadpool(
            pages, native.list_associations, "associations", agentSpaceId=space_id, filterServiceTypes=["gitlab"], maxResults=100
        )
        if any(item.get("serviceId") == service_id or item.get("configuration") == {"gitlab": spec["repository"]} for item in existing):
            raise unavailable(
                "devops_gitlab_association_ownership_unknown", "Reconcile the existing native repository association before creating one."
            )
        if reconcile_only:
            return safe_result(operation)
        receipt["association_submitted_at"] = datetime.now(UTC).isoformat()
        await claim(db, operation, "registered", "associating", receipt)
        receipt["association_id"] = await run_in_threadpool(
            native_gitlab.associate,
            native,
            space_id,
            service_id,
            spec["repository"],
            automatic_review=False,
            verification_testing=body.verification_testing,
        )
        await claim(db, operation, "associating", "associated", receipt)
    elif operation.state == "associating":
        candidates = await run_in_threadpool(
            pages, native.list_associations, "associations", agentSpaceId=space_id, filterServiceTypes=["gitlab"], maxResults=100
        )
        candidates = [
            item for item in candidates if item.get("serviceId") == service_id and item.get("configuration") == {"gitlab": spec["repository"]}
        ]
        if len(candidates) != 1:
            raise unavailable("devops_gitlab_association_outcome_unknown", "Keep the original operation; association cannot be replayed.")
        receipt["association_id"] = candidates[0]["associationId"]
        await claim(db, operation, "associating", "associated", receipt)
    association_id = receipt.get("association_id")
    if not association_id:
        raise unavailable("devops_gitlab_setup_journal_incomplete", "The original native association receipt is missing.")
    await run_in_threadpool(
        native_gitlab.read_association,
        native,
        space_id,
        service_id,
        association_id,
        spec["repository"],
        automatic_review=False,
        verification_testing=body.verification_testing,
    )
    operation.readback_ref = {
        "repository_ref": body.repository_ref.model_dump(),
        "provider": "gitlab",
        "registration_id": service_id,
        "association_id": association_id,
        "native_endpoint": spec["target_url"],
        "automatic_review": False,
        "verification_testing": body.verification_testing,
        "review_depth": body.review_depth,
    }
    operation.state, operation.gaps = "succeeded", []
    operation.revision += 1
    await db.commit()
    return safe_result(operation)


async def operate(backend, product_id, project_id, binding_id, body, key, *, reconcile_only=False):
    if not key or not 16 <= len(key) <= 128:
        raise HTTPException(422, detail={"code": "idempotency_key_required"})
    if body.review_depth == "verification-testing" and not body.verification_testing:
        raise HTTPException(422, detail={"code": "code_review_verification_disabled"})
    service = DevopsService(backend)
    configuration, version = await service.current(product_id, project_id)
    binding = await service.binding(configuration, version, binding_id)
    scope = {"tenant_id": configuration.tenant_id, "product_id": product_id, "project_id": project_id, "binding_id": binding_id}
    if reconcile_only:
        # Reconciliation needs the retained non-secret identity and current AWS
        # owner connection, never the original PAT (AWS can rotate that PAT).
        intent = await backend.db.scalar(
            select(SetupIntent).where(
                SetupIntent.tenant_id == configuration.tenant_id,
                SetupIntent.product_id == product_id,
                SetupIntent.project_id == project_id,
                SetupIntent.service_id == "devops",
                SetupIntent.actor_id == backend.actor.user_id,
                SetupIntent.idempotency_key == key,
            )
        )
        request = {"action": "connect_gitlab_code_review", "binding_id": binding_id, **body.model_dump()}
        if (
            intent is None
            or intent.request != request
            or intent.intent_hash != digest(request)
            or intent.binding_generation != binding.generation
            or intent.scope != view(configuration, version)["scope"]
            or intent.authorization.get("purpose") != "devops_gitlab_code_review"
        ):
            raise unavailable("devops_gitlab_setup_selection_changed", "Select the original setup journal under its current Product owner.")
        spec = intent.authorization.get("spec") or {}
        if spec.get("scope") != scope:
            raise unavailable("devops_gitlab_setup_selection_changed", "The retained setup belongs to a different binding.")
        operation = await backend.db.get(BindingOperation, (configuration.tenant_id, intent.operation_id), populate_existing=True)
        if operation is None or operation.binding_id != binding_id or operation.action != "connect_gitlab_code_review":
            raise unavailable("devops_gitlab_setup_journal_incomplete", "Restore the original setup operation journal.")
        token = None
    else:
        require_setup_write(backend.actor, version, body)
        reference = body.repository_ref.model_dump()
        async with gitlab_source(backend, product_id, project_id, reference) as (project, _, _, connection):
            repository, endpoint, credential_id, token = await credential_selection(
                backend, product_id, reference, body.credential_revision, project, connection
            )
        spec = native_gitlab.registration_spec(scope, repository, endpoint, credential_id)
        operation = await journal(backend, configuration, version, binding, body, key, spec)
    provider = await service.selected_provider(
        binding,
        action_id=operation.operation_id,
        session_policy=setup_policy(binding, spec, datetime.now(UTC) + timedelta(minutes=5), write=not reconcile_only),
    )
    if not reconcile_only:
        _, latest = await service.current(product_id, project_id)
        require_setup_write(backend.actor, latest, body)
        if latest.hash != version.hash:
            raise unavailable("stale_revision", "The setup changed during provider verification.")
    try:
        return await native_steps(
            backend.db,
            operation,
            service.native(provider),
            spec,
            token,
            binding.native_resource_ref["record_id"],
            body,
            reconcile_only=reconcile_only,
        )
    except (ClientError, BotoCoreError, ValueError) as error:
        code = error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else type(error).__name__
        operation.gaps = [{"code": "devops_gitlab_native_setup_unconfirmed", "provider_code": code}]
        await backend.db.commit()
        # Never echo a provider exception/request: registration included a token.
        raise HTTPException(
            409,
            detail={
                "code": "devops_gitlab_native_setup_unconfirmed",
                "provider_code": code,
                "operation_id": operation.operation_id,
                "state": operation.state,
                **(
                    {
                        "action": "aidevops:" + error.operation_name,
                        "request_id": error.response.get("ResponseMetadata", {}).get("RequestId"),
                        "role_arn": binding.provider_identity["role_arn"],
                        "account_id": binding.provider_identity["account_id"],
                    }
                    if isinstance(error, ClientError)
                    else {}
                ),
            },
        ) from None


def require_setup_write(actor, version, body):
    from l5_services.devops.trigger_policy import require_new_work

    # This direct, explicit Product-owner setup action is its own bounded
    # consent (like Product-owned alarm creation); it cannot grant run authority.
    # Delegated Tasks need their own typed setup consent before using this route.
    if actor.account_type != "human" or actor.auth_source != "jwt" or actor.token_use != "access":
        raise HTTPException(404, detail={"code": "not_found"})
    if version.settings.get("enabled") is not True:
        raise unavailable("configuration_disabled", "Enable the existing shared AWS setup before connecting a review repository.")
    if body.configuration_revision != version.revision:
        raise unavailable("stale_revision", "Refresh the current setup before connecting a repository.")
    selected = (version.settings.get("devops") or {}).get("trigger_policies") or []
    require_new_work(version.settings, {})
    for trigger in selected:
        if trigger.get("capability") == "release_readiness":
            require_new_work(version.settings, trigger)


def create_router(backend_dependency):
    router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/devops/bindings/{binding_id}/code-review/gitlab")

    @router.post("")
    async def connect(
        product_id: str,
        project_id: str,
        binding_id: str,
        body: GitlabSetup,
        key: str = Header(alias="Idempotency-Key"),
        backend=Depends(backend_dependency),
    ):
        return await operate(backend, product_id, project_id, binding_id, body, key)

    @router.get("")
    async def operations(product_id: str, project_id: str, binding_id: str, backend=Depends(backend_dependency)):
        service = DevopsService(backend)
        configuration, version = await service.current(product_id, project_id)
        await service.binding(configuration, version, binding_id)
        rows = (
            await backend.db.execute(
                select(SetupIntent, BindingOperation)
                .join(
                    BindingOperation,
                    (BindingOperation.tenant_id == SetupIntent.tenant_id) & (BindingOperation.operation_id == SetupIntent.operation_id),
                )
                .where(
                    SetupIntent.tenant_id == backend.actor.org_id,
                    SetupIntent.product_id == product_id,
                    SetupIntent.project_id == project_id,
                    SetupIntent.actor_id == backend.actor.user_id,
                    SetupIntent.service_id == "devops",
                    BindingOperation.binding_id == binding_id,
                    BindingOperation.action == "connect_gitlab_code_review",
                )
                .limit(100)
            )
        ).all()
        return {
            "items": [
                {
                    **safe_result(operation),
                    "request": {key: value for key, value in intent.request.items() if key not in {"action", "binding_id"}},
                    "idempotency_key": intent.idempotency_key,
                }
                for intent, operation in rows
            ]
        }

    @router.post("/reconcile")
    async def reconcile(
        product_id: str,
        project_id: str,
        binding_id: str,
        body: GitlabSetup,
        key: str = Header(alias="Idempotency-Key"),
        backend=Depends(backend_dependency),
    ):
        return await operate(backend, product_id, project_id, binding_id, body, key, reconcile_only=True)

    @router.post("/inspect")
    async def inspect(product_id: str, project_id: str, binding_id: str, body: InspectChange, backend=Depends(backend_dependency)):
        return await inspect_change(backend, product_id, project_id, binding_id, body)

    @router.get("/{operation_id}")
    async def status(product_id: str, project_id: str, binding_id: str, operation_id: str, backend=Depends(backend_dependency)):
        service = DevopsService(backend)
        configuration, version = await service.current(product_id, project_id)
        await service.binding(configuration, version, binding_id)
        intent = await backend.db.get(SetupIntent, (backend.actor.org_id, operation_id))
        operation = await backend.db.get(BindingOperation, (backend.actor.org_id, operation_id))
        if (
            intent is None
            or operation is None
            or intent.actor_id != backend.actor.user_id
            or intent.product_id != product_id
            or intent.project_id != project_id
            or operation.binding_id != binding_id
            or operation.action != "connect_gitlab_code_review"
        ):
            raise HTTPException(404)
        return safe_result(operation)

    return router
