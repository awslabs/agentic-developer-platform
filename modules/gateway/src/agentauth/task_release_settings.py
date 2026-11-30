"""Freeze the Product's reviewed release selection into an admitted Task."""

import re
from dataclasses import asdict

from pydantic import ValidationError

from src.agentauth.task_admission import TaskAdmissionError
from src.products.configuration import ReleaseAgent, ReleaseAgentSetup
from src.products.delivery_profile import DeliveryPipeline
from src.products.models import Product, Project
from src.products.shared_profile import product_bindings, resource_id


def verified_pipeline(configuration, pipeline_data, repository_id, source_repository_id):
    pipeline = DeliveryPipeline.model_validate(pipeline_data)
    if (
        configuration.pipeline.record_type != "pipeline"
        or configuration.environment.record_type != "environment"
        or pipeline.purpose != "deployment"
        or pipeline.repository_id != repository_id
        or pipeline.environment_id != configuration.environment.record_id
        or (pipeline.component_id is not None and pipeline.component_id not in {item.record_id for item in configuration.components})
    ):
        raise ValueError("Release pipeline differs from selected source or target")
    contract = pipeline.release_contract
    if contract is not None:
        sources = [
            item.record_revision
            for item in configuration.sources
            if item.record_type == "repository_commit" and item.record_id == source_repository_id
        ]
        if (
            len(sources) != 1
            or contract.baseline_revision != sources[0]
            or contract.connection_id != configuration.environment.source_connection_id
            or not set(contract.required_checks) <= {item.record_id for item in configuration.critical_suites}
            or pipeline.component_id is None
            or pipeline.component_id not in {item.record_id for item in configuration.components}
        ):
            raise ValueError("Release contract differs from selected source, suites or target")
    return pipeline.model_dump(mode="json")


def selected_pipeline(configuration, profile, repository_id, source_repository_id):
    if not isinstance(profile, dict) or not isinstance(profile.get("delivery"), dict):
        raise ValueError("Product delivery profile unavailable")
    pipelines = profile["delivery"].get("pipelines")
    environments = profile.get("environments")
    if not isinstance(pipelines, dict) or not isinstance(environments, dict):
        raise ValueError("Product pipeline or environment unavailable")
    pipeline = verified_pipeline(configuration, pipelines.get(configuration.pipeline.record_id), repository_id, source_repository_id)
    environment = environments.get(pipeline["environment_id"])
    if not isinstance(environment, dict):
        raise ValueError("Product release environment unavailable")
    if pipeline.get("release_contract") and environment.get("deployment_target") != pipeline["release_contract"]["resource_id"]:
        raise ValueError("Release contract differs from Product deployment target")
    return pipeline


def release_configuration_from_setup(setup: ReleaseAgentSetup, *, profile, repository, repository_resource_id, scope, revision):
    if not isinstance(profile, dict) or not isinstance(profile.get("delivery"), dict):
        raise ValueError("Product delivery profile unavailable")
    pipeline_data = profile["delivery"].get("pipelines", {}).get(setup.pipeline_id)
    pipeline = DeliveryPipeline.model_validate(pipeline_data)
    binding = repository["binding"]
    contract = pipeline.release_contract
    if (
        setup.target_environment_id is None
        or pipeline.environment_id != setup.target_environment_id
        or pipeline.repository_id != repository_resource_id
        or pipeline.component_id is None
        or contract is None
        or not binding.get("source_revision")
        or (setup.source_branch and setup.source_branch != binding.get("base_branch"))
    ):
        raise ValueError("Release setup differs from the enrolled source or target")
    reference = {
        "tenant_id": scope.tenant_id,
        "project_id": scope.project_id,
        "source_connection_id": contract.connection_id,
        "record_revision": str(revision),
    }

    def ref(record_type, record_id, record_revision=None):
        return {**reference, "record_type": record_type, "record_id": record_id, "record_revision": record_revision or reference["record_revision"]}

    return ReleaseAgent.model_validate(
        {
            "environment": ref("environment", setup.target_environment_id),
            "pipeline": ref("pipeline", setup.pipeline_id),
            "components": [ref("component", pipeline.component_id)],
            "sources": [ref("repository_commit", binding["repository_id"], binding["source_revision"])],
            "critical_suites": [ref("test_suite", check) for check in dict.fromkeys([*contract.required_checks, *setup.critical_checks])],
            "allow_repair": setup.allow_repair,
            "max_repair_attempts": setup.max_repair_attempts,
        }
    )


