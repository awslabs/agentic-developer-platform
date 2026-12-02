"""Bounded advisory queue context; never credentials or execution authority."""

import json
import re
from urllib.parse import urlsplit

ENVIRONMENT_KEY = "ADP_REPOSITORY_CONTEXT"
MAX_BYTES = 16384
STATUSES = {"resolved", "selection_required", "unbound", "unavailable"}
CODES = {
    "workspace_authority_unavailable", "workspace_lookup_unavailable",
    "workspace_binding_ambiguous", "workspace_lookup_limit", "workspace_not_found",
}


def _object(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= set(value):
        raise ValueError("invalid advisory context")
    return value


def _identity(value):
    value = _object(value, {"id", "name"}, {"id", "name"})
    if (not isinstance(value["id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,255}", value["id"])
            or not isinstance(value["name"], str) or not 1 <= len(value["name"]) <= 200
            or any(ord(char) < 32 or ord(char) == 127 for char in value["name"])):
        raise ValueError("invalid advisory identity")


def _positive(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value):
        return value
    raise ValueError("invalid repository identity")


def _instance(value):
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("invalid provider instance")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or value != value.rstrip("/")):
        raise ValueError("invalid provider instance")
    return value


def repository_context_environment(envelope):
    """Always clear inherited context; reject malformed/cross-source additions."""
    result = {ENVIRONMENT_KEY: ""}
    value = envelope.get("repository_context")
    if value is None:
        return result
    try:
        oversized = len(json.dumps(value, ensure_ascii=True).encode()) > MAX_BYTES
        value = _object(value, {"schema_version", "status", "source", "product", "project", "choices", "choices_truncated", "superplane"},
                        {"schema_version", "status", "source"})
        if type(value["schema_version"]) is not int or value["schema_version"] != 1 or value["status"] not in STATUSES:
            return result
        source = _object(value["source"], {"provider", "instance", "repository_id", "repository", "issue"},
                         {"provider", "instance", "repository_id", "repository", "issue"})
        ref, payload = envelope.get("source_ref") or {}, envelope.get("payload") or {}
        provider = payload.get("provider") or ref.get("provider") or envelope.get("channel")
        if provider not in {"github", "gitlab"}:
            return result
        native = ref.get("provider_repository_id")
        if provider == "github":
            native = native or (payload.get("repository") or {}).get("id")
            instance = "https://github.com"
            if envelope.get("persona") != "superplane-operator":
                return result
        else:
            origin = payload.get("source") or {}
            native = native or origin.get("project_id") or (payload.get("project") or {}).get("id")
            instance = origin.get("instance")
        if (source["provider"] != provider or _instance(source["instance"]) != _instance(instance)
                or _positive(source["repository_id"]) != _positive(native)
                or source["repository"] != ref.get("repo")
                or not isinstance(source["repository"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", source["repository"])
                or len(source["repository"]) > 512
                or type(source["issue"]) is not int or source["issue"] <= 0
                or source["issue"] != ref.get("issue")):
            return result
        if oversized:
            result[ENVIRONMENT_KEY] = json.dumps({
                "schema_version": 1, "status": "unavailable", "source": source,
                "superplane": {"status": "unavailable", "workspaces": []},
            }, sort_keys=True, separators=(",", ":"))
            return result
        for key in ("product", "project"):
            if key in value:
                _identity(value[key])
        if ("product" in value) != ("project" in value):
            return result
        if provider == "gitlab" and "product" in value and (
            value["product"]["id"] != envelope.get("product_id")
            or value["project"]["id"] != envelope.get("project_id")
        ):
            return result
        choices = value.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 8:
            return result
        for choice in choices:
            _object(choice, {"product", "project"}, {"product", "project"})
            _identity(choice["product"])
            _identity(choice["project"])
        if "choices_truncated" in value and type(value["choices_truncated"]) is not bool:
            return result
        if value["status"] == "resolved" and "product" not in value:
            return result
        if value["status"] != "resolved" and "product" in value:
            return result
        if "superplane" in value:
            sp = _object(value["superplane"], {"status", "workspaces", "selected_workspace_id", "code"}, {"status", "workspaces"})
            if sp["status"] not in STATUSES or not isinstance(sp["workspaces"], list) or len(sp["workspaces"]) > 64:
                return result
            for workspace in sp["workspaces"]:
                _identity(workspace)
            ids = [workspace["id"] for workspace in sp["workspaces"]]
            if len(ids) != len(set(ids)) or ("code" in sp and sp["code"] not in CODES):
                return result
            if value["status"] != "resolved" and ids:
                return result
            if "selected_workspace_id" in sp and (sp["status"] != "resolved" or len(ids) != 1 or sp["selected_workspace_id"] not in ids):
                return result
            if sp["status"] == "resolved" and (value["status"] != "resolved" or sp.get("selected_workspace_id") not in ids):
                return result
        result[ENVIRONMENT_KEY] = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return result
