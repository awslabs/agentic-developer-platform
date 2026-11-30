"""Admit a pinned PR/MR review before deployment using current Product authority."""

import json
import re
from hashlib import sha256
from urllib.parse import quote, urlsplit

from botocore.config import Config
from l5_services.devops.code_review_configuration import CodeReviewSettings
from l5_services.devops.code_risk import CONTRACT, effective_depth, validate_selection
from l5_services.devops.gitlab_provider import target_url
from l5_services.devops.release_prerequisites import INDEXING_UNAVAILABLE, release_eligible
from starlette.concurrency import run_in_threadpool

from src.auth.l5_delegation import issue_l5_work_delegation
from src.internal.l5_devops_policy import space_arn
from src.l5_devops_gitlab_setup import verified_setup
from src.l5_devops_reads import gitlab_source, unavailable
from src.products.gitlab_snapshots import blob_bytes
from src.products.l5_admission_capture import GatewayAdmissionSourceClient
from src.shared.models.vault import CredentialServiceDelegation, UserCredential


async def read_change(backend, product_id, project_id, options, selected, native, space_id, *, native_binding):
    """The MR's real comparison and target-side policy determine admissibility."""
    if selected.provider != "gitlab":
        raise unavailable("code_review_provider_unqualified", "This on-demand contract currently qualifies managed GitLab merge requests.")
    if selected.repository_ref.model_dump() != options["repository_ref"]:
        raise unavailable("code_review_source_changed", "Save the selected candidate repository before requesting review.")
    number = options["code_review"]["change_number"]
    if selected.change_number is not None and number != selected.change_number:
        raise unavailable("code_review_change_changed", "Select the merge request saved in this setup.")
    expected_depth = options["code_review"]["review_depth"]
    if expected_depth != selected.review_depth:
        raise unavailable("code_review_depth_changed", "The requested review depth differs from the saved setup.")
    origin = target_url(selected.native_endpoint)
    async with gitlab_source(backend, product_id, project_id, options["repository_ref"]) as (repo, read, binding, connection):
        mr = await read(f"merge_requests/{number}")
        diff = mr.get("diff_refs") or {}
        if (
            mr.get("iid") != number
            or mr.get("state") != "opened"
            or mr.get("source_project_id") != repo["id"]
            or mr.get("target_project_id") != repo["id"]
            or diff.get("base_sha") != options["base_revision"]
            or diff.get("head_sha") != options["head_revision"]
            or mr.get("sha") != options["head_revision"]
            or not isinstance(mr.get("target_branch"), str)
            or not mr["target_branch"]
            or mr.get("web_url") != repo["web_url"] + f"/-/merge_requests/{number}"
        ):
            raise unavailable("code_review_change_unverified", "Select an open merge request with these exact base and candidate commits.")
        base = await read("repository/commits/" + options["base_revision"])
        target = await read("repository/branches/" + quote(mr["target_branch"], safe=""))
        target_revision = (target.get("commit") or {}).get("id")
        if base.get("id") != options["base_revision"] or not re.fullmatch(r"[a-f0-9]{40}", str(target_revision)):
            raise unavailable("code_review_base_unverified", "The merge request comparison base or target branch could not be verified.")
        policy = await read("repository/files/.aws-code-review.yaml", params={"ref": target_revision})
        if policy.get("file_path") != ".aws-code-review.yaml" or policy.get("commit_id") != target_revision:
            raise unavailable("code_review_depth_policy_unverified", "Read the review-depth policy from the current target branch.")
        raw, _ = blob_bytes(policy, limit=65536, digest_field="blob_id")
        try:
            depth = {**effective_depth(raw, target_branch=mr["target_branch"]), "revision": target_revision}
        except ValueError as error:
            raise unavailable(str(error), "Set an explicit supported review depth in the target branch's .aws-code-review.yaml.") from None
        if depth["effective_depth"] != expected_depth:
            raise unavailable("code_review_depth_changed", "The target branch's review-depth policy differs from the selected depth.")
        setup_proof = await verified_setup(backend, product_id, project_id, native_binding, selected, repo, connection, native)
        if setup_proof["native_space_id"] != space_id:
            raise unavailable("code_review_setup_unverified", "The original setup belongs to a different native Agent Space.")
        association = (await run_in_threadpool(native.get_association, agentSpaceId=space_id, associationId=selected.association_id)).get(
            "association"
        ) or {}
        expected_configuration = {
            "gitlab": {"projectId": str(repo["id"]), "projectPath": repo["path_with_namespace"], "instanceIdentifier": urlsplit(origin).hostname}
        }
        if (
            association.get("agentSpaceId") != space_id
            or association.get("associationId") != selected.association_id
            or association.get("serviceId") != selected.registration_id
            or association.get("configuration") != expected_configuration
        ):
            raise unavailable(
                "code_review_association_unverified", "Verify the exact Product repository association in the selected AWS Agent Space."
            )
        review = {
            "contract": CONTRACT,
            "provider": "gitlab",
            "repository": repo["path_with_namespace"],
            "hostname": urlsplit(origin).hostname,
            "change_number": number,
            "base_revision": options["base_revision"],
            "head_revision": options["head_revision"],
            "target_revision": target_revision,
            "target_branch": mr["target_branch"],
            "source_branch": mr["source_branch"],
            "requested_depth": expected_depth,
            "effective_depth": depth["effective_depth"],
            "depth_policy": depth,
            "reference_url": mr["web_url"],
            "source_binding_id": binding.id,
            "source_binding_revision": binding.revision,
            "source_binding_generation": binding.generation,
            "setup_proof": setup_proof,
        }
        if not validate_selection(review, options, association):
            raise unavailable("code_review_native_eligibility_unverified", "Verify the saved repository switches and current merge request.")
        # Re-read after all provider checks: an edit cannot be admitted halfway through.
        after = await read(f"merge_requests/{number}")
        after_target = await read("repository/branches/" + quote(mr["target_branch"], safe=""))
        if any(after.get(key) != mr.get(key) for key in ("sha", "diff_refs", "target_branch", "source_branch", "state")) or (
            (after_target.get("commit") or {}).get("id") != target_revision
        ):
            raise unavailable("code_review_change_changed", "The merge request or target branch changed during admission.")
        return review, association


