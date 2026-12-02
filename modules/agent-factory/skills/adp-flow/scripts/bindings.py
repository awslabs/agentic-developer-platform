"""Validate the provider facts used by both publication and plan compilation."""

import re
from urllib.parse import urlsplit


def positive(value) -> bool:
    return type(value) is int and value > 0


def connection(binding: dict, label: str) -> dict:
    if not positive(binding.get("provider_repository_id")):
        raise ValueError(f"{label} is missing valid provider_repository_id")
    value = binding.get("repository_connection")
    if value is None:
        value = {"provider": "github", "installation_id": binding.get("installation_id")}
    if not isinstance(value, dict):
        raise ValueError(f"{label} is missing repository_connection")
    if value.get("provider") == "github":
        if not positive(value.get("installation_id")):
            raise ValueError(f"{label} is missing valid installation_id")
        if set(value) != {"provider", "installation_id"}:
            raise ValueError(f"{label} has invalid GitHub connection fields")
    elif value.get("provider") == "gitlab":
        if (set(value) != {"provider", "instance", "project_id"}
                or not positive(value.get("project_id"))
                or value["project_id"] != binding["provider_repository_id"]):
            raise ValueError(f"{label} GitLab project_id must match provider_repository_id")
        instance = value["instance"]
        if not isinstance(instance, str) or len(instance) > 512 or not instance.isascii():
            raise ValueError(f"{label} has invalid GitLab instance")
        parsed = urlsplit(instance)
        host = parsed.hostname or ""
        authority = f"[{host}]" if ":" in host else host
        authority += f":{parsed.port}" if parsed.port not in (None, 443) else ""
        if (parsed.scheme != "https" or not host or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or re.search(r"[\s\\%]", instance)
                or any(part in {".", ".."} for part in parsed.path.split("/")) or "//" in parsed.path
                or instance != f"https://{authority}{parsed.path.rstrip('/')}" or instance == "https://github.com"):
            raise ValueError(f"{label} must use the canonical registered GitLab HTTPS instance")
    else:
        raise ValueError(f"{label} has unsupported repository provider")
    return dict(value)


def context(facts: dict, repositories) -> dict:
    selected = {}
    for repo in sorted(set(repositories)):
        binding = facts["repositories"].get(repo, {})
        selected[repo] = {"provider_repository_id": binding.get("provider_repository_id"),
                          "repository_connection": connection(binding, repo)}
    scopes = {(b["repository_connection"]["provider"], b["repository_connection"].get("instance"))
              for b in selected.values()}
    if len(scopes) != 1:
        raise ValueError("use one provider and GitLab instance per delivery flow")
    if any(provider == "gitlab" for provider, _ in scopes):
        if not all(isinstance(facts.get(key), str) and facts[key].strip()
                   for key in ("org_id", "product_id", "project_id")):
            raise ValueError("GitLab requires org_id, product_id and ADP project_id")
        for repo in selected:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", repo) or any(p in {".", ".."} for p in repo.split("/")):
                raise ValueError("GitLab requires the registered repository path with namespace")
    return {**{key: facts.get(key) for key in ("org_id", "product_id", "project_id", "home_repository")},
            "repositories": selected}


def verify_ledger_context(ledger: dict, expected: dict) -> None:
    if ledger.get("context") != expected:
        raise ValueError("publication context changed or missing; verify the ledger's Product, Project and repository bindings")
