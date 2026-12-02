"""Observe only a repair PR published by this Task, without granting merge authority."""

import re
from types import SimpleNamespace
from urllib.parse import quote

import httpx

from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_repository_publication import publication_url, task_publication_branch
from src.agentauth.task_repository_source import authorize_source_connection
from src.orchestration.deployment_release_provider import ReleaseProvider
from src.orchestration.merge_evidence import EvidenceUnavailableError, parse_requirements


async def observe_approval_policy(provider, binding, receipt, pull, latest):
    if pull.get("mergeable") is not True or pull.get("mergeable_state") != "clean":
        return None
    base = quote(binding["base_branch"], safe="")
    root = f"/repos/{binding['repository']}"
    source = SimpleNamespace(repo=binding["repository"], provider_repository_id=int(binding["repository_id"]))
    try:
        branch = (await provider.request(source, "GET", f"{root}/branches/{base}")).json()
        if not isinstance(branch, dict) or type(branch.get("protected")) is not bool:
            return None
        rules = await provider.pages(source, f"{root}/rules/branches/{base}")
        protection = (await provider.request(source, "GET", f"{root}/branches/{base}/protection")).json() if branch["protected"] else None
        requirements = parse_requirements(rules, protection)
    except (httpx.HTTPStatusError, EvidenceUnavailableError):
        return None
    if (
        not requirements.complete
        or requirements.code_owner_review
        or requirements.last_push_review
        or requirements.queue_required
        or any(opinion["state"] == "CHANGES_REQUESTED" for opinion in latest.values())
    ):
        return None
    approvals = [
        opinion["id"] for opinion in latest.values() if opinion["state"] == "APPROVED" and opinion.get("commit_id") == receipt["provider_head"]
    ]
    if len(approvals) < max(1, requirements.required_approvals):
        return None
    return {"head_revision": receipt["provider_head"], "review_ids": sorted(approvals), "required_approvals": requirements.required_approvals}


