"""Resolve the selected Product environment to a verified physical lease key."""

from src.agentauth.github_operations import OperationRefusedError
from src.orchestration.deployment_manifest import PhysicalTarget, TargetEvidence
from src.products.aws_environment_verification import observe_aws_environment
from src.products.models import Product
from src.products.shared_profile import product_bindings, resource_id
from src.shared.models.vault import UserCredential


async def reconcile_previous_target(db, *, repository_store, identity, physical, repository, reauthorize):
    from types import SimpleNamespace

    from sqlalchemy import select
    from starlette.concurrency import run_in_threadpool

    from src.agentauth.task_release_dispatch import release_dispatch_journal
    from src.agentauth.task_release_provider import inspect_release
    from src.orchestration.models import OrchestrationEnvironmentLease
    from src.tasks.store import _protected_grant_digest

    lease = (
        await db.execute(select(OrchestrationEnvironmentLease).where(OrchestrationEnvironmentLease.canonical_target_key == physical.canonical_key))
    ).scalar_one_or_none()
    if lease is None or lease.state != "held" or lease.owner_org_id != identity.tenant or not lease.owner_action_id.startswith("task:"):
        return
    prior_id, generation, source = lease.owner_action_id.removeprefix("task:"), lease.owner_generation, lease.release_ref
    if prior_id == identity.task_id:
        return
    prior = await run_in_threadpool(repository_store.read_task, prior_id)
    if (
        not prior
        or prior.get("state") not in {"completed", "cancelled", "failed"}
        or prior.get("scope") != {"tenant": identity.tenant, "canonical_principal": identity.canonical_principal}
    ):
        return
    grant = await run_in_threadpool(
        repository_store._get_authority, "TENANT#" + identity.tenant, f"TASK_RUN#{prior['invocation_id']}#GEN#{generation:010d}"
    )
    if not grant or _protected_grant_digest(grant) != prior.get("grant_digest"):
        return
    original = grant.get("repository_binding", {}).get("binding", {})
    current = repository["binding"]
    if {key: value for key, value in original.items() if key != "source_revision"} != {
        key: value for key, value in current.items() if key != "source_revision"
    }:
        return
    frozen = grant.get("input", {}).get("release_settings")
    if not isinstance(frozen, dict):
        return
    prior_identity = SimpleNamespace(task_id=prior_id, invocation_id=prior["invocation_id"], generation=generation, tenant=identity.tenant)
    correlation = prior_id
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == original["repository_id"]
    ]
    if selected != [source]:
        from src.agentauth.task_release_repair_approval import verified_merged_repair
        from src.tasks.records import task_ops_partition

        if len(selected) != 1:
            return
        approval = await run_in_threadpool(repository_store._get, task_ops_partition(prior_id), "RELEASE#REPAIR_APPROVAL#" + selected[0])
        merged = await run_in_threadpool(repository_store._get, task_ops_partition(prior_id), "RELEASE#REPAIR_MERGED#" + selected[0])
        frozen = verified_merged_repair(prior, frozen, grant["repository_binding"], approval, merged)
        correlation += "-repair-1"
    journal = await run_in_threadpool(release_dispatch_journal, repository_store, prior_identity, prior, frozen, original)
    if journal is None or journal["binding"]["target_key"] != physical.canonical_key or journal["binding"]["source_revision"] != source:
        return
    await db.rollback()
    from src.tasks.records import task_ops_partition

    absent = await run_in_threadpool(repository_store._get, task_ops_partition(prior_id), "RELEASE#DISPATCH_ABSENT#" + source)
    if absent and absent.get("binding") == journal["binding"] and absent.get("reason") == "provider_effect_not_started":
        await reauthorize()
        await release_undispatched_target(db, identity=prior_identity, binding=journal["binding"])
        return
    observation = await inspect_release(
        db=db,
        tenant=identity.tenant,
        release=frozen,
        repository=grant["repository_binding"],
        reauthorize=reauthorize,
        correlation=correlation,
        journal=journal,
    )
    run = observation.get("observed_run")
    if run is None:
        return
    if any(
        observation.get(key) != journal["binding"].get(key)
        for key in ("source_revision", "workflow_path", "workflow_blob", "dispatch_revision", "contract_digest")
    ):
        raise OperationRefusedError("Previous release observation differs from journal")
    observation["physical_identity"] = {"target_key": physical.canonical_key}
    observation["dispatch_reconciliation"] = {"status": "observed", "run_id": run["run_id"]}
    await reauthorize()
    await release_terminal_target(db, identity=prior_identity, observation=observation)


async def release_undispatched_target(db, *, identity, binding):
    from src.orchestration.environment_leases import LeaseHolder, ReleaseReason, release_lease

    await release_lease(
        db,
        canonical_target_key=binding["target_key"],
        holder=LeaseHolder(identity.tenant, "task:" + identity.task_id, identity.generation),
        reason=ReleaseReason.FAILED,
        terminal_evidence=f"task:{identity.task_id}:dispatch:{binding['source_revision']}:provider_effect_not_started",
    )
    await db.commit()


