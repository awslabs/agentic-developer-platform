"""Merge only a journaled, validated Task PR under fresh Product authority.

The model receives no merge tool or credential. This adapter reuses the delivery
engine's complete GitHub rule/check observer and its exact-head merge transport.
An attempted operation is reconciled, never blindly issued a second time.
"""

import re
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
from fastapi import HTTPException

from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import GitHubProvider, ProviderUnavailableError
from src.agentauth.task_publication_target import observed_branch
from src.agentauth.task_repository_source import SourceAssignment, authorize_source_connection
from src.orchestration.merge_evidence import READ_PERMISSIONS, EvidenceUnavailableError, GitHubMergeObserver, evaluate_observation


class ConcurrentAttemptError(Exception):
    """Another request already owns the only provider write."""


async def advance(
    *, db, tenant, plan, attempted, prior, authorize, claim, record, authorize_read=None, provider_client=None, effect_fence=None, actor=None
):
    if plan["repository"]["binding"]["provider"] == "gitlab":
        from src.agentauth.task_gitlab_merge import advance as gitlab_advance

        return await gitlab_advance(
            db=db,
            tenant=tenant,
            plan=plan,
            attempted=attempted,
            prior=prior,
            authorize=authorize,
            claim=claim,
            record=record,
            authorize_read=authorize_read,
            provider_client=provider_client,
            effect_fence=effect_fence,
            actor=actor,
        )
    binding, publication = plan["repository"]["binding"], plan["publication"]
    phase = publication.get("publication_operation_id")
    if phase != plan.get("publication_operation_id"):
        raise OperationRefusedError("Publication phase differs from verified merge plan")
    head, number = publication["head_revision"], publication["number"]
    method = (prior or {}).get("method")

    claimed = False
    ci = None

    async def authority(*, read_only=False):
        if read_only:
            await (authorize_read or authorize)()
        else:
            await authorize()
        return await authorize_source_connection(db=db, tenant=tenant, binding=binding)

    def result(state, reasons=(), **extra):
        return {
            "state": state,
            "head_revision": head,
            "reason_codes": list(reasons),
            "observed_at": datetime.now(UTC).isoformat(),
            **({"method": method} if method else {}),
            **({"ci": ci} if ci is not None else {}),
            **extra,
        }

    async def save(status):
        return await record(status, after_attempt=attempted or claimed)

    owned, client = provider_client is None, provider_client
    try:
        installation = await authority(read_only=attempted)
        permissions = (
            {"contents": "read", "pull_requests": "read", "metadata": "read"}
            if attempted
            # Eligibility resolves applicable Actions workflows when the branch
            # has no named required checks, including just before the merge.
            else {**READ_PERMISSIONS, "actions": "read", "contents": "write", "pull_requests": "write"}
        )
        token = await installation_token(org_id=tenant, installation_id=installation, repository=binding["repository"], permissions=permissions)
        client = provider_client or httpx.AsyncClient(
            timeout=10,
            base_url="https://api.github.com",
            trust_env=False,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
        async with GitHubProvider(
            token=token,
            client=client,
            assignment=SourceAssignment(
                binding["repository"],
                int(binding["repository_id"]),
                observed_branch(plan["task_id"], publication, plan["repository"], phase),
                binding["base_branch"],
            ),
        ) as provider:
            path = f"/repos/{binding['repository']}/pulls/{number}"

            async def read():
                await authority(read_only=True)
                pull = await provider._call("GET", path)
                provider._require_assigned_pull_request(pull)
                if (
                    type(pull.get("number")) is not int
                    or pull.get("number") != number
                    or not isinstance(pull.get("node_id"), str)
                    or pull.get("head", {}).get("sha") != head
                    or pull.get("base", {}).get("repo", {}).get("id") != int(binding["repository_id"])
                ):
                    raise OperationRefusedError("Validated Task PR identity changed")
                return pull

            async def reconciled(pull):
                if pull.get("merged") is True:
                    commit = pull.get("merge_commit_sha")
                    if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
                        return await save(result("outcome_unknown", ["merge_receipt_unavailable"]))
                    return await save(result("merged", merge_commit=commit))
                if pull.get("state") != "open":
                    return await save(result("blocked", ["pr_closed"]))
                if method == "queue":
                    await authority(read_only=True)
                    response = await provider._call(
                        "POST",
                        "/graphql",
                        json={
                            "query": "query($id:ID!) { node(id:$id) { ... on PullRequest { headRefOid mergeQueueEntry { id state } } } }",
                            "variables": {"id": pull["node_id"]},
                        },
                    )
                    node = (response.get("data") or {}).get("node") or {}
                    if response.get("errors") or node.get("headRefOid") != head:
                        return await save(result("outcome_unknown", ["merge_queue_unavailable"]))
                    entry = node.get("mergeQueueEntry")
                    if entry and isinstance(entry.get("id"), str):
                        return await save(result("queued", queue_entry_id=entry["id"]))
                    if (prior or {}).get("state") == "queued":
                        return await save(result("blocked", ["merge_queue_removed"]))
                return await save(result("outcome_unknown", ["merge_outcome_unconfirmed"]))

            pull = await read()
            if attempted or pull.get("merged") is True:
                return await reconciled(pull)
            identity = SimpleNamespace(
                repo=binding["repository"],
                provider_repository_id=int(binding["repository_id"]),
                pr_number=number,
                provider_pr_node_id=pull["node_id"],
            )

            async def eligibility():
                nonlocal ci
                await authority()
                observation = await GitHubMergeObserver(client, token, lambda: datetime.now(UTC)).observe(identity)
                if observation.head_sha != head or observation.base_ref != binding["base_branch"]:
                    raise OperationRefusedError("Validated Task head or target changed")
                if plan.get("amendment") and observation.base_sha != plan["amendment"].get("base_revision"):
                    raise OperationRefusedError("Amendment frozen PR base changed")
                decision = evaluate_observation(observation)
                from src.orchestration.merge_evidence import evaluate_required_checks

                checks, _ = evaluate_required_checks(observation)
                ci = {
                    "head_revision": head,
                    "state": "passed" if not checks else "pending" if all(r.value == "required_check_pending" for r in checks) else "blocked",
                    "reason_codes": [r.value for r in checks],
                }
                return decision

            decision = await eligibility()
            if not decision.eligible:
                return await save(result(decision.state.value, [reason.value for reason in decision.reasons]))
            observation = decision.observation
            method = (
                "queue"
                if observation.requirements.queue_required
                else next(name for name in ("squash", "merge", "rebase") if name in observation.requirements.allowed_merge_methods)
            )

            async def before_effect():
                nonlocal claimed
                fresh = await eligibility()
                if (
                    not fresh.eligible
                    or fresh.observation.base_sha != observation.base_sha
                    or fresh.observation.requirements != observation.requirements
                ):
                    raise OperationRefusedError("Merge eligibility changed before publication")
                await authority()
                if not claimed:
                    claimed = await claim(
                        result("outcome_unknown", ["merge_outcome_unconfirmed"]),
                        {
                            "head_revision": head,
                            "base_revision": observation.base_sha,
                            "pr_node_id": pull["node_id"],
                            "method": method,
                            "evidence": [source.payload_sha256 for source in fresh.observation.sources],
                        },
                    )
                    if not claimed:
                        raise ConcurrentAttemptError()
                if effect_fence is not None:
                    await effect_fence()

            if method == "queue":
                queued = await provider.enqueue_pull_request(
                    pull_number=number, expected_head=head, operation_key=plan["operation_key"], reauthorize=before_effect
                )
                prior = result("queued", **queued)
                await save(prior)
            else:
                await provider.merge_pull_request(pull_number=number, expected_head=head, method=method, reauthorize=before_effect)
            return await reconciled(await read())
    except ConcurrentAttemptError:
        return await record(None)
    except HTTPException as error:
        # A current owner can still reconcile an attempted write after disabling
        # automation. Lost ownership must retain the normal non-disclosing error.
        if error.status_code == 404:
            raise
        reason = "merge_authority_unavailable"
        if not (attempted or claimed) and isinstance(error.detail, dict) and error.detail.get("code") == "remediation_amendment_pending":
            reason = "remediation_amendment_pending"
        return await save(result("outcome_unknown" if attempted or claimed else "blocked", [reason]))
    except EvidenceUnavailableError as error:
        return await save(result("blocked", [error.reason.value]))
    except (ProviderUnavailableError, httpx.HTTPError, TimeoutError):
        return await save(result("outcome_unknown", ["provider_unavailable"]))
    except OperationRefusedError:
        return await save(result("outcome_unknown" if attempted or claimed else "blocked", ["merge_scope_or_eligibility_changed"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        return await save(result("outcome_unknown" if attempted or claimed else "blocked", ["merge_evidence_unavailable"]))
    finally:
        if owned and client is not None:
            await client.aclose()
