"""The GitHub adapter for tracker projection: read an issue body, write it back.

Issue #5284. Split out of `tracker_projection.py` so the rendering and
sentinel-safety rules stay pure and unit-testable with no network in sight, and so
the provider boundary is one small file to audit. GitHub is an **output adapter
only** — nothing here returns a value that influences an engine decision; the body
is read solely to locate the sentinels and preserve the text around them.

**Why not `GitHubAppClient`.** That class (`admin/connections/github_client.py`)
mints a token with the installation's full permission set. This pass needs exactly
`issues: write` on exactly one repository, so it follows the newer least-privilege
idiom used by `pr_identity.py`, `work_admission.py` and `agentauth/waves.py`:
`mint_installation_token_with_expiry(..., repositories=[name], permissions={...})`
against a locally-scoped `httpx.AsyncClient`. A projection that can only edit issues
in one repository cannot be turned into a lever on anything else.

`trust_env=False, follow_redirects=False` match those callers: environment proxies
must not silently reroute a credentialed call, and a redirect chain is how a
credentialed request ends up somewhere it was never authorized to go — GitHub
answers a moved repository with a 301 whose `Location` may be a different owner.

Errors deliberately carry no provider body. App resolution and token minting can
surface signed URLs and secret material in their responses, so every failure is
re-raised as a fixed-string :class:`TrackerProviderError` with `from None`, exactly
as `pr_identity.py` does. The caller counts the failure and retries on a later tick.
"""

from __future__ import annotations

import re

import httpx

# GitHub caps an issue body at 65536 characters and rejects a longer one. Checked
# before the write so an over-long body is a counted, explained refusal rather than
# an opaque 422 that reads like an outage.
_MAX_BODY = 65536

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class TrackerProviderError(Exception):
    """A provider call did not complete. Never includes credentials or response bodies."""


def _validated(repo: str, issue_number: int) -> str:
    """Reject a malformed target before it reaches the provider.

    Path-traversal segments are excluded explicitly: `owner/..` would otherwise
    resolve to a different API path once joined onto the base URL. Same check as
    `pr_identity.resolve_pr_identity`, for the same reason.
    """
    if type(issue_number) is not int or issue_number < 1:
        raise TrackerProviderError("Tracker target is not a usable issue number.")
    if not _REPO_RE.fullmatch(repo or "") or any(part in {".", ".."} for part in (repo or "").split("/")):
        raise TrackerProviderError("Tracker target is not a usable repository.")
    return repo.split("/")[1]


