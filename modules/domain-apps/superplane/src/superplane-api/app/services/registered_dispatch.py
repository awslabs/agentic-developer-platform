"""Bind an operator's planned Spot handoff to one governed operation request."""

import hashlib
import json
import math
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from harness_jobs.identity import (
    REQUIRED_PERMISSION,
    OperationRefused,
    OperationRequest,
    ResolvedPrincipal,
)

from .registered_profiles import (
    installed_profile,
    matches_registered_target,
    valid_binding,
    valid_profile,
)
from .provisioning import ProvisioningRefused


class RegisteredDispatchRefused(ProvisioningRefused):
    pass


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def registered_handoff_digest(handoff):
    try:
        return _digest(handoff)
    except (TypeError, ValueError):
        raise RegisteredDispatchRefused(
            "registered planning handoff is invalid"
        ) from None


def _regions(plan):
    if "aws_native_placement" in plan:
        return []
    regions = plan.get("regions")
    if regions is None:
        return [plan["region"]]
    return [
        region["region"] if isinstance(region, dict) else region for region in regions
    ]


def approved_request(
    handoff,
    *,
    principal,
    operation_id,
    product_run_id,
    credential_label,
    binding,
    profile_id,
    profile,
    profile_path,
    adp_org_id,
    now=None,
    execution_mode=None,
    model_options=None,
):
    """Build the exact reviewable request; the facade still authorizes and stores it."""
    try:
        now = now or datetime.now(UTC)
        from superplane_contracts.serving import resolve_serving_profile

        plan = (
            resolve_serving_profile(profile, handoff, model_options)["plan"]
            if model_options is not None
            else profile["plan"]
        )
        native_aws = "aws_native_placement" in plan
        nebius = plan.get("provider") == "nebius"
        hybrid = plan.get("bootstrap_mode") == "skypilot-hybrid"
        intended = handoff["operation"]
        task = handoff["task"]
        resources = task["resources"]
        regions = _regions(plan)
        choices = resources.get("any_of", [resources])
        if (
            not isinstance(principal, ResolvedPrincipal)
            or not principal.may_provision
            or not valid_binding(binding)
            or not valid_profile(profile)
            or not matches_registered_target(profile, binding)
            or installed_profile(
                profile_path,
                principal.org_id,
                adp_org_id,
                profile_id,
                binding,
            )
            != profile
            or not isinstance(profile_id, str)
            or not profile_id
            or not isinstance(product_run_id, str)
            or not 1 <= len(product_run_id) <= 255
            or not isinstance(credential_label, str)
            or not credential_label
            or handoff["status"] != "planned-not-submitted"
            or intended["workspace"] != principal.workspace_id
            or intended["target"] != binding["cluster_arn"].rsplit("/", 1)[-1]
            or intended["eks_region"] != binding["region"]
            or intended["provider"] != plan["provider"]
            or intended["spot"] is not plan["spot"]
            or intended["allowed_regions"] != regions
            or intended["retention"] not in ("retain", "cleanup")
            or intended["join_path_by_region"]
            != {
                region: "native"
                if not nebius and region == binding["region"]
                else "hybrid"
                for region in regions
            }
            or type(task["num_nodes"]) is not int
            or task["num_nodes"] != plan["node_count"]
            or resources["use_spot"] is not plan["spot"]
            or not set(resources)
            <= {
                "use_spot",
                "disk_size",
                "cpus",
                "memory",
                "any_of",
                "cloud",
                "region",
                "accelerators",
            }
            or (
                "any_of" in resources
                and any(key in resources for key in ("cloud", "region", "accelerators"))
            )
            or not isinstance(choices, list)
            or not choices
            or (
                any("region" in choice for choice in choices)
                if native_aws
                else {choice["region"] for choice in choices} != set(regions)
            )
            or any(
                choice.get("cloud") != plan["provider"]
                or ("use_spot" in choice and choice["use_spot"] is not plan["spot"])
                or (
                    "any_of" in resources
                    and not set(choice)
                    <= {"cloud", "region", "accelerators", "use_spot"}
                )
                or not isinstance(choice["accelerators"], dict)
                or len(choice["accelerators"]) != 1
                or any(
                    not isinstance(name, str)
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name)
                    for name in choice["accelerators"]
                )
                or any(
                    type(count) is not int or count < 1 or count > plan["physical_gpus"]
                    for count in choice["accelerators"].values()
                )
                for choice in choices
            )
        ):
            raise ValueError("unbound Spot handoff")
        budget = Decimal(intended["budget_usd"]) * 1_000_000
        deadline = datetime.strptime(
            intended["deadline_utc"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=UTC)
        seconds = math.ceil((deadline - now).total_seconds())
        if (
            not budget.is_finite()
            or budget != budget.to_integral_value()
            or not 0 < budget <= plan["max_cost_micros"]
            or now.tzinfo is None
            or not 0 < seconds <= plan["max_runtime_seconds"]
        ):
            raise ValueError("Spot handoff exceeds installed limits")
        if execution_mode is not None and (
            execution_mode != "issue-agent"
            or plan.get("bootstrap_mode")
            != ("skypilot-hybrid" if hybrid else "skypilot-native")
            or (not hybrid and regions != [binding["region"]])
            or (
                hybrid
                and not nebius
                and not native_aws
                and (len(regions) != 1 or regions[0] == binding["region"])
            )
            or intended["retention"] != "cleanup"
        ):
            raise ValueError("direct execution requires bounded native cleanup")
        if (nebius or hybrid) and execution_mode != "issue-agent":
            raise ValueError("Hybrid requires original issue execution")
        parameters = {
            "product_run_id": product_run_id,
            "registered_handoff_sha256": registered_handoff_digest(handoff),
            "provider": plan["provider"],
            "provider_account_id": binding["aws_account_id"],
            "credential_id": binding["credential_reference_id"],
            "credential_service": "aws",
            "credential_label": credential_label,
            "max_resource_units": str(plan["physical_gpus"] * plan["node_count"]),
            "max_runtime_seconds": str(plan["max_runtime_seconds"]),
            "max_cost_micros": str(int(budget)),
            "registered_binding_sha256": _digest(binding),
            "registered_profile_sha256": _digest(profile),
            "registered_task_sha256": _digest(task),
            "registered_profile_id": profile_id,
            "registered_regions": json.dumps(regions, separators=(",", ":")),
            "registered_spot": "true" if plan["spot"] else "false",
            "registered_deadline_utc": intended["deadline_utc"],
            "registered_retention": intended["retention"],
        }
        if execution_mode is not None:
            parameters["registered_execution_mode"] = execution_mode
        if nebius:
            parameters["registered_compute_connection"] = json.dumps(
                plan["compute_connection"], sort_keys=True, separators=(",", ":")
            )
        if hybrid:
            parameters["registered_hybrid"] = json.dumps(
                plan["hybrid"], sort_keys=True, separators=(",", ":")
            )
            parameters["registered_bootstrap"] = "skypilot-hybrid"
        elif plan.get("bootstrap_mode") == "skypilot-native":
            parameters["registered_bootstrap"] = "skypilot-native"
        return OperationRequest("provision", operation_id, parameters)
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
        OverflowError,
        OSError,
    ):
        raise RegisteredDispatchRefused(
            "registered handoff differs from the installed target or approved limits"
        ) from None


