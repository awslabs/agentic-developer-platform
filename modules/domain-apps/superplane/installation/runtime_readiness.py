"""Compose installed-worker proof with authenticated, non-admitting profile checks."""

import copy
import re

import httpx

from .config import LABEL, Refusal, require


def prepare_rollout(installer):
    from . import adapter_staging, lifecycle_worker

    if (
        not lifecycle_worker.enabled(installer.env)
        or "rollout" in installer.receipt["completed"]
        or installer.receipt.get("stage") == "rollout"
    ):
        return
    worker = next(
        doc
        for doc in installer.docs
        if doc["kind"] == "ScaledJob"
        and doc["metadata"]["name"] == "superplane-paid-worker"
    )
    current = installer.existing(worker)
    require(
        current is not None
        and current["metadata"].get("labels", {}).get(LABEL) == installer.owner,
        "Scoped promotion requires an existing owned paid worker",
    )
    if (
        current["metadata"].get("annotations", {}).get("autoscaling.keda.sh/paused")
        == "true"
    ):
        return
    installer.phase(
        "adapter-successor-quiescence",
        lambda: adapter_staging.require_quiescent(installer),
    )
    installer.phase(
        "adapter-successor-disable",
        lambda: adapter_staging.restore_disabled(installer),
    )


def restore_activation(installer):
    if not installer.env.get("api_adapters"):
        return False
    from . import adapter_staging, lifecycle_worker
    from .api_adapters import project

    state = installer.receipt.get("adapter_stage", {}).get("state")
    recovering = installer.recovery_journal is not None and installer.receipt.get(
        "recovery_attempt"
    )
    if state in {"activation-pending", "disabled-restore-pending"}:
        require(
            recovering,
            "Interrupted adapter activation requires explicit adapter recovery",
        )
        installer.phase(
            "adapter-disabled-recovery",
            lambda: adapter_staging.restore_disabled(installer),
        )
        state = installer.receipt["adapter_stage"]["state"]
    if state not in {"activated-awaiting-full-verification", "activated-and-verified"}:
        return False
    prepared = copy.deepcopy(installer.docs)
    project(installer.env, installer.docs, active=True)
    if lifecycle_worker.enabled(installer.env):
        active = {
            (doc["kind"], doc["metadata"]["name"]): doc
            for doc in lifecycle_worker.worker_documents(installer, active=True)
        }
        installer.docs = [
            active.get((doc["kind"], doc["metadata"]["name"]), doc)
            for doc in installer.docs
        ]
    if state == "activated-awaiting-full-verification":
        try:
            installer.phase(
                "adapter-active-verification",
                lambda: adapter_staging.verify_active(installer),
            )
        except Refusal:
            if not recovering:
                raise
            installer.docs = prepared
            installer.phase(
                "adapter-disabled-recovery",
                lambda: adapter_staging.restore_disabled(installer),
            )
            return False
    return True


def activate(installer, token):
    if not installer.env.get("api_adapters"):
        return
    if (
        installer.control_plane_only
        and installer.env.get("paid_worker", {}).get("mode") != "native-lifecycle"
    ):
        return
    from . import adapter_staging

    installer.phase(
        "adapter-stage-quiescence", lambda: adapter_staging.require_quiescent(installer)
    )
    installer.phase(
        "adapter-stage-verification", lambda: adapter_staging.verify(installer, token)
    )
    installer.phase("adapter-activation", lambda: adapter_staging.activate(installer))
    installer.phase(
        "adapter-active-verification", lambda: adapter_staging.verify_active(installer)
    )


