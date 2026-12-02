"""Scan an exact retained repair candidate without changing shared Product pins."""

from copy import deepcopy

from l5_services.security_remediation import inspect

from src.auth import l5_continuum_scope as continuum
from src.l5_security_remediation_readiness import ensure_ready


async def start(backend, product_id, project_id, result_id, artifact_id, receipt, original, journal, *, attempt_id=None):
    from src.l5_security_remediation_rescan import (
        conflict,
        digest,
        initial_state,
        new_consent,
        retained_run,
        retire_original_consent,
    )

    plan = receipt["rescan_plan"]
    ref = continuum.selector(result_id, artifact_id, attempt_id, plan)
    workflow = await journal.read()
    if workflow.get("mode") != continuum.MODE or any(name in workflow for name in ("source", "profile")):
        raise conflict("remediation_rescan_mode_changed", "A retained source transition cannot become detached verification.")
    if workflow.get("run_input"):
        existing = await retained_run(backend, product_id, project_id, plan, workflow["run_input"])
        if existing is not None:
            return await inspect(
                await backend.result_store(product_id, project_id, "security"),
                result_id,
                artifact_id,
                candidate_run_id=existing.run_id,
                attempt_id=attempt_id,
            )
    initial = workflow.get("initial")
    if initial is None:
        # Reuse original identity/policy/trigger checks. Discard the old path's
        # proposed settings and project transition; nothing here writes them.
        checked = await initial_state(backend, product_id, project_id, original, plan)
        _, version = await backend.current(product_id, project_id, "security")
        initial = {
            k: checked[k]
            for k in (
                "plan_sha256",
                "source_binding_id",
                "source_binding_generation",
                "configuration_id",
                "configuration_revision",
                "configuration_hash",
            )
        }
        if checked.get("continuum_target"):
            initial["continuum_target"] = checked["continuum_target"]
        initial["desired_settings"] = deepcopy(version.settings)
        initial[continuum.CONSENT] = continuum.selection(initial, plan, original.input["sources"][0], ref)
        initial = await journal.once("initial", initial)
    if initial["plan_sha256"] != digest(plan):
        raise conflict("remediation_publication_changed", "The retained verification plan cannot be replaced.")
    await continuum.resolve(
        backend.db, tenant_id=backend.actor.org_id, product_id=product_id, project_id=project_id, owner_id=backend.actor.user_id, ref=ref
    )
    await retire_original_consent(backend, product_id, project_id, original, journal)
    configuration = await journal.once("configuration", {"revision": initial["configuration_revision"], "hash": initial["configuration_hash"]})
    _, version = await backend.current(product_id, project_id, "security")
    if (version.revision, version.hash) != (configuration["revision"], configuration["hash"]):
        raise conflict("remediation_configuration_changed", "The unchanged Security configuration must still match the verification plan.")
    from src.l5_security_rescan_authorization import retire

    await retire(backend, product_id, project_id, journal)
    readiness = await ensure_ready(backend, product_id, project_id, plan, journal)
    if readiness is not True:
        return {**receipt, **readiness}
    await new_consent(backend, product_id, project_id, plan, journal)
    run_input = await journal.once(
        "run_input",
        {
            "service_id": "security",
            "configuration_revision": configuration["revision"],
            "binding_id": plan["binding_id"],
            "capability": "vulnerability_remediation",
            "sources": [plan["source_ref"]],
            continuum.CONSENT: ref,
        },
    )
    run = await retained_run(backend, product_id, project_id, plan, run_input)
    if run is None:
        from src.l5_continuation_context import fence

        await fence(backend.db)
        run = await backend.submit(product_id, project_id, "security", run_input, plan["idempotency_key"])
    await journal.once("run", {"run_id": run.run_id})
    return await inspect(
        await backend.result_store(product_id, project_id, "security"), result_id, artifact_id, candidate_run_id=run.run_id, attempt_id=attempt_id
    )
