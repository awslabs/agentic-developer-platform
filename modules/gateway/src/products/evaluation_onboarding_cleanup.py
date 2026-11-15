"""Retire owned onboarding test data while retaining its audit and shared sources.

Proposals and source associations are local Profile data. Cleanup
unlinks those associations and archives only the newly created evaluation
Product/Project; it never calls the document provider or deletes credentials.
The caller has already verified the original create receipt and fixture actors.
"""

import hashlib
import json

from sqlalchemy import or_, select

from src.products.configuration import ProjectConfiguration
from src.products.models import (
    ProductChange,
    ProductOnboardingSession,
    ProductOperation,
    ProductProjectBinding,
    ProductSourceBinding,
    ProjectRun,
)
from src.shared.models.base import new_uuid, utcnow

FINANCIAL_CASES = (
    "financial_browser",
    "financial_cli",
    "financial_stale",
    "financial_expired",
    "financial_revoked",
    "financial_invalid_period",
    "financial_resume",
)
CATALOG_CASES = ("catalog_primary", "catalog_secondary")
SOURCE_CASES = ("source_reuse", "source_status", "source_recovery")
GUIDANCE_CASES = ("guidance_effects", "guidance_resume")
HANDOFF_CASES = ("connection_handoff", "repository_recovery", "repository_cleanup")
OPERATIONS = {"createProduct", "createBinding", "unlinkBinding", "startOnboarding", "updateStep", "guideOnboarding"}


