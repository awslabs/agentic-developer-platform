"""Read current-head CI for a validated Task publication without merge authority."""

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
from fastapi import HTTPException

from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import GitHubProvider, ProviderUnavailableError
from src.agentauth.task_gitlab_connection import merge_client
from src.agentauth.task_gitlab_publication import assigned
from src.agentauth.task_publication_target import observed_branch
from src.agentauth.task_repository_publication import publication_url
from src.agentauth.task_repository_scope import require
from src.agentauth.task_repository_source import SourceAssignment, authorize_source_connection
from src.orchestration.gitlab_merge import GitlabMergeObserver
from src.orchestration.merge_evidence import READ_PERMISSIONS, EvidenceUnavailableError, GitHubMergeObserver, evaluate_required_checks
from src.orchestration.review_cycle import CycleBlockedError


async def observe(*, db, tenant, task_id, frozen, publication, authorize, actor=None, provider_client=None):
    """Reuse the native CI evaluators; this path has no claim or write transport.

    Repository validation and provider CI are separate evidence. A failed read
    replaces any older success with a blocked observation for the selected head.
    """
    binding = frozen["binding"]
    head, number = publication["head_revision"], publication["number"]
    branch = observed_branch(task_id, publication, frozen, publication.get("publication_operation_id"))

    def result(state, reasons=()):
        return {"head_revision": head, "state": state, "reason_codes": list(reasons), "observed_at": datetime.now(UTC).isoformat()}

    def checked(observation):
        require(observation.head_sha == head and observation.base_ref == binding["base_branch"], "Task CI head or target changed")
        reasons, _ = evaluate_required_checks(observation)
        return result(
            "passed" if not reasons else "pending" if all(r.value == "required_check_pending" for r in reasons) else "blocked",
            [r.value for r in reasons],
        )

    try:
        await authorize()
        require(publication.get("provider") == binding["provider"] and publication.get("url") == publication_url(binding, number))
        if binding["provider"] == "gitlab":
            # The ordinary owner reader can inspect native project/check rules;
            # using it does not grant or require Product automatic-merge consent.
            async with merge_client(
                db=db, tenant=tenant, binding=binding, actor=actor, reauthorize=authorize, provider_client=provider_client
            ) as api:
                pull = await api.merge_request(number)
                assigned(pull, binding, branch)
                require(pull["sha"] == head and pull["state"] == "opened")
                identity = SimpleNamespace(
                    pr_number=number,
                    provider_pr_node_id=str(pull["id"]),
                    provider_repository_id=int(binding["repository_id"]),
                    repo=binding["repository"],
                )
                observation = await GitlabMergeObserver(api).observe(identity)
                final = await api.merge_request(number)
                assigned(final, binding, branch)
                require(final["id"] == pull["id"] and final["sha"] == head and final["state"] == "opened")
                await authorize()
                return checked(observation)
        require(binding["provider"] == "github")
        installation = await authorize_source_connection(db=db, tenant=tenant, binding=binding)
        token = await installation_token(
            org_id=tenant, installation_id=installation, repository=binding["repository"], permissions={**READ_PERMISSIONS, "actions": "read"}
        )
        owned = provider_client is None
        client = provider_client or httpx.AsyncClient(
            timeout=10,
            base_url="https://api.github.com",
            trust_env=False,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
        try:
            async with GitHubProvider(
                token=token,
                client=client,
                assignment=SourceAssignment(binding["repository"], int(binding["repository_id"]), branch, binding["base_branch"]),
            ) as provider:

                async def read():
                    await authorize()
                    require(await authorize_source_connection(db=db, tenant=tenant, binding=binding) == installation)
                    pull = await provider._call("GET", f"/repos/{binding['repository']}/pulls/{number}")
                    provider._require_assigned_pull_request(pull)
                    require(
                        pull.get("number") == number
                        and pull.get("head", {}).get("sha") == head
                        and pull.get("state") == "open"
                        and pull.get("merged") is not True
                    )
                    return pull

                pull = await read()
                identity = SimpleNamespace(
                    repo=binding["repository"],
                    provider_repository_id=int(binding["repository_id"]),
                    pr_number=number,
                    provider_pr_node_id=pull["node_id"],
                )
                observation = await GitHubMergeObserver(client, token, lambda: datetime.now(UTC)).observe(identity)
                require((await read())["node_id"] == pull["node_id"])
                return checked(observation)
        finally:
            if owned:
                await client.aclose()
    except HTTPException as error:
        if error.status_code in {401, 403, 404}:
            raise
        return result("blocked", ["ci_authority_unavailable"])
    except EvidenceUnavailableError as error:
        return result("blocked", [error.reason.value])
    except (ProviderUnavailableError, httpx.HTTPError, TimeoutError, CycleBlockedError):
        return result("blocked", ["provider_unavailable"])
    except OperationRefusedError:
        return result("blocked", ["ci_scope_changed"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return result("blocked", ["ci_evidence_unavailable"])