async def admit(service, run_input, verified, version):
    backend = service.backend
    scope = verified["scope"]
    configuration, current = await service.current(scope["product_id"], scope["project_id"])
    if current.revision != version.revision or current.hash != version.hash:
        raise unavailable("stale_revision", "Refresh the code-review setup before running.")
    binding = await service.binding(configuration, current, verified["binding_id"])
    options = run_input["devops_input"]
    if any(not re.fullmatch(r"[a-f0-9]{40}", str(options.get(key, ""))) for key in ("base_revision", "head_revision")):
        raise unavailable("release_source_selection_invalid", "Select immutable base and candidate Git commits.")
    selected = CodeReviewSettings.model_validate((current.settings.get("devops") or {}).get("code_review"))
    head = options["repository_ref"]
    sources = [{**head, "record_revision": options["base_revision"]}, head]
    parent = await backend.db.get(CredentialServiceDelegation, verified["delegation_id"], populate_existing=True)
    if (
        parent is None
        or not isinstance(parent.execution_scope, dict)
        or any(source not in parent.sources or source not in current.settings.get("source_refs", []) for source in sources)
    ):
        raise unavailable("release_source_consent_required", "Authorize the current setup with both exact base and candidate sources.")
    provider = await service.selected_provider(binding, integration=True, permission=True)
    native = service.native(provider)
    review, association = await read_change(
        backend, scope["product_id"], scope["project_id"], options, selected, native, binding.native_resource_ref["record_id"], native_binding=binding
    )
    resource = space_arn(binding)
    permission = await run_in_threadpool(
        provider.client("iam", config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 0})).simulate_principal_policy,
        PolicySourceArn=binding.provider_identity["role_arn"],
        ActionNames=["aidevops:CreateBacklogTask"],
        ResourceArns=[resource],
    )
    evaluations = permission.get("EvaluationResults") or []
    if (
        permission.get("IsTruncated")
        or len(evaluations) != 1
        or evaluations[0].get("EvalActionName") != "aidevops:CreateBacklogTask"
        or evaluations[0].get("EvalResourceName") != resource
        or evaluations[0].get("EvalDecision") != "allowed"
        or evaluations[0].get("MissingContextValues")
    ):
        raise unavailable("release_task_permission_denied", "Grant CreateBacklogTask on the selected DevOps space to the connection role.")
    proof = {"review": review, "association": association, "permission": evaluations[0]}
    proof_hash = sha256(json.dumps(proof, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()
    eligibility = {
        "status": "ready",
        "task_permission": "allowed",
        "permission_action": "CreateBacklogTask",
        "permission_space_id": binding.native_resource_ref["record_id"],
        "repository_ref": head,
        "base_revision": options["base_revision"],
        "head_revision": options["head_revision"],
        "source_indexing": dict(INDEXING_UNAVAILABLE),
        "source_indexed": None,
        "indexed_revisions": [],
        "native_association": association,
        "association_id": selected.association_id,
        "code_review": review,
        "eligibility_ref": {**head, "record_type": "native_eligibility", "record_id": f"mr-{review['change_number']}", "record_revision": proof_hash},
        "reference_id": str(review["change_number"]),
        "reference_url": review["reference_url"],
    }
    if not release_eligible(options, eligibility, scope, binding.connection_ref, binding.native_resource_ref):
        raise unavailable("code_review_native_eligibility_unverified", "Current review eligibility could not be proved.")
    credential = await backend.db.get(UserCredential, binding.connection_ref["record_id"], populate_existing=True)
    child = await issue_l5_work_delegation(
        backend.db,
        backend.actor,
        parent,
        credential,
        binding,
        binding.connection_ref,
        sources,
        "release_readiness",
        current.settings["limits"]["deadline_seconds"],
        backend.admission_operation,
        backend.admission_key,
        previous_id=backend.previous_delegation_id,
    )
    admitted = {
        **verified,
        "delegation_id": child.id,
        "delegation_version": child.revision,
        "trigger": {**verified["trigger"], "source_refs": sources},
        "release_eligibility": eligibility,
        "adapter_revision": CONTRACT,
        "max_bytes": 6 * 1024 * 1024,
        "max_files": 1000,
    }
    source_client = GatewayAdmissionSourceClient(
        backend.db, backend.actor, child.id, admitted, backend.admission_operation, backend.admission_key, service_id="devops"
    )
    return {
        "eligibility": eligibility,
        "source_client": source_client,
        "verified": admitted,
        "max_bytes": admitted["max_bytes"],
        "max_files": admitted["max_files"],
    }