def execution_profile(profile, binding, cluster_id):
    """Bind a validated installed template to canonical database identifiers."""
    from copy import deepcopy

    plan = profile["plan"]
    if plan.get("provider") == "nebius":
        from superplane_executor.deployment_plan import NEBIUS_PROFILE_FIELDS

        selected = deepcopy({key: plan[key] for key in NEBIUS_PROFILE_FIELDS})
        if "batch_parallelism" in plan:
            selected["batch_parallelism"] = plan["batch_parallelism"]
        if (
            any(
                plan[key] != binding[field]
                for key, field in (
                    ("cluster_arn", "cluster_arn"),
                    ("endpoint", "endpoint"),
                    ("namespace", "namespace"),
                    ("provider_account_id", "aws_account_id"),
                )
            )
            or plan["credential_reference"]["credential_id"]
            != binding["credential_reference_id"]
            or plan["credential_reference"]["credential_service"] != "aws"
        ):
            raise ValueError("registered Nebius target changed")
        selected["cluster_id"] = str(cluster_id)
        selected["physical_gpus"] = plan["physical_gpus"] * plan["node_count"]
        return selected
    fields = {
        "cluster_id",
        "cluster_arn",
        "endpoint",
        "namespace",
        "provider_account_id",
        "node_count",
        "disk_size",
        "service_cidr",
        "certificate_authority",
        "workload",
        "model_options",
        "regions",
        "accelerators",
        "max_gpus_per_node",
        "cpus",
        "memory_gb",
        "network",
        "node_bootstrap",
        "physical_gpus",
        "max_cost_micros",
        "max_runtime_seconds",
        "credential_reference",
        "serving_auth_contract",
        "hybrid",
        "batch_parallelism",
        "aws_native_placement",
    }
    bootstrap = plan.get("bootstrap_mode", "ssm-prepared")
    if bootstrap == "skypilot-native":
        if "node_bootstrap" in plan or [
            region["region"] for region in plan["regions"]
        ] != [binding["region"]]:
            raise ValueError(
                "SkyPilot native bootstrap requires only the cluster's own region"
            )
    elif bootstrap == "skypilot-hybrid":
        regions = _regions(plan)
        if (
            (
                "aws_native_placement" not in plan
                and (len(regions) != 1 or regions[0] == binding["region"])
            )
            or "node_bootstrap" in plan
            or not isinstance(plan.get("hybrid"), dict)
        ):
            raise ValueError(
                "AWS hybrid requires one remote region and hybrid prerequisites"
            )
    elif bootstrap != "ssm-prepared" or "node_bootstrap" not in plan:
        raise ValueError("registered joining prerequisites missing")
    controller_profile = {key: value for key, value in plan.items() if key in fields}
    controller_profile = deepcopy(controller_profile)
    if (
        plan["credential_reference"]["credential_id"]
        != binding["credential_reference_id"]
        or plan["credential_reference"]["credential_service"] != "aws"
        or any(
            plan[key] != binding[binding_key]
            for key, binding_key in (
                ("cluster_arn", "cluster_arn"),
                ("endpoint", "endpoint"),
                ("namespace", "namespace"),
                ("provider_account_id", "aws_account_id"),
            )
        )
        or (
            "network" in plan
            and plan["network"]["cluster"]["cluster_id"] != plan["cluster_id"]
        )
        or (
            "aws_native_placement" not in plan
            and (
                not isinstance(plan.get("regions"), list)
                or any(not isinstance(region, dict) for region in plan["regions"])
            )
        )
    ):
        raise ValueError("registered execution profile identity changed")
    controller_profile["cluster_id"] = str(cluster_id)
    if "network" in controller_profile:
        controller_profile["network"]["cluster"]["cluster_id"] = str(cluster_id)
    controller_profile["physical_gpus"] = plan["physical_gpus"] * plan["node_count"]
    return controller_profile