def observe(installer):
    installer.receipt["private_verification"].pop("runtime_eligibility", None)
    installer.receipt["private_verification"]["workspace_execution_ready"] = False
    if installer.control_plane_only or not installer.env.get("paid_worker"):
        return
    result = installer.json(
        installer.kube(
            "exec",
            "deployment/superplane-api",
            "-n",
            installer.env["namespace"],
            "--",
            "python",
            "-m",
            "app.installation",
            "readiness",
            "--org-id",
            installer.env["org_id"],
        )
    )
    proof = result.get("runtime_eligibility")
    profiles = installer.receipt.get("controller_profiles", {})
    if (
        result.get("release_id") != installer.release
        or result.get("source_revision") != installer.lock["source_revision"]
        or result.get("domain_auth_enforced") is not True
        or not isinstance(proof, dict)
        or proof.get("organization_id") != installer.env["org_id"]
        or proof.get("worker_image_digest")
        != installer.lock["images"].get("superplane-paid-worker")
        or not proof.get("worker_image_digest")
        or proof.get("worker_state") != "executable"
        or proof.get("checks")
        != {"operation_runtime": True, "producer": True, "installed_worker": True}
        or profiles.get("validated") is not True
    ):
        return
    installer.receipt["private_verification"]["runtime_eligibility"] = {
        **proof,
        "release_id": installer.release,
        "source_revision": installer.lock["source_revision"],
        "profiles_sha256": profiles["sha256"],
    }


def verify(installer, base, token):
    private = installer.receipt["private_verification"]
    proof = private.get("runtime_eligibility")
    if not proof:
        return
    profiles = installer.env["controller_profiles"]["tenants"][installer.env["org_id"]][
        "workspaces"
    ].get(installer.env["workspace_id"], {})
    observed = []
    for kind, suffix in (
        ("serving", "deployment-profiles"),
        ("batch", "batch-profiles"),
    ):
        expected = {
            name: value
            for name, value in profiles.items()
            if value["workload"]["kind"] == kind
        }
        if not expected:
            continue
        response = httpx.get(
            base + f"/workspaces/{installer.env['workspace_id']}/{suffix}",
            headers={"Authorization": "Bearer " + token},
            timeout=20,
            follow_redirects=False,
        )
        require(
            response.status_code == 200
            and response.headers.get("X-Superplane-Release") == installer.release,
            "Authenticated runtime eligibility is unavailable for this release",
        )
        catalog = response.json()
        require(
            isinstance(catalog, dict)
            and catalog.get("can_submit") is True
            and catalog.get("workspace_id") == installer.env["workspace_id"]
            and isinstance(catalog.get("profiles"), list),
            "Authenticated caller, target or runtime profile is not eligible",
        )
        available = {
            item.get("profile_id"): item
            for item in catalog["profiles"]
            if isinstance(item, dict)
        }
        require(
            all(
                name in available
                and available[name].get("image") == profile["workload"]["image"]
                for name, profile in expected.items()
            ),
            "Authenticated runtime profiles differ from the installed release",
        )
        observed.extend(sorted(expected))
    require(bool(observed), "No installed target runtime profile is available")
    installer.receipt["verification"].update(
        workspace_execution_ready=True,
        target_eligibility={
            "release_id": installer.release,
            "source_revision": installer.lock["source_revision"],
            "organization_id": installer.env["org_id"],
            "workspace_id": installer.env["workspace_id"],
            "cluster_id": installer.env["cluster_id"],
            "profiles_sha256": proof["profiles_sha256"],
            "profiles": observed,
            "non_admitting": True,
        },
    )
    private["workspace_execution_ready"] = True


def require_evidence(value, environment):
    private = value.get("private_verification", {}).get("runtime_eligibility")
    target = value.get("verification", {}).get("target_eligibility")
    require(
        isinstance(private, dict)
        and isinstance(target, dict)
        and all(
            proof.get("release_id") == value["release_id"]
            and proof.get("source_revision") == value["source_revision"]
            and proof.get("organization_id") == environment["org_id"]
            for proof in (private, target)
        )
        and private.get("worker_image_digest")
        == value["images"].get("superplane-paid-worker")
        and bool(private.get("worker_image_digest"))
        and private.get("worker_state") == "executable"
        and private.get("checks")
        == {"operation_runtime": True, "producer": True, "installed_worker": True}
        and re.fullmatch(r"[a-f0-9]{64}", str(private.get("profiles_sha256")))
        and target.get("profiles_sha256") == private["profiles_sha256"]
        and target.get("workspace_id") == environment.get("workspace_id")
        and target.get("cluster_id") == environment.get("cluster_id")
        and target.get("non_admitting") is True
        and isinstance(target.get("profiles"), list)
        and bool(target["profiles"]),
        "Release target/runtime readiness is incomplete; recover the original attempt",
    )
