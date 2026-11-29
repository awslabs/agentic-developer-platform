"""One journaled GitLab merge after current-head CI and native rules pass."""

from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException

from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import ProviderUnavailableError
from src.agentauth.task_gitlab_connection import merge_client
from src.agentauth.task_gitlab_publication import assigned
from src.agentauth.task_gitlab_source import SHA
from src.agentauth.task_publication_target import observed_branch
from src.agentauth.task_repository_publication import publication_url
from src.agentauth.task_repository_scope import require
from src.orchestration.gitlab_merge import GitlabMergeObserver
from src.orchestration.merge_evidence import EvidenceUnavailableError, evaluate_observation, evaluate_required_checks


async def advance(
    *, db, tenant, plan, attempted, prior, authorize, claim, record, authorize_read=None, provider_client=None, effect_fence=None, actor=None
):
    binding, publication = plan["repository"]["binding"], plan["publication"]
    phase = plan.get("publication_operation_id")
    require(publication.get("publication_operation_id") == phase)
    head, number = publication["head_revision"], publication["number"]
    name = observed_branch(plan["task_id"], publication, plan["repository"], phase)
    require(publication.get("provider") == "gitlab" and publication.get("url") == publication_url(binding, number))
    method, claimed, ci = (prior or {}).get("method"), False, None

    def result(state, reasons=(), **extra):
        return {
            "state": state,
            "head_revision": head,
            "reason_codes": list(reasons),
            "observed_at": datetime.now(UTC).isoformat(),
            **({"method": method} if method else {}),
            **({"ci": ci} if ci else {}),
            **extra,
        }

    async def save(status):
        return await record(status, after_attempt=attempted or claimed)

    try:
        async with merge_client(
            db=db, tenant=tenant, binding=binding, actor=actor, reauthorize=authorize_read or authorize, provider_client=provider_client
        ) as api:

            async def read():
                pull = await api.merge_request(number)
                assigned(pull, binding, name)
                require(pull["sha"] == head, "Validated Task GitLab head changed")
                return pull

            async def reconcile(pull):
                if pull["state"] == "merged":
                    commit = pull.get("merge_commit_sha") or pull.get("squash_commit_sha")
                    if not isinstance(commit, str) or not SHA.fullmatch(commit):
                        return await save(result("outcome_unknown", ["merge_receipt_unavailable"]))
                    return await save(result("merged", merge_commit=commit))
                return await save(
                    result(
                        "blocked" if pull["state"] == "closed" else "outcome_unknown",
                        ["pr_closed" if pull["state"] == "closed" else "merge_outcome_unconfirmed"],
                    )
                )

            pull = await read()
            if attempted or pull["state"] == "merged":
                return await reconcile(pull)
            identity = SimpleNamespace(
                pr_number=number,
                provider_pr_node_id=str(pull["id"]),
                provider_repository_id=int(binding["repository_id"]),
                repo=binding["repository"],
            )

            async def eligibility():
                nonlocal ci
                await authorize()
                api.observations.clear()
                observation = await GitlabMergeObserver(api).observe(identity)
                require(
                    observation.head_sha == head and observation.base_ref == binding["base_branch"], "Validated Task GitLab head or target changed"
                )
                require(not plan.get("amendment"), "GitLab Task amendment is not supported")
                checks, _ = evaluate_required_checks(observation)
                ci = {
                    "head_revision": head,
                    "state": "passed" if not checks else "pending" if all(r.value == "required_check_pending" for r in checks) else "blocked",
                    "reason_codes": [r.value for r in checks],
                }
                return evaluate_observation(observation)

            decision = await eligibility()
            if not decision.eligible:
                return await save(result(decision.state.value, [reason.value for reason in decision.reasons]))
            observation = decision.observation
            method = next(name for name in ("merge", "squash") if name in observation.requirements.allowed_merge_methods)
            fresh = await eligibility()
            require(
                fresh.eligible and fresh.observation.base_sha == observation.base_sha and fresh.observation.requirements == observation.requirements,
                "GitLab Task merge eligibility changed",
            )
            await authorize()
            claimed = await claim(
                result("outcome_unknown", ["merge_outcome_unconfirmed"]),
                {
                    "head_revision": head,
                    "base_revision": observation.base_sha,
                    "pr_node_id": str(pull["id"]),
                    "method": method,
                    "evidence": [source.payload_sha256 for source in fresh.observation.sources],
                },
            )
            if not claimed:
                return await record(None)
            if effect_fence is not None:
                await effect_fence()
            # GitLab enforces its native rules and the exact reviewed head.
            await api.request(
                "PUT",
                f"/merge_requests/{number}/merge",
                body={"sha": head, "squash": method == "squash", "auto_merge": False, "should_remove_source_branch": False},
            )
            return await reconcile(await read())
    except HTTPException as error:
        if error.status_code == 404:
            raise
        return await save(result("outcome_unknown" if attempted or claimed else "blocked", ["merge_authority_unavailable"]))
    except EvidenceUnavailableError as error:
        return await save(result("blocked", [error.reason.value]))
    except ProviderUnavailableError:
        return await save(result("outcome_unknown", ["provider_unavailable"]))
    except OperationRefusedError:
        return await save(result("outcome_unknown" if attempted or claimed else "blocked", ["merge_scope_or_eligibility_changed"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        return await save(result("outcome_unknown" if attempted or claimed else "blocked", ["merge_evidence_unavailable"]))