async def release_terminal_target(db, *, identity, observation):
    from sqlalchemy import select

    from src.orchestration.environment_leases import LeaseHolder, ReleaseReason, release_lease
    from src.orchestration.models import OrchestrationEnvironmentLease

    run = observation.get("observed_run", {})
    reconciled = observation.get("dispatch_reconciliation", {})
    if (
        run.get("status") != "completed"
        or not run.get("conclusion")
        or reconciled.get("status") != "observed"
        or reconciled.get("run_id") != run.get("run_id")
    ):
        return
    key = observation["physical_identity"]["target_key"]
    row = (
        await db.execute(select(OrchestrationEnvironmentLease).where(OrchestrationEnvironmentLease.canonical_target_key == key).with_for_update())
    ).scalar_one_or_none()
    if row is None or row.release_ref != observation["source_revision"]:
        await db.rollback()
        return
    await release_lease(
        db,
        canonical_target_key=key,
        holder=LeaseHolder(identity.tenant, "task:" + identity.task_id, identity.generation),
        reason=ReleaseReason.COMPLETED if run["conclusion"] == "success" else ReleaseReason.FAILED,
        terminal_evidence=f"task:{identity.task_id}:run:{run['run_id']}:attempt:{run['run_attempt']}:{run['conclusion']}",
    )
    await db.commit()


def bind_release_observation(result, physical, frozen):
    result["physical_identity"] = {
        "status": "verified",
        "target_key": physical.canonical_key,
        "verified_at": physical.evidence.verified_at,
        "account_id": physical.account_id,
        "region": physical.region,
        "resource_kind": physical.resource_kind,
        "resource_id": physical.resource_id,
    }
    run = result.get("observed_run") or {}
    delivery = run.get("delivery_evidence") or {}
    if delivery.get("status") != "workflow_verified":
        return result
    contract = frozen["pipeline"]["release_contract"]
    if (
        (delivery.get("account_id"), delivery.get("region")) != (physical.account_id, physical.region)
        or (delivery.get("target_resource_kind"), delivery.get("target_resource_id")) != (physical.resource_kind, physical.resource_id)
        or (physical.resource_kind, physical.resource_id) != (contract["resource_kind"], contract["resource_id"])
        or delivery.get("actual_revision") != result.get("source_revision")
    ):
        raise OperationRefusedError("Release report differs from observed physical target")
    run["target_binding"] = "verified"
    if run.get("revision_evidence", {}).get("status") == "verified" and {
        ref.get("suite_id") for ref in run.get("critical_suite_reports", []) if ref.get("status") == "verified"
    } == {ref["record_id"] for ref in frozen["configuration"]["critical_suites"]}:
        run["verification"] = "verified"
    return result


async def resolve_release_target(db, *, identity, frozen, scope):
    pipeline = frozen["pipeline"]
    contract = pipeline.get("release_contract")
    if contract is None:
        raise OperationRefusedError("Release has no verified target contract")
    product = await db.get(Product, (scope["tenant_id"], scope["product_id"]))
    if product is None or product.archived_at or product.revision != frozen["configuration_revision"]:
        raise OperationRefusedError("Release Product revision changed")
    profile = product.profile_configuration
    environment = profile.get("environments", {}).get(pipeline["environment_id"]) if isinstance(profile, dict) else None
    if not isinstance(environment, dict) or environment.get("deployment_target") != contract["resource_id"]:
        raise OperationRefusedError("Release Product target changed")
    sources = [
        source
        for source, _ in await product_bindings(db, product)
        if source.kind == "environment"
        and source.provider == "aws"
        and source.status == "healthy"
        and source.project_id == scope["project_id"]
        and resource_id(source) == environment.get("resource_id")
        and source.credential_id == contract["connection_id"]
    ]
    if len(sources) != 1:
        raise OperationRefusedError("Release physical environment is missing or ambiguous")
    source = sources[0]
    credential = await db.get(UserCredential, source.credential_id)
    if (
        credential is None
        or credential.org_id != identity.tenant
        or credential.id != source.credential_id
        or not (
            credential.product_id == scope["product_id"]
            or credential.product_id is None
            and credential.user_id == identity.canonical_principal.removeprefix("human:")
        )
        or credential.deletion_completed_at is not None
        or credential.service != "aws"
        or credential.credential_type != "aws_role"
    ):
        raise OperationRefusedError("Release target connection is not authorized")
    observation = await observe_aws_environment(source, credential)
    proof = observation.get("observed", {}).get("verified_environment", {})
    if (
        observation.get("status") != "healthy"
        or proof.get("account_id") != source.namespace
        or proof.get("regions") != [source.native_id]
        or not isinstance(source.observed, dict)
        or observation["observed"].get("source_revision") != source.observed.get("source_revision")
    ):
        raise OperationRefusedError("Release physical target is not verified")
    return PhysicalTarget(
        provider="aws",
        account_id=proof["account_id"],
        region=source.native_id,
        resource_kind=contract["resource_kind"],
        resource_id=contract["resource_id"],
        evidence=TargetEvidence(source=f"product-environment:{source.id}", verified_at=observation["observed"]["observed_at"]),
    )