async def retire_onboarding_product(db, manifest, create, product, project, require, *, case, validate_financial_expiry=False):
    tenant_id, actor_id = manifest["tenant_id"], manifest["actor_id"]
    require(case in (*FINANCIAL_CASES, *SOURCE_CASES, *GUIDANCE_CASES, *HANDOFF_CASES, *CATALOG_CASES), "Unsupported onboarding fixture")
    catalog_case = case in CATALOG_CASES
    source_case, effects_case = case in (*SOURCE_CASES, *CATALOG_CASES), case == "guidance_effects"
    handoff_case = case in HANDOFF_CASES
    repository_case = case in ("repository_recovery", "repository_cleanup")
    adoption_case = case == "repository_cleanup"
    bindings = (
        await db.scalars(
            select(ProductProjectBinding)
            .where(
                ProductProjectBinding.tenant_id == tenant_id,
                or_(ProductProjectBinding.product_id == product.id, ProductProjectBinding.project_id == project.id),
            )
            .with_for_update()
        )
    ).all()
    require(
        len(bindings) == 1
        and bindings[0].product_id == product.id
        and bindings[0].project_id == project.id
        and bindings[0].provenance == {"actor_id": actor_id, "source": "direct_input"},
        "Onboarding fixture Project is shared or rebound",
    )
    operations = (
        await db.scalars(
            select(ProductOperation)
            .where(
                ProductOperation.tenant_id == tenant_id,
                or_(ProductOperation.product_id == product.id, ProductOperation.project_id == project.id),
            )
            .with_for_update()
        )
    ).all()

    def owned_operation(op):
        # Verification is a read-only provider operation. Its pending/running
        # attempts are fenced by the normal unlink helper after all ownership
        # checks. Model calls must have completed; unknown outcomes stay blocked.
        verification = source_case and op.operation == "verifyBinding"
        finished_model = effects_case and op.operation == "guideOnboarding" and op.state == "failed"
        handoff = handoff_case and op.operation == "startHandoff"
        preview = repository_case and op.operation == "repositoryPreview"
        adoption = adoption_case and op.operation == "updateProduct"
        expiry = case == "financial_expired" and op.operation == "expireFixtureProposal"
        return (
            op.product_id == product.id
            and op.project_id == project.id
            and op.actor_id == actor_id
            and (
                op.operation in OPERATIONS
                or verification
                or handoff
                or preview
                or adoption
                or expiry
                or catalog_case
                and op.operation in {"updateProject", "updateProduct"}
            )
            and (
                op.state == "succeeded"
                or finished_model
                or verification
                and op.state in ("pending", "running", "failed", "cancelled")
                or handoff
                and op.state == "cancelled"
                or preview
                and op.state == "pending"
            )
            and (op.provider_operation_id is None or handoff or preview)
            and (verification or op.lease_owner is None and op.lease_until is None)
            and isinstance(op.request, dict)
            and (isinstance(op.receipt, dict) or (verification or preview or handoff and op.state == "cancelled") and op.receipt is None)
        )

    require(all(owned_operation(op) for op in operations), "Onboarding fixture has an unowned, unfinished or external operation")
    require(
        [op.id for op in operations if op.operation == "createProduct"] == [create.id], "Onboarding fixture has more than its original create receipt"
    )
    sessions = (
        await db.scalars(
            select(ProductOnboardingSession)
            .where(
                ProductOnboardingSession.tenant_id == tenant_id,
                or_(ProductOnboardingSession.product_id == product.id, ProductOnboardingSession.project_id == project.id),
            )
            .with_for_update()
        )
    ).all()
    require(
        len(sessions) <= 1
        and all(
            session.product_id == product.id
            and session.project_id == project.id
            and session.actor_user_id == actor_id
            and session.state in ("open", "cancelled")
            for session in sessions
        ),
        "Onboarding fixture has an unowned or external session",
    )
    session_ids = {session.id for session in sessions}
    starting_points = [op for op in operations if op.operation == "updateProduct"]
    require(len(starting_points) <= (2 if catalog_case else 1 if adoption_case else 0), "Onboarding fixture has unrelated Product edits")
    for operation in starting_points:
        if catalog_case:
            from src.products.evaluation_catalog_cleanup import validate_team_edit

            validate_team_edit(operation, create, product, project, case, require)
            continue
        require(
            operation.request
            == {"product_id": product.id, "project_id": project.id, "expected_revision": 1, "patch": {"starting_point": "running_product"}}
            and operation.request_hash == hashlib.sha256(json.dumps(operation.request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            and operation.session_id is None
            and operation.binding_id is None
            and operation.receipt.get("revision") == 2,
            "Adoption fixture changed more than its recorded starting point",
        )
    for operation in operations:
        if operation.operation == "expireFixtureProposal":
            from src.products.evaluation_proposal_expiry import validate_expiry_receipt

            validate_expiry_receipt(operation, manifest, product, project, sessions, require)
        if operation.operation not in ("startOnboarding", "updateStep", "guideOnboarding", "startHandoff", "repositoryPreview"):
            continue
        require(operation.session_id in session_ids and operation.binding_id is None, "Onboarding operation belongs to another session")
        body = operation.request
        if repository_case and operation.operation in ("repositoryPreview", "startHandoff"):
            validate_repository_operation(operation, operations, product, project, session_ids, require, manifest)
            continue
        if operation.operation == "startHandoff":
            from src.product_onboarding.handoffs import HandoffRequest, handoff_view

            original = {key: body.get(key) for key in ("product_id", "project_id", "session_id", "request")}
            require(
                handoff_case
                and original
                == {
                    "product_id": product.id,
                    "project_id": project.id,
                    "session_id": operation.session_id,
                    "request": HandoffRequest(target="oauth_connection", action="connect", provider="github").model_dump(),
                }
                and operation.request_hash == hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                and (
                    operation.state == "cancelled"
                    and operation.provider_operation_id is None
                    or operation.state == "succeeded"
                    and handoff_view(operation, product.revision).get("peer_receipt", {}).get("status") == "succeeded"
                ),
                "Connection fixture has an unverified or unrelated handoff",
            )
            continue
        if operation.operation == "guideOnboarding":
            require(
                not source_case and set(body) == {"mode", "revision"} and body["mode"] == ("model" if effects_case else "financial"),
                "Onboarding fixture has an unrelated guidance operation",
            )
            continue
        require(
            body.get("product_id") == product.id
            and body.get("project_id") == project.id
            and operation.request_hash == hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "Onboarding operation differs from its original scoped request",
        )
        intent = body.get("request")
        if operation.operation == "startOnboarding":
            require(intent == {"mode": "direct", "selected_binding_ids": []}, "Onboarding fixture started an external session")
        else:
            require(
                body.get("session_id") == operation.session_id
                and isinstance(intent, dict)
                and (
                    (
                        effects_case
                        and body.get("step_id") == "information"
                        and intent == {"action": "save", "product": {"purpose": "Confirmed by direct edit"}}
                    )
                    or (
                        (case in FINANCIAL_CASES or handoff_case and intent.get("action") == "later")
                        and body.get("step_id") == "financials"
                        and intent.get("action") in ("save", "confirm", "later", "not_applicable")
                    )
                ),
                "Onboarding fixture has an unrelated onboarding edit",
            )

    sources = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == tenant_id,
                ProductSourceBinding.project_id == project.id,
            )
            .with_for_update()
        )
    ).all()
    require(
        len(sources) <= (2 if source_case else 1 if adoption_case else 0 if effects_case or handoff_case else 1),
        "Onboarding fixture has unexpected source associations",
    )
    source_ids = {source.id for source in sources}
    source_creates = [op for op in operations if op.operation == "createBinding"]
    require(
        len(source_creates) == len(sources) and {op.receipt.get("binding_id") for op in source_creates} == source_ids,
        "Onboarding source lacks its original owned selection receipt",
    )
    for source in sources:
        operation = next(op for op in source_creates if op.receipt.get("binding_id") == source.id)
        selection = operation.request.get("selection")
        allowed_source = (
            (source.kind, source.provider) in {("repository", "github"), ("environment", "aws")}
            if source_case
            else (source.kind, source.provider) == ("repository" if adoption_case else "document", "github")
        )
        connection_ref = (
            {"kind": "credential", "id": source.credential_id}
            if source.provider == "aws"
            else {"kind": "github_installation", "id": source.installation_id}
        )
        require(
            allowed_source
            and bool(source.installation_id) != bool(source.credential_id)
            and bool(source.credential_id) == (source.provider == "aws")
            and isinstance(selection, dict)
            and source.desired == selection
            and selection.get("kind") == source.kind
            and selection.get("provider") == source.provider
            and selection.get("namespace") == source.namespace
            and selection.get("native_id") == source.native_id
            and selection.get("connection_ref") == connection_ref,
            "Onboarding source is not its original read-only association",
        )
        digest_input = {**operation.request, "product_id": product.id, "project_id": project.id}
        require(
            operation.request_hash == hashlib.sha256(json.dumps(digest_input, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "Source selection differs from its original request",
        )
    require(
        all(op.request.get("binding_id") in source_ids and op.binding_id in source_ids for op in operations if op.operation == "unlinkBinding"),
        "Onboarding fixture unlinked another source",
    )
    by_id = {source.id: source for source in sources}
    for operation in operations:
        if operation.operation != "verifyBinding":
            continue
        source = by_id.get(operation.binding_id)
        require(
            source is not None
            and operation.request == {"binding_id": source.id, "generation": operation.binding_generation}
            and operation.session_id is None
            and isinstance(operation.binding_generation, int)
            and 1 <= operation.binding_generation <= source.generation,
            "Source verification does not belong to the owned selection",
        )
        digest_input = {**operation.request, "product_id": product.id, "project_id": project.id, "expected_revision": operation.expected_revision}
        require(
            operation.request_hash == hashlib.sha256(json.dumps(digest_input, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "Source verification differs from its original scoped request",
        )

    changes = (
        await db.scalars(
            select(ProductChange).where(
                ProductChange.tenant_id == tenant_id,
                ProductChange.product_id == product.id,
            )
        )
    ).all()
    allowed_paths = {
        "/product",
        "/project",
        "/bindings",
        "/steps/financials",
        "/project/configuration",
        "/fixture_cleanup",
        "/configuration/financials/release_target_date",
        "/configuration/financials/allocations",
    }
    if effects_case:
        allowed_paths |= {"/steps/information", "/product/purpose"}
    if catalog_case:
        allowed_paths |= {"/product/team_id", "/project/provenance"}
    if adoption_case:
        allowed_paths.add("/product/starting_point")
    operation_ids = {op.id for op in operations}

    def same_scope(change):
        if not isinstance(change.snapshot, dict):
            return False
        scopes = change.snapshot.get("scope_snapshots", {})
        return (
            change.project_id == project.id
            or (effects_case or adoption_case or catalog_case)
            and change.project_id is None
            and isinstance(scopes, dict)
            and set(scopes) == {project.id}
            and isinstance(scopes[project.id], dict)
            and all(
                scopes[project.id].get(key) == value
                for key, value in (("tenant_id", tenant_id), ("product_id", product.id), ("project_id", project.id))
            )
        )

    require(
        all(
            change.actor_id == actor_id and same_scope(change) and change.operation_id in operation_ids and set(change.changed_paths) <= allowed_paths
            for change in changes
        ),
        "Onboarding fixture contains unrelated history",
    )
    recorded = [change for change in changes if change.changed_paths != ["/fixture_cleanup"]]
    latest = max(recorded, key=lambda change: change.revision).snapshot if recorded else {}
    require(
        latest.get("configuration") == project.configuration and latest.get("provenance") == project.provenance,
        "Onboarding values differ from their immutable Profile history",
    )
    require(
        all(latest.get("product", {}).get(name) == getattr(product, name) for name in ("name", "purpose", "intended_users", "starting_point")),
        "Onboarding Product differs from its recorded information",
    )
    original = [change for change in changes if change.operation_id == create.id and change.revision == 1]
    initial = original[0].snapshot.get("product", {}) if len(original) == 1 else {}
    require(
        initial
        and product.team_id == initial.get("team_id")
        and all(getattr(product, name) == create.request[name] for name in ("name", "intended_users"))
        and product.starting_point == ("running_product" if adoption_case and starting_points else create.request["starting_point"])
        and product.purpose in ((create.request["purpose"], "Confirmed by direct edit") if effects_case else (create.request["purpose"],))
        and product.domain is None
        and not product.goals
        and not product.provenance
        and not product.profile_configuration
        and product.delivery_home_repository is None
        and project.execution_policy_ref is None
        and project.budget_policy_ref is None
        and not project.budget_meter_initialized,
        "Onboarding fixture has unrelated Product configuration or an execution budget",
    )
    try:
        configuration = ProjectConfiguration.model_validate(project.configuration).model_dump(mode="json", exclude_none=True)
    except ValueError:
        require(False, "Onboarding fixture configuration is invalid")
    financials = configuration.get("financials", {})
    if catalog_case:
        from src.products.evaluation_catalog_cleanup import validate_catalog_configuration

        await validate_catalog_configuration(db, manifest, product, project, configuration, operations, sources, require)
    elif source_case:
        environments = configuration.get("advanced", {}).get("environments", [])
        require(
            not project.provenance
            and set(configuration) <= {"advanced"}
            and set(configuration.get("advanced", {})) <= {"environments"}
            and len(environments) == sum(source.kind == "environment" for source in sources),
            "Source fixture contains unrelated configuration",
        )
        for reference in environments:
            matching = [
                source
                for source in sources
                if source.kind == "environment"
                and reference.get("source_connection_id") == source.credential_id
                and reference.get("record_id") == source.native_id
            ]
            require(
                len(matching) == 1
                and reference.get("tenant_id") == tenant_id
                and reference.get("project_id") == project.id
                and reference.get("record_type") == "environment",
                "Source fixture contains an unowned environment reference",
            )
            original_operation = next(op for op in source_creates if op.receipt.get("binding_id") == matching[0].id)
            selections = [change for change in changes if change.operation_id == original_operation.id]
            require(
                len(selections) == 1 and reference in selections[0].snapshot.get("configuration", {}).get("advanced", {}).get("environments", []),
                "Source environment revision differs from its original selection",
            )
    elif case in GUIDANCE_CASES:
        require(not configuration and not project.provenance, "Guidance fixture contains saved configuration")
    else:
        require(
            set(configuration) <= {"financials", "applicability"}
            and set(financials) <= {"allocations", "release_target_date"}
            and all(choice.get("check_id") == "financials" for choice in configuration.get("applicability", [])),
            "Onboarding fixture contains enforced or unrelated configuration",
        )
    change_ids = {change.id for change in changes}
    for allocation in financials.get("allocations", []):
        reference = allocation["target_ref"]
        require(
            allocation["approval_status"] == "proposed"
            and allocation["owner_ref"] == {"kind": "user", "id": actor_id}
            and not allocation.get("enforcement_policy_ref")
            and not allocation.get("parent_allocation_ref")
            and reference
            == {
                "tenant_id": tenant_id,
                "project_id": project.id,
                "source_connection_id": "adp.profile",
                "record_type": "product",
                "record_id": product.id,
                "record_revision": reference["record_revision"],
            }
            and reference["record_revision"] in change_ids,
            "Onboarding fixture contains an unowned or enforced allocation",
        )
    from src.orchestration.models import OrchestrationFlow

    require(
        await db.scalar(
            select(ProjectRun.run_id)
            .where(ProjectRun.tenant_id == tenant_id, or_(ProjectRun.product_id == product.id, ProjectRun.project_id == project.id))
            .limit(1)
        )
        is None
        and await db.scalar(
            select(OrchestrationFlow.id)
            .where(OrchestrationFlow.org_id == tenant_id, or_(OrchestrationFlow.product_id == product.id, OrchestrationFlow.project_id == project.id))
            .limit(1)
        )
        is None,
        "Onboarding fixture is being used for delivery or agent execution",
    )

    if validate_financial_expiry:
        require(
            case == "financial_expired"
            and not create.receipt.get("fixture_removed")
            and product.archived_at is None
            and project.archived_at is None
            and bindings[0].valid_to is None
            and len(sessions) == len(sources) == 1
            and sessions[0].state == "open"
            and sources[0].unlinked_at is None,
            "Proposal retirement requires its active owned financial fixture",
        )
        return {
            "product_id": product.id,
            "project_id": project.id,
            "session_id": sessions[0].id,
            "revision": product.revision,
            "create_operation_id": create.id,
            "source_binding_id": sources[0].id,
        }

    receipt = create.receipt
    if receipt.get("fixture_removed") is True:
        require(
            receipt.get("run_id") == manifest["run_id"]
            and receipt.get("source_binding_ids") == sorted(source_ids)
            and product.archived_at is not None
            and project.archived_at is not None
            and bindings[0].valid_to is not None
            and all(source.status == "unlinked" and source.unlinked_at is not None for source in sources)
            and all(session.state == "cancelled" for session in sessions),
            "Onboarding fixture tombstone changed",
        )
        return dict(receipt)
    require(
        product.archived_at is None and project.archived_at is None and bindings[0].valid_to is None,
        "Onboarding fixture changed before its original retirement",
    )
    now = utcnow()
    for source in sources:
        if source.unlinked_at is None:
            from src.products.verification_operations import tombstone_binding

            await tombstone_binding(db, source)
            await db.refresh(source)
    for session in sessions:
        session.state = "cancelled"
        session.updated_at = now
    bindings[0].valid_to = now
    product.archived_at = project.archived_at = now
    product.lifecycle_status, project.state = "retired", "archived"
    product.revision += 1
    receipt = {
        **receipt,
        "fixture_removed": True,
        "run_id": manifest["run_id"],
        "cleanup_revision": product.revision,
        "source_binding_ids": sorted(source_ids),
    }
    create.receipt = receipt
    db.add(
        ProductChange(
            tenant_id=tenant_id,
            id=new_uuid(),
            product_id=product.id,
            project_id=project.id,
            operation_id=create.id,
            actor_id=actor_id,
            revision=product.revision,
            changed_paths=["/fixture_cleanup"],
            snapshot={},
            source_revisions=[manifest["source_revision"]],
            relationship_versions=[{"binding_id": bindings[0].id, "valid_to": now.isoformat()}],
        )
    )
    await db.flush()
    return receipt


def validate_repository_operation(operation, operations, product, project, session_ids, require, manifest):
    """Archive local records only; the fixture separately retires its GitHub repo.

    A pending preview has no provider side effect. A confirmed preview must
    point to exactly one settled handoff with the same actor, session and plan.
    Active or uncertain provider work is excluded by the outer ownership guard.
    """
    from src.product_onboarding.handoffs import HandoffRequest, RepositoryPlan

    previews = [op for op in operations if op.operation == "repositoryPreview"]
    handoffs = [op for op in operations if op.operation == "startHandoff"]
    require(len(previews) == 1 and len(handoffs) <= 1, "Repository fixture has unrelated confirmations")
    preview = previews[0]
    try:
        plan = RepositoryPlan.model_validate(preview.request.get("plan"))
    except ValueError:
        require(False, "Repository fixture has an invalid saved plan")
    require(
        plan.confirmed is False
        and plan.visibility == "private"
        and plan.name.startswith("eval-product-" + manifest["run_id"] + "-")
        and all(
            ref.tenant_id == product.tenant_id and ref.project_id == project.id and ref.source_connection_id == plan.connection_ref["id"]
            for ref in (plan.template_ref, plan.protections_ref)
        )
        and preview.session_id in session_ids
        and preview.request == {"product_id": product.id, "project_id": project.id, "session_id": preview.session_id, "plan": plan.model_dump()}
        and preview.request_hash == hashlib.sha256(json.dumps(preview.request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        and preview.receipt is None,
        "Repository preview differs from its owned scoped plan",
    )
    if not handoffs:
        require(preview.state == "pending" and preview.provider_operation_id is None, "Repository preview has an unresolved confirmation")
        return
    handoff = handoffs[0]
    expected_request = HandoffRequest(
        target="repository_create", action="create_repository", preview_id=preview.id, repository_plan={**plan.model_dump(), "confirmed": True}
    ).model_dump()
    original = {"product_id": product.id, "project_id": project.id, "session_id": preview.session_id, "request": expected_request}
    require(
        preview.state == "succeeded"
        and preview.provider_operation_id == handoff.id
        and handoff.state == "succeeded"
        and handoff.session_id == preview.session_id
        and handoff.expected_revision == preview.expected_revision
        and all(handoff.request.get(key) == value for key, value in original.items())
        and handoff.request_hash == hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        and handoff.receipt.get("applied_plan") == expected_request["repository_plan"]
        and handoff.receipt.get("native_id") == handoff.provider_operation_id
        and bool(handoff.provider_operation_id)
        and handoff.receipt.get("owner_native_id") == plan.owner_native_id
        and handoff.receipt.get("coverage") == "complete"
        and handoff.receipt.get("protections_applied") is True,
        "Repository fixture confirmation is not its settled owned effect",
    )