def validate_frozen_release_settings(frozen, *, selection, scope, repository):
    if (
        not isinstance(selection, dict)
        or set(selection) != {"configuration_revision"}
        or type(selection["configuration_revision"]) is not int
        or selection["configuration_revision"] < 1
        or not isinstance(scope, dict)
        or not isinstance(frozen, dict)
        or set(frozen) != {"configuration_revision", "configuration", "pipeline", "repository_resource_id"}
        or frozen["configuration_revision"] != selection["configuration_revision"]
        or not isinstance(repository, dict)
        or not isinstance(repository.get("binding"), dict)
    ):
        return False
    try:
        configuration = ReleaseAgent.model_validate(frozen["configuration"])
    except (ValidationError, TypeError, ValueError):
        return False
    if configuration.model_dump(mode="json") != frozen["configuration"]:
        return False
    references = [
        configuration.environment,
        configuration.pipeline,
        *configuration.components,
        *configuration.sources,
        *configuration.critical_suites,
    ]
    if any((ref.tenant_id, ref.project_id) != (scope.get("tenant_id"), scope.get("project_id")) for ref in references):
        return False
    binding = repository["binding"]
    matches = [ref for ref in configuration.sources if ref.record_type == "repository_commit" and ref.record_id == binding.get("repository_id")]
    if len(matches) != 1 or re.fullmatch(r"[a-f0-9]{40}", matches[0].record_revision) is None:
        return False
    if binding.get("source_revision") and binding["source_revision"] != matches[0].record_revision:
        return False
    try:
        return (
            verified_pipeline(configuration, frozen["pipeline"], frozen["repository_resource_id"], binding.get("repository_id")) == frozen["pipeline"]
        )
    except (ValidationError, TypeError, ValueError, KeyError):
        return False


async def freeze_release_supervision(db, *, reference, scope, principal):
    from sqlalchemy import select

    from src.orchestration.models import OrchestrationFlow, OrchestrationNode
    from src.orchestration.supervisor import live_scope
    from src.orchestration.supervisor_models import FlowSupervisor

    if (
        not isinstance(reference, dict)
        or set(reference) != {"flow_id", "node_id"}
        or any(not isinstance(value, str) or len(value) != 36 for value in reference.values())
        or scope is None
        or not principal.startswith("human:")
    ):
        raise TaskAdmissionError("release_supervision_unavailable", 403)
    flow = await db.scalar(select(OrchestrationFlow).where(OrchestrationFlow.org_id == scope.tenant_id, OrchestrationFlow.id == reference["flow_id"]))
    node = await db.scalar(
        select(OrchestrationNode).where(
            OrchestrationNode.org_id == scope.tenant_id,
            OrchestrationNode.flow_id == reference["flow_id"],
            OrchestrationNode.id == reference["node_id"],
        )
    )
    setting = await db.scalar(select(FlowSupervisor).where(FlowSupervisor.org_id == scope.tenant_id, FlowSupervisor.flow_id == reference["flow_id"]))
    if (
        flow is None
        or node is None
        or setting is None
        or (flow.product_id, flow.project_id) != (scope.product_id, scope.project_id)
        or setting.owner_id != principal.removeprefix("human:")
        or not setting.enabled
        or node.state not in {"running", "awaiting_merge"}
        or node.attempts < 1
    ):
        raise TaskAdmissionError("release_supervision_unavailable", 403)
    admission = await live_scope(db, flow, setting)
    if admission is None:
        raise TaskAdmissionError("release_supervision_unavailable", 403)
    return {
        **reference,
        "attempt": node.attempts,
        "setting_revision": setting.revision,
        "plan_version": admission.plan_version,
    }


async def freeze_release_settings(db, *, scope, selection, repository):
    if scope is None:
        raise TaskAdmissionError("release_scope_required", 422)
    product = await db.get(Product, (scope.tenant_id, scope.product_id))
    project = await db.get(Project, (scope.tenant_id, scope.project_id))
    if product is None or project is None or product.archived_at or project.archived_at:
        raise TaskAdmissionError("release_scope_unavailable", 403)
    if not isinstance(project.configuration, dict):
        raise TaskAdmissionError("release_configuration_unavailable", 422)
    binding = repository.get("binding", {}) if isinstance(repository, dict) else {}
    matches = [
        source
        for source, _ in await product_bindings(db, product)
        if source.kind == "repository"
        and source.provider == binding.get("provider")
        and source.native_id == binding.get("repository_id")
        and source.status == "healthy"
    ]
    if len({resource_id(source) for source in matches}) != 1:
        raise TaskAdmissionError("release_repository_unavailable", 409)
    repository_resource_id = resource_id(matches[0])
    try:
        if "release_agent_setup" in project.configuration:
            setup = ReleaseAgentSetup.model_validate(project.configuration["release_agent_setup"])
            configuration = release_configuration_from_setup(
                setup,
                profile=product.profile_configuration,
                repository=repository,
                repository_resource_id=repository_resource_id,
                scope=scope,
                revision=product.revision,
            )
        else:
            configuration = ReleaseAgent.model_validate(project.configuration["release_agent"])
    except (KeyError, ValidationError, TypeError, ValueError, AttributeError):
        raise TaskAdmissionError("release_configuration_unavailable", 422) from None
    try:
        pipeline = selected_pipeline(configuration, product.profile_configuration, repository_resource_id, binding.get("repository_id"))
    except (ValidationError, TypeError, ValueError, KeyError):
        raise TaskAdmissionError("release_pipeline_unavailable", 422) from None
    if pipeline.get("release_contract") is None:
        raise TaskAdmissionError("release_pipeline_unavailable", 422)
    frozen = {
        "configuration_revision": product.revision,
        "configuration": configuration.model_dump(mode="json"),
        "pipeline": pipeline,
        "repository_resource_id": repository_resource_id,
    }
    if not validate_frozen_release_settings(frozen, selection=selection, scope=asdict(scope), repository=repository):
        raise TaskAdmissionError("release_configuration_mismatch", 409)
    return frozen