async def observe_repair_review(*, db, tenant, task_id, release, repository, publication, reauthorize, provider_client=None):
    binding = repository["binding"]
    selected = [
        ref["record_revision"]
        for ref in release["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    receipt = publication.get("result") if isinstance(publication, dict) else None
    published_binding = publication.get("binding") if isinstance(publication, dict) else None
    if (
        len(selected) != 1
        or not isinstance(published_binding, dict)
        or publication.get("operation_status") != "confirmed"
        or not isinstance(published_binding.get("identity"), dict)
        or published_binding["identity"].get("task_id") != task_id
        or published_binding.get("repository_binding") != repository
        or published_binding.get("publication_target") is not None
        or not isinstance(receipt, dict)
        or receipt.get("task_id") != task_id
        or receipt.get("provider") != binding["provider"]
        or receipt.get("repository_id") != binding["repository_id"]
        or receipt.get("source_revision") != selected[0]
        or receipt.get("branch") != task_publication_branch(task_id)
        or receipt.get("state") != "open"
        or receipt.get("draft") is not False
        or receipt.get("repair_target") is not None
        or type(receipt.get("number")) is not int
        or receipt["number"] < 1
        or receipt.get("url") != publication_url(binding, receipt["number"])
        or not re.fullmatch(r"[a-f0-9]{40}", str(receipt.get("provider_head", "")))
    ):
        raise OperationRefusedError("Release repair publication is not bound to this Task")

    if binding["provider"] == "gitlab":
        from src.agentauth.task_release_gitlab import observe_gitlab_repair

        return await observe_gitlab_repair(
            db=db, tenant=tenant, release=release, repository=repository, receipt=receipt, reauthorize=reauthorize, provider_client=provider_client
        )

    await reauthorize()
    installation = await authorize_source_connection(db=db, tenant=tenant, binding=binding)
    token = await installation_token(
        org_id=tenant,
        installation_id=installation,
        repository=binding["repository"],
        permissions={"pull_requests": "read", "checks": "read", "metadata": "read", "contents": "read", "administration": "read"},
    )

    merge_revision = None

    class Reader(ReleaseProvider):
        async def token(self, provider_binding, *, write=False):
            if write:
                raise OperationRefusedError("Release repair review is read-only")
            await reauthorize()
            if await authorize_source_connection(db=db, tenant=tenant, binding=binding) != installation:
                raise OperationRefusedError("Release connection changed")
            return token

        async def request(self, provider_binding, method, path, **kwargs):
            allowed = f"/repos/{binding['repository']}/pulls/{receipt['number']}"
            checks_path = f"/repos/{binding['repository']}/commits/{merge_revision}/check-runs" if merge_revision else None
            base = quote(binding["base_branch"], safe="")
            root = f"/repos/{binding['repository']}"
            policy_paths = {f"{root}/branches/{base}", f"{root}/branches/{base}/protection", f"{root}/rules/branches/{base}"}
            if method != "GET" or path not in {allowed, allowed + "/reviews", checks_path, *policy_paths}:
                raise OperationRefusedError("Release repair review is read-only")
            await reauthorize()
            if await authorize_source_connection(db=db, tenant=tenant, binding=binding) != installation:
                raise OperationRefusedError("Release connection changed")
            if kwargs.pop("token", token) != token:
                raise OperationRefusedError("Release review token changed")
            return await super().request(provider_binding, method, path, token=token, **kwargs)

    provider = Reader(client=provider_client)
    pull = (
        await provider.request(
            SimpleNamespace(repo=binding["repository"], provider_repository_id=int(binding["repository_id"])),
            "GET",
            f"/repos/{binding['repository']}/pulls/{receipt['number']}",
        )
    ).json()
    if (
        not isinstance(pull, dict)
        or pull.get("number") != receipt["number"]
        or pull.get("html_url") != receipt["url"]
        or not isinstance(pull.get("head"), dict)
        or not isinstance(pull["head"].get("repo"), dict)
        or pull["head"].get("sha") != receipt["provider_head"]
        or pull["head"].get("ref") != receipt["branch"]
        or pull["head"].get("repo", {}).get("id") != int(binding["repository_id"])
        or not isinstance(pull.get("base"), dict)
        or not isinstance(pull["base"].get("repo"), dict)
        or pull["base"].get("ref") != binding["base_branch"]
        or pull["base"].get("repo", {}).get("id") != int(binding["repository_id"])
        or pull.get("draft") is not False
    ):
        raise OperationRefusedError("Release repair PR identity changed")
    if pull.get("state") == "open" and pull.get("merged") is False:
        status = "awaiting_review"
        merge_revision = None
    elif pull.get("state") == "closed" and pull.get("merged") is True and re.fullmatch(r"[a-f0-9]{40}", str(pull.get("merge_commit_sha", ""))):
        status = "merged_unverified"
        merge_revision = pull["merge_commit_sha"]
    else:
        raise OperationRefusedError("Release repair PR was closed without a verifiable merge")
    author = pull.get("user")
    if not isinstance(author, dict) or type(author.get("id")) is not int or author["id"] <= 0:
        raise OperationRefusedError("Release repair PR author is unverified")
    reviews = await provider.pages(
        SimpleNamespace(repo=binding["repository"], provider_repository_id=int(binding["repository_id"])),
        f"/repos/{binding['repository']}/pulls/{receipt['number']}/reviews",
        per_page=30,
    )
    if len(reviews) > 64:
        raise OperationRefusedError("Release repair review history exceeds limit")
    latest = {}
    for review in reviews:
        if (
            not isinstance(review, dict)
            or type(review.get("id")) is not int
            or review["id"] <= 0
            or not isinstance(review.get("user"), dict)
            or type(review["user"].get("id")) is not int
            or review["user"]["id"] <= 0
            or review.get("state") not in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"}
        ):
            raise OperationRefusedError("Release repair review response is invalid")
        reviewer = review["user"]["id"]
        if reviewer != author["id"] and review["id"] > latest.get(reviewer, {}).get("id", 0):
            latest[reviewer] = review
    approved_review_ids = sorted(
        review["id"] for review in latest.values() if review["state"] == "APPROVED" and review.get("commit_id") == receipt["provider_head"]
    )
    observed_approval = bool(approved_review_ids) and not any(review["state"] == "CHANGES_REQUESTED" for review in latest.values())
    policy = await observe_approval_policy(provider, binding, receipt, pull, latest) if status == "awaiting_review" and observed_approval else None
    merged_checks = None
    if merge_revision is not None:
        contract = release["pipeline"].get("release_contract")
        if not isinstance(contract, dict) or not isinstance(contract.get("required_checks"), list):
            raise OperationRefusedError("Merged revision has no selected critical suites")
        checked = (
            await provider.request(
                SimpleNamespace(repo=binding["repository"], provider_repository_id=int(binding["repository_id"])),
                "GET",
                f"/repos/{binding['repository']}/commits/{merge_revision}/check-runs",
                params={"per_page": 100},
            )
        ).json()
        if (
            not isinstance(checked, dict)
            or type(checked.get("total_count")) is not int
            or checked["total_count"] < 0
            or not isinstance(checked.get("check_runs"), list)
            or checked["total_count"] != len(checked["check_runs"])
            or checked["total_count"] > 100
        ):
            raise OperationRefusedError("Merged revision checks are incomplete or ambiguous")
        required = {ref["record_id"] for ref in release["configuration"]["critical_suites"]}
        required.update(contract["required_checks"])
        outcomes = {}
        for check in checked["check_runs"]:
            if not isinstance(check, dict) or check.get("head_sha") != merge_revision or not isinstance(check.get("name"), str):
                raise OperationRefusedError("Merged revision check identity changed")
            if check["name"] in required:
                if check["name"] in outcomes or type(check.get("id")) is not int or check["id"] < 1:
                    raise OperationRefusedError("Merged revision check is ambiguous")
                outcomes[check["name"]] = check
        merged_checks = {
            "status": (
                "missing_report"
                if required - outcomes.keys()
                else "passed"
                if all(check.get("status") == "completed" and check.get("conclusion") == "success" for check in outcomes.values())
                else "failed_or_pending"
            ),
            "revision": merge_revision,
            "checks": [{"name": name, "check_id": outcomes[name]["id"], "conclusion": outcomes[name].get("conclusion")} for name in sorted(outcomes)],
        }
    await reauthorize()
    result = {
        "status": status,
        "pr_number": receipt["number"],
        "pr_url": receipt["url"],
        "head_revision": receipt["provider_head"],
        "merge_revision": merge_revision,
        "approval": "review_observed_on_head" if observed_approval else "unverified",
        "approval_gate": "policy_observed" if policy else "unverified",
        "critical_suites": "unverified",
        "merged_revision_checks": merged_checks,
    }
    if policy:
        result["approval_policy"] = policy
    if observed_approval:
        result["approved_review_ids"] = approved_review_ids
    return result
