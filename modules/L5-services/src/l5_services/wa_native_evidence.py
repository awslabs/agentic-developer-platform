"""Match installed WA results and comparisons to read-only native responses."""

import base64
import re

from l5_services.installed_release_probe import ReleaseProofError, require
from l5_services.wa_portability import verify_portable_configurations


def verify_portable_native_reviews(cases, fixture, read):
    try:
        release = verify_portable_configurations(cases)
    except ValueError as error:
        raise ReleaseProofError("wa_native_configuration_invalid") from error
    pinned = {
        "wheel": fixture.wheel_sha256,
        "worker": base64.b64decode(fixture.worker_code_sha256, validate=True).hex(),
        "schema": fixture.schema_sha256,
        "gateway": fixture.gateway_image_digest,
        "frontend": fixture.frontend_asset_sha256,
        "cli": fixture.cli_manifest_sha256,
    }
    require(release == pinned, "wa_native_release_changed")
    for case in cases:
        result = case.get("result")
        scope = result.get("scope") if isinstance(result, dict) else None
        architecture = case["architecture"]
        require(scope == {"tenant_id": architecture["tenant_id"],
                          "project_id": architecture["project_id"]}, "wa_native_configuration_scope_changed")
    return verify_native_reviews(cases, fixture, read)


def verify_native_reviews(cases, fixture, read):
    require(isinstance(cases, list) and len(cases) == 2, "wa_native_two_projects_required")
    region = fixture.queue_arn.split(":")[3]
    profile_prefix = f"arn:aws:wellarchitected:{region}:{fixture.account_id}:profile/"
    recommendation_prefix = f"arn:aws:wellarchitected:{region}:{fixture.account_id}:recommendation/"
    identities = set()
    for case in cases:
        require(isinstance(case, dict) and case.get("project_kind") == "non_adp", "wa_native_non_adp_required")
        native, result, source = (case.get(name) for name in ("native_job_ref", "result", "source_receipt"))
        require(all(isinstance(part, dict) for part in (native, result, source)), "wa_native_receipts_missing")
        scope = result.get("scope")
        require(isinstance(scope, dict) and all(isinstance(scope.get(name), str) and scope[name]
                                               for name in ("tenant_id", "project_id")), "wa_native_scope_missing")
        profile, generation_id = native.get("profile_arn"), native.get("generation_id")
        require(isinstance(profile, str) and profile.startswith(profile_prefix)
                and isinstance(generation_id, str) and generation_id
                and native.get("tenant_id") == scope["tenant_id"]
                and native.get("project_id") == scope["project_id"]
                and result.get("native_job_ref") == native
                and result.get("revision") == 2
                and result.get("kind") == "well_architected_result"
                and result.get("review_mode") == "source_only", "wa_native_identity_changed")
        identity = (scope["tenant_id"], scope["project_id"], profile, generation_id)
        require(identity not in identities, "wa_native_generation_reused")
        identities.add(identity)
        architecture, goal = case.get("architecture"), case.get("goal")
        require(isinstance(architecture, dict) and isinstance(goal, dict)
                and architecture.get("tenant_id") == goal.get("tenant_id") == scope["tenant_id"]
                and architecture.get("project_id") == goal.get("project_id") == scope["project_id"]
                and goal.get("record_id") in result.get("goals", []), "wa_native_goals_changed")
        archive_sha256 = source.get("archive_sha256")
        require(source.get("architecture") == architecture and source.get("native_job_ref") == native
                and source.get("provider_coverage") == "verified"
                and isinstance(archive_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", archive_sha256),
                "wa_native_source_unverified")
        generation = read("wellarchitected", "get-agent-recommendation-generation",
                          "--profile-arn", profile, "--generation-id", generation_id)
        context = generation.get("additionalContext")
        require(generation.get("id") == generation_id and generation.get("profileArn") == profile
                and generation.get("status") == "COMPLETED"
                and isinstance(context, dict)
                and isinstance(context.get("sourceArchive"), dict)
                and context["sourceArchive"].get("sha256") == archive_sha256,
                "wa_native_generation_unverified")
        recommendations = result.get("recommendations")
        require(isinstance(recommendations, list) and 1 <= len(recommendations) <= 20,
                "wa_native_recommendations_missing")
        seen = set()
        for recommendation in recommendations:
            require(isinstance(recommendation, dict), "wa_native_recommendation_unverified")
            arn = recommendation.get("native_id")
            comparison = recommendation.get("comparison")
            require(isinstance(arn, str) and arn.startswith(recommendation_prefix)
                    and arn not in seen and recommendation.get("generation_id") == generation_id
                    and isinstance(comparison, dict)
                    and comparison.get("status") in {"supported", "contradicted"}
                    and isinstance(comparison.get("citations"), list) and comparison["citations"],
                    "wa_native_comparison_unverified")
            seen.add(arn)
            require(all(isinstance(citation, dict) and citation.get("source_ref") == architecture
                        and isinstance(citation.get("quote"), str) and citation["quote"]
                        and isinstance(citation.get("sha256"), str)
                        and re.fullmatch(r"[0-9a-f]{64}", citation["sha256"])
                        for citation in comparison["citations"]), "wa_native_citation_unverified")
            detail = read("wellarchitected", "get-agent-recommendation", "--recommendation-arn", arn)
            require(detail.get("recommendationArn") == arn
                    and detail.get("profileArn") == profile
                    and detail.get("generationId") == generation_id
                    and detail.get("title") == recommendation.get("title")
                    and isinstance(detail.get("sources"), list) and detail["sources"],
                    "wa_native_recommendation_unverified")
    return identities