def validate_registration_profile(org_id, operation_id, binding, profile_id, profile):
    """Validate a plan locally; the registration UUID is only a hash namespace.

    This creates no workspace, paid operation, lease or Product run.
    """
    from superplane_executor.deployment_plan import (
        BATCH_FIELDS,
        build_deployment_preview,
    )

    selected = execution_profile(profile, binding, profile["plan"]["cluster_id"])
    if "serving_runtime" in profile["plan"]:
        from superplane_contracts.serving import render_serving_workload

        selected["workload"] = render_serving_workload(
            profile["plan"], selected["model_options"]
        )
    kind = selected["workload"]["kind"]
    build_deployment_preview(
        org_id=str(org_id),
        workspace_id=operation_id,
        request_id=operation_id,
        profile_id=profile_id,
        profile=selected,
        target={
            key: selected[key]
            for key in (
                "cluster_id",
                "cluster_arn",
                "endpoint",
                "namespace",
                "provider_account_id",
            )
        },
        name=binding["name"],
        model_options=selected["model_options"],
        workload_kind=kind,
        batch_options=(
            {key: selected["workload"][key] for key in BATCH_FIELDS}
            if kind == "batch"
            else None
        ),
    )


def approved_preview(handoff, *, target, name, model_options, now=None, **scope):
    """Compose a registered handoff with the existing closed deployment preview."""
    from superplane_executor.deployment_plan import (
        DeploymentPreview,
        MODEL_FIELDS,
        BATCH_FIELDS,
        build_deployment_preview,
        document_digest,
        validate_request,
    )

    from superplane_contracts.serving import resolve_serving_profile

    try:
        selected_profile = resolve_serving_profile(
            scope["profile"], handoff, model_options
        )
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        raise RegisteredDispatchRefused(
            "serving request does not fit installed runtime or capacity"
        ) from None
    request = approved_request(handoff, now=now, model_options=model_options, **scope)
    plan = selected_profile["plan"]
    binding = scope["binding"]
    nebius = plan.get("provider") == "nebius"
    regions = (
        [{"region": name} for name in _regions(plan)]
        if nebius
        else plan.get("regions", [])
    )
    try:
        kind = plan["workload"]["kind"]
        # These are the selected profile's host requirements, not model sizing.
        # Identify a copied/guessed value before the generic plan error hides it.
        resources = handoff["task"]["resources"]
        for field, expected in (
            ("disk_size", plan["disk_size"]),
            ("cpus", f"{plan['cpus']}+"),
            ("memory", f"{plan['memory_gb']}+"),
        ):
            if resources.get(field) not in (None, expected):
                raise RegisteredDispatchRefused(
                    f"planning.task.resources.{field} differs from the selected "
                    f"deployment profile; expected {expected}. Read this profile's "
                    "capacity settings from deploy profiles and rebuild the handoff"
                )
        if (
            set(model_options) != (set() if kind == "batch" else MODEL_FIELDS)
            or model_options != plan["model_options"]
            or plan["credential_reference"]
            != {
                "credential_id": binding["credential_reference_id"],
                "credential_service": "aws",
                "credential_label": scope["credential_label"],
            }
            or not isinstance(regions, list)
            or any(not isinstance(region, dict) for region in regions)
            or not isinstance(plan["accelerators"], list)
            or {
                (region, accelerator)
                for region in (
                    [None]
                    if "aws_native_placement" in plan
                    else [r["region"] for r in regions]
                )
                for accelerator in plan["accelerators"]
            }
            != {
                (choice.get("region"), f"{gpu}:{count}")
                for choice in handoff["task"]["resources"].get(
                    "any_of", [handoff["task"]["resources"]]
                )
                for gpu, count in choice["accelerators"].items()
            }
        ):
            raise ValueError("registered model or capacity differs")
        controller_profile = execution_profile(
            selected_profile, binding, target["cluster_id"]
        )
        controller_profile.update(
            max_cost_micros=int(request.parameters["max_cost_micros"]),
            max_runtime_seconds=int(request.parameters["max_runtime_seconds"]),
        )
        if any(
            target[key] != controller_profile[key]
            for key in ("cluster_arn", "endpoint", "namespace", "provider_account_id")
        ):
            raise ValueError("registered target changed")
        if "network" not in controller_profile and request.parameters.get(
            "registered_bootstrap"
        ) not in {"skypilot-native", "skypilot-hybrid"}:
            raise ValueError("registered joining prerequisites missing")
        preview = build_deployment_preview(
            org_id=scope["principal"].org_id,
            workspace_id=scope["principal"].workspace_id,
            request_id=scope["operation_id"],
            profile_id=scope["profile_id"],
            profile=controller_profile,
            target=target,
            name=name,
            model_options=model_options,
            workload_kind=kind,
            reusable_serving=plan.get("serving_runtime") in {"vllm", "strands-decider"},
            batch_options=(
                {key: controller_profile["workload"][key] for key in BATCH_FIELDS}
                if kind == "batch"
                else None
            ),
        )
        parameters = dict(preview.request.parameters)
        document = {
            **preview.deployment_request,
            "planning": handoff,
            "product_run_id": scope["product_run_id"],
        }
        if scope.get("execution_mode") is not None:
            document["execution_mode"] = scope["execution_mode"]
        parameters["controller_request_sha256"] = document_digest(document)
        parameters.update(
            (key, value)
            for key, value in request.parameters.items()
            if key.startswith("registered_") or key == "product_run_id"
        )
        parameters["controller_profile_sha256"] = document_digest(scope["profile"])
        from superplane_executor.deployment_plan import execution_steps

        if not nebius and "hybrid" not in controller_profile:
            parameters["execution_steps"] = execution_steps(
                scope["principal"].org_id,
                scope["principal"].workspace_id,
                parameters["allocation_id"],
                "provision",
                node_bootstrap="node_bootstrap" in controller_profile,
                cleanup=parameters["registered_retention"] == "cleanup",
                direct=parameters.get("registered_execution_mode") == "issue-agent",
            )
        combined = OperationRequest("provision", request.idempotency_key, parameters)
        validate_request(
            combined,
            preview.deployment_target,
            org_id=scope["principal"].org_id,
            workspace_id=scope["principal"].workspace_id,
        )
        return DeploymentPreview(
            preview.deployment_id,
            combined,
            document,
            preview.deployment_target,
        )
    except (KeyError, TypeError, ValueError, OperationRefused):
        raise RegisteredDispatchRefused(
            "registered handoff has no approved controller deployment plan"
        ) from None