class GitHubTrackerProvider:
    """Read planning issue bodies and native children under tenant-scoped tokens."""

    async def read_sub_issues(
        self,
        *,
        org_id: str,
        installation_id: int,
        repo: str,
        issue_number: int,
        repository_id: int,
        readable_repositories: list[str] | None = None,
    ) -> list[dict]:
        """Discover children within caller-visible repositories of this installation.

        GitHub hides private children outside the token's repository scope while
        still reporting them in the parent's total. Never treat that truncated
        listing as a complete epic or silently plan work in the parent repo.
        """
        name = _validated(repo, issue_number)
        scope = {name}
        for candidate in readable_repositories or ():
            child_name = _validated(candidate, issue_number)
            if candidate.split("/")[0].casefold() != repo.split("/")[0].casefold():
                raise TrackerProviderError("Native child discovery scope belongs to another owner.")
            scope.add(child_name)
        if len(scope) > 500:
            raise TrackerProviderError("Native child discovery scope exceeds the provider limit.")
        token = await self._scoped_token(
            org_id=org_id,
            installation_id=installation_id,
            repositories=sorted(scope),
            write=False,
        )
        try:
            async with httpx.AsyncClient(base_url="https://api.github.com", timeout=10, trust_env=False, follow_redirects=False) as client:
                await self._verify_repository(client, repo, repository_id, self._headers(token))
                parent = await client.get(f"/repos/{repo}/issues/{issue_number}", headers=self._headers(token))
                parent.raise_for_status()
                expected = parent.json().get("sub_issues_summary", {}).get("total")
                if type(expected) is not int or expected < 0:
                    raise TrackerProviderError("Native child count could not be verified.")
                if expected > 40:
                    raise TrackerProviderError("Native child listing exceeds the planner limit.")
                children = []
                for page in range(1, 3):
                    response = await client.get(
                        f"/repos/{repo}/issues/{issue_number}/sub_issues",
                        headers=self._headers(token),
                        params={"per_page": 100, "page": page},
                    )
                    response.raise_for_status()
                    batch = response.json()
                    if not isinstance(batch, list) or len(batch) > 100 or any(not isinstance(child, dict) for child in batch):
                        raise TrackerProviderError("Native child listing is invalid.")
                    children.extend(batch)
                    if len(children) > 40:
                        raise TrackerProviderError("Native child listing exceeds the planner limit.")
                    if len(batch) < 100:
                        ids = [child.get("id") for child in children]
                        if len(children) != expected or any(type(id_) is not int or id_ < 1 for id_ in ids) or len(set(ids)) != len(ids):
                            raise TrackerProviderError("Native child listing is incomplete.")
                        return children
                raise TrackerProviderError("Native child listing is incomplete.")
        except TrackerProviderError:
            raise
        except Exception:
            raise TrackerProviderError("Native child listing could not be verified.") from None

    async def read_issue_body(self, *, org_id: str, installation_id: int, repo: str, issue_number: int, repository_id: int | None = None) -> str:
        """The issue's current body text.

        Read immediately before the splice, because preserving the user's text
        requires knowing what it currently is. The returned string is treated as
        untrusted display data by the caller: it is scanned for sentinels and for a
        snapshot marker, and never parsed for instructions.
        """
        name = _validated(repo, issue_number)
        token = await self._token(org_id=org_id, installation_id=installation_id, repository=name, write=False)
        try:
            async with httpx.AsyncClient(base_url="https://api.github.com", timeout=10, trust_env=False, follow_redirects=False) as client:
                if repository_id is not None:
                    await self._verify_repository(client, repo, repository_id, self._headers(token))
                response = await client.get(
                    f"/repos/{repo}/issues/{issue_number}",
                    headers=self._headers(token),
                )
                response.raise_for_status()
                payload = response.json()
        except TrackerProviderError:
            raise
        except Exception:
            raise TrackerProviderError("The tracker issue could not be read.") from None

        body = payload.get("body")
        # A GitHub issue with an empty body returns JSON null, which is a legitimate
        # state (and one where the sentinels are simply absent, so the caller
        # refuses). Coerced here rather than left as None so every downstream string
        # operation has a string.
        return body if isinstance(body, str) else ""

    async def write_issue_body(
        self,
        *,
        org_id: str,
        installation_id: int,
        repo: str,
        issue_number: int,
        body: str,
        repository_id: int | None = None,
    ) -> None:
        """Replace the issue body with `body`.

        The caller has already spliced the region into the body it read, so this is
        an unconditional PATCH of a value derived from that read. GitHub's issue
        endpoint offers no documented conditional-update primitive, so the caller
        serializes engine writers around the complete read/compare/write operation
        with a target-scoped database advisory lock.
        """
        name = _validated(repo, issue_number)
        if not isinstance(body, str) or not body.strip():
            # An empty body would erase the issue. Refused unconditionally: there is
            # no legitimate projection that blanks the issue it is reporting on.
            raise TrackerProviderError("Refusing to write an empty tracker issue body.")
        if len(body) > _MAX_BODY:
            raise TrackerProviderError("The updated tracker body exceeds the provider's size limit.")

        token = await self._token(org_id=org_id, installation_id=installation_id, repository=name, write=True)
        try:
            async with httpx.AsyncClient(base_url="https://api.github.com", timeout=10, trust_env=False, follow_redirects=False) as client:
                if repository_id is not None:
                    await self._verify_repository(client, repo, repository_id, self._headers(token))
                response = await client.patch(
                    f"/repos/{repo}/issues/{issue_number}",
                    headers=self._headers(token),
                    json={"body": body},
                )
                response.raise_for_status()
        except TrackerProviderError:
            raise
        except Exception:
            raise TrackerProviderError("The tracker issue could not be updated.") from None

    @staticmethod
    async def _verify_repository(client: httpx.AsyncClient, repo: str, repository_id: int, headers: dict[str, str]) -> None:
        if type(repository_id) is not int or repository_id < 1:
            raise TrackerProviderError("Tracker repository identity is invalid.")
        response = await client.get(f"/repos/{repo}", headers=headers)
        response.raise_for_status()
        actual = response.json()
        if actual.get("id") != repository_id or str(actual.get("full_name", "")).casefold() != repo.casefold():
            raise TrackerProviderError("Tracker repository identity changed.")

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @staticmethod
    async def _token(*, org_id: str, installation_id: int, repository: str, write: bool) -> str:
        """Mint a token scoped to one repository and the least verb needed.

        The read path asks for `issues: read` and the write path for `issues: write`,
        rather than one token used for both: the read happens on every examined flow
        while the write happens only when something actually changed, so the wider
        permission is minted far less often.
        """
        return await GitHubTrackerProvider._scoped_token(
            org_id=org_id,
            installation_id=installation_id,
            repositories=[repository],
            write=write,
        )

    @staticmethod
    async def _scoped_token(*, org_id: str, installation_id: int, repositories: list[str], write: bool) -> str:
        from src.knowledge.github_app_service import mint_installation_token_with_expiry, resolve_tenant_app_credentials

        if not org_id or type(installation_id) is not int or installation_id < 1:
            raise TrackerProviderError("Tracker target is not an authorized installation.")
        try:
            app_id, key = await resolve_tenant_app_credentials(org_id)
            token, _ = await mint_installation_token_with_expiry(
                app_id,
                key,
                installation_id,
                repositories=repositories,
                permissions={"issues": "write" if write else "read", "metadata": "read"},
            )
        except Exception:
            # Fixed string, `from None`: app-resolution and token responses may carry
            # provider bodies or signed URLs, and this text reaches logs.
            raise TrackerProviderError("Tracker credentials are unavailable.") from None
        return token