async def registered_destination(db, org_id, workspace_id, *, for_update=False):
    from sqlalchemy import select

    from app.models.cloud_account import CloudAccount
    from app.models.cluster import Cluster
    from app.models.organization import Organization
    from app.models.workspace import Workspace
    from app.services.registered_profiles import binding_for_registered_target

    query = (
        select(Workspace, Cluster, CloudAccount, Organization)
        .join(
            Cluster,
            (Cluster.id == Workspace.cluster_id) & (Cluster.org_id == Workspace.org_id),
        )
        .join(
            CloudAccount,
            (CloudAccount.id == Workspace.aws_account_id)
            & (CloudAccount.org_id == Workspace.org_id),
        )
        .join(Organization, Organization.id == Workspace.org_id)
        .where(Workspace.id == workspace_id, Workspace.org_id == org_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        query = query.with_for_update()
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise RegisteredDispatchRefused("registered deployment destination unavailable")
    try:
        from app.services.registered_membership import registration_membership

        binding = binding_for_registered_target(
            *row, *await registration_membership(db, row[0], for_update=for_update)
        )
    except ValueError:
        raise RegisteredDispatchRefused(
            "registered deployment destination changed"
        ) from None
    return row, binding


async def preview_registered(db, org_id, workspace_id, body):
    from app.adapters.operation_authority_source import GrantBackedAuthority
    from app.config import settings
    from app.database import async_session_factory
    from app.services.registered_profiles import REGISTRATION_FIELDS

    principal = await GrantBackedAuthority(async_session_factory).resolve(
        org_id=str(org_id),
        workspace_id=str(workspace_id),
        permission="workspace:provision",
    )
    if principal is None or body.planning is None or body.product_run_id is None:
        raise RegisteredDispatchRefused("registered deployment authority unavailable")
    row, receipt = await registered_destination(db, org_id, workspace_id)
    if (
        getattr(body, "expected_namespace", None) is not None
        and body.expected_namespace != receipt["namespace"]
    ):
        raise RegisteredDispatchRefused(
            "Requested namespace does not match the workspace-owned namespace"
        )
    binding = {field: receipt[field] for field in REGISTRATION_FIELDS}
    try:
        profile = installed_profile(
            settings.superplane_controller_profiles_file,
            str(org_id),
            row[3].adp_org_id,
            body.profile_id,
            binding,
        )
        credential_label = profile["plan"]["credential_reference"]["credential_label"]
    except (KeyError, TypeError, ValueError, OSError):
        raise RegisteredDispatchRefused(
            "registered installed execution profile unavailable"
        ) from None
    from superplane_executor.deployment_plan import BATCH_FIELDS, MODEL_FIELDS
    from app.schemas.proxy import CreateBatchRequest

    batch = isinstance(body, CreateBatchRequest)
    workload = profile["plan"]["workload"]
    if workload["kind"] != ("batch" if batch else "serving") or (
        batch
        and body.batch_options.model_dump()
        != {key: workload[key] for key in BATCH_FIELDS}
    ):
        raise RegisteredDispatchRefused(
            "registered workload differs from the installed profile"
        )

    return approved_preview(
        body.planning,
        execution_mode=getattr(body, "execution_mode", None),
        principal=principal,
        operation_id=str(body.operation_id),
        product_run_id=body.product_run_id,
        credential_label=credential_label,
        binding=binding,
        profile_id=body.profile_id,
        profile=profile,
        profile_path=settings.superplane_controller_profiles_file,
        adp_org_id=row[3].adp_org_id,
        target={
            "cluster_id": str(row[1].id),
            "cluster_arn": binding["cluster_arn"],
            "endpoint": binding["endpoint"],
            "namespace": binding["namespace"],
            "provider_account_id": binding["aws_account_id"],
        },
        name=body.name,
        model_options={}
        if batch
        else {key: getattr(body, key) for key in MODEL_FIELDS},
    )


async def dispatch_approved(handoff, *, facade, **scope):
    """Submit only through the existing approval-backed operation facade."""
    from app.adapters.operation_authority_source import acting_principal

    actor = acting_principal()
    principal = scope.get("principal")
    if (
        actor is None
        or actor.account_type != "human"
        or not isinstance(principal, ResolvedPrincipal)
        or (actor.subject, actor.org_id, actor.workspace_id)
        != (principal.subject, principal.org_id, principal.workspace_id)
    ):
        raise RegisteredDispatchRefused(
            "registered human operation authority unavailable"
        )
    request = approved_request(handoff, **scope)
    return await facade.open_operation(
        action=request.action,
        workspace_id=principal.workspace_id,
        org_id=principal.org_id,
        permission=REQUIRED_PERMISSION,
        parameters={**request.parameters, "idempotency_key": request.idempotency_key},
    )