class GitlabTrackerProvider:
    """Project-scoped issue projection and ADP parent links on GitLab editions."""

    def __init__(self, binding=None, *, client=None):
        self.binding, self.client = binding, client

    async def _api(self, *, org_id, installation_id, repo, repository_id=None):
        from .gitlab_provider import GitlabFlowClient

        try:
            api = self.client or await GitlabFlowClient.for_binding(self.binding)
            bound = api.binding
            if (
                installation_id is not None
                or bound.org_id != org_id
                or bound.repo != repo
                or repository_id is not None
                and repository_id != bound.provider_repository_id
            ):
                raise ValueError()
            return api
        except Exception:
            raise TrackerProviderError("GitLab tracker Product scope could not be verified.") from None

    @staticmethod
    async def _issue(api, number):
        if type(number) is not int or number < 1:
            raise TrackerProviderError("GitLab tracker issue is invalid.")
        value = await api.get(f"/issues/{number}")
        # The issue API supports both legacy issue and current work-item UI links.
        if (
            not isinstance(value, dict)
            or value.get("iid") != number
            or value.get("project_id") != api.binding.provider_repository_id
            or type(value.get("id")) is not int
            or value["id"] < 1
            or value.get("web_url")
            not in tuple(f"{api.binding.provider_instance}/{api.binding.repo}/-/{kind}/{number}" for kind in ("issues", "work_items"))
        ):
            raise TrackerProviderError("GitLab tracker issue identity changed.")
        return value

    async def read_issue_body(self, *, org_id, installation_id, repo, issue_number, repository_id=None):
        api = await self._api(org_id=org_id, installation_id=installation_id, repo=repo, repository_id=repository_id)
        try:
            value = await self._issue(api, issue_number)
            return value.get("description") or ""
        except Exception:
            raise TrackerProviderError("The GitLab tracker issue could not be read.") from None

    async def write_issue_body(self, *, org_id, installation_id, repo, issue_number, body, repository_id=None):
        if not isinstance(body, str) or not body.strip() or len(body) > _MAX_BODY:
            raise TrackerProviderError("GitLab tracker body must be nonempty and within its size limit.")
        api = await self._api(org_id=org_id, installation_id=installation_id, repo=repo, repository_id=repository_id)
        try:
            before = await self._issue(api, issue_number)
            await api.request("PUT", f"/issues/{issue_number}", body={"description": body})
            after = await self._issue(api, issue_number)
            if after["id"] != before["id"] or after.get("description") != body:
                raise ValueError()
        except Exception:
            # The outbox retains intent and reconciles the region on a later tick.
            raise TrackerProviderError("GitLab tracker update requires reconciliation.") from None

    async def read_sub_issues(self, *, org_id, installation_id, repo, issue_number, repository_id, readable_repositories=None):
        api = await self._api(org_id=org_id, installation_id=installation_id, repo=repo, repository_id=repository_id)
        try:
            await self._issue(api, issue_number)
            links = await api.pages(f"/issues/{issue_number}/links")
            children, seen = [], set()
            for link in links:
                if link.get("project_id") != repository_id:
                    raise TrackerProviderError("GitLab child discovery requires links within the registered Product project.")
                child = await self._issue(api, link.get("iid"))
                if child["id"] != link.get("id") or child["id"] in seen:
                    raise ValueError()
                seen.add(child["id"])
                # Same representation as native GitLab PM/Architect; related
                # links alone are never interpreted as parentage or dependency.
                if f"ADP parent: {issue_number}\n" not in (child.get("description") or ""):
                    continue
                children.append({**child, "number": child["iid"], "repository": repo, "provider": "gitlab"})
                if len(children) > 40:
                    raise TrackerProviderError("GitLab child listing exceeds the planner limit.")
            return children
        except TrackerProviderError:
            raise
        except Exception:
            raise TrackerProviderError("GitLab child listing could not be verified completely.") from None
