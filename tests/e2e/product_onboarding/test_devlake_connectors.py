"""S10 connector oracles; live selectors require owned provider observations."""

import hashlib
import json
import os
import re
from copy import deepcopy
from urllib.parse import quote, urlencode, urlsplit

import pytest


def github_owner_namespace(owner):
    if not isinstance(owner, dict):
        return None
    owner_id = owner.get("id")
    return str(owner_id) if type(owner_id) is int and owner_id > 0 else None


def jira_board_url_matches(url, board_id):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and bool(parsed.hostname)
                and not parsed.username and not parsed.password and parsed.port in (None, 443)
                and not parsed.query and not parsed.fragment
                and parsed.path.endswith("/rest/agile/1.0/board/" + board_id))
    except ValueError:
        return False


def verify_connector_case(ports, oracle, *, expected_product_id=None,
                          require_provider_ids=False, require_cleanup_readback=False):
    try:
        if require_cleanup_readback:
            assert callable(ports.get("read_cleanup")), "S10 requires separate authenticated Product cleanup readback"
        observations = ports["observe"]()
        assert isinstance(observations, (tuple, list))
        if expected_product_id is not None:
            assert callable(ports.get("read_provider")), "S10 requires a separate authenticated provider readback"
            provider_readback = ports["read_provider"]()
            assert provider_readback == observations[0], "independent provider readback changed"
            assert observations[3]["jira"]["product_id"] == expected_product_id
            assert callable(ports.get("read_bindings")), "S10 requires separate authenticated Product binding readback"
            assert ports["read_bindings"]() == observations[3], "independent Product binding selection changed"
            assert callable(ports.get("read_operation")), "S10 requires separate authenticated Product operation readback"
            operation_ids = set()
            for receipts in observations[2].values():
                for receipt in receipts:
                    operation_id = receipt.get("id")
                    assert isinstance(operation_id, str) and operation_id and operation_id not in operation_ids, (
                        "S10 requires distinct pinned Product operation identities")
                    operation_ids.add(operation_id)
                    current = ports["read_operation"](operation_id)
                    assert isinstance(current, dict) and receipt.get("product_id") == expected_product_id
                    assert all(key in receipt and key in current and receipt[key] == current[key]
                               for key in ("id", "tenant_id", "product_id", "project_id", "kind",
                                           "state", "coverage", "resources")), "independent Product operation readback changed"
                    assert current["id"] == operation_id and current["kind"] == "discoverSources", (
                        "independent Product operation identity changed")
                    assert all((key in current) == (key in receipt) and current.get(key) == receipt.get(key)
                               for key in ("cursor", "checkpoint_sha256")), "independent Product continuation changed"
            oracle(provider_readback, *observations[1:])
        elif require_provider_ids:
            assert callable(ports.get("read_provider_ids")), (
                "S10 requires separate authenticated provider identities")
            provider_readback = ports["read_provider_ids"]()
            assert isinstance(provider_readback, dict) and observations[0]["provider"] == "github"
            assert provider_readback.get("namespace") == observations[0]["namespace"]
            assert provider_readback.get("ids") == observations[1], "independent provider identities changed"
            provider_items = provider_readback.get("items")
            assert isinstance(provider_items, list) and len(provider_items) == len(provider_readback["ids"]), (
                "S10 needs independently named GitHub repositories")
            names = {}
            for native_id, repository in zip(provider_readback["ids"], provider_items, strict=True):
                assert (isinstance(repository, dict) and type(repository.get("id")) is int
                        and str(repository["id"]) == native_id
                        and isinstance(repository.get("name"), str) and repository["name"]
                        and isinstance(repository.get("owner"), dict)
                        and github_owner_namespace(repository["owner"]) == provider_readback["namespace"]), (
                    "independent GitHub repository names or identities changed")
                names[native_id] = repository["name"]
            for attempt in observations[2]:
                for call in attempt["calls"]:
                    for resource in call["items"]:
                        assert isinstance(resource, dict), "Product discovery resource differs from independent GitHub repository"
                        native_id = str(resource.get("native_id"))
                        name = names.get(native_id)
                        assert (name is not None and resource.get("name") == name
                                and resource.get("kind") == "repository"
                                and resource.get("namespace") == provider_readback["namespace"]
                                and resource.get("provenance") == "observation_only"
                                and resource.get("source_revision") == "observation-sha256:" + hashlib.sha256(
                                    "\0".join(("repository", provider_readback["namespace"], native_id, name)).encode()
                                ).hexdigest()), "Product discovery resource differs from independent GitHub repository"
            assert callable(ports.get("read_operation")), "S10 requires separate authenticated Product operation readback"
            for attempt in observations[2]:
                current = ports["read_operation"](attempt["operation_id"])
                recorded = attempt["readback"]
                required = ("id", "tenant_id", "product_id", "project_id", "kind", "state", "coverage")
                assert all(key in current and key in recorded and current[key] == recorded[key]
                           for key in required), "independent Product operation readback changed"
                assert current["id"] == attempt["operation_id"], "independent Product operation identity changed"
                assert all((key in current) == (key in recorded) and current.get(key) == recorded.get(key)
                           for key in ("cursor", "checkpoint_sha256")), "independent Product continuation changed"
                assert current.get("resources", []) == recorded.get("resources", []), "independent Product resources changed"
            oracle(observations[0], provider_readback["ids"], *observations[2:])
        else:
            oracle(*observations)
    finally:
        cleanup = ports["cleanup"]()
        assert cleanup["remaining_owned_binding_ids"] == []
        assert cleanup["shared_connections_retained"] is True
        if require_cleanup_readback:
            assert callable(ports.get("read_cleanup")), "S10 requires separate authenticated Product cleanup readback"
            independent = ports["read_cleanup"]()
            assert independent == {"remaining_owned_binding_ids": [], "shared_connections_retained": True}, (
                "independent Product cleanup differs from owned fixture")


def pinned_product_reuse_binding_reader(provider, fixture, *, environ=None):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite, api_json, project_path

    environ = os.environ if environ is None else environ
    if (not isinstance(fixture, dict) or not all(isinstance(fixture.get(key), str) and fixture[key]
                                                 for key in ("tenant_id", "product_id", "project_id"))
            or not isinstance(fixture.get("owner"), dict) or not fixture["owner"].get("access_token")
            or not isinstance(fixture.get("observer"), dict) or not fixture["observer"].get("access_token")
            or fixture["observer"] is fixture["owner"]
            or fixture["observer"]["access_token"] == fixture["owner"]["access_token"]
            or not isinstance(fixture.get("s10_owned_binding_ids"), list)
            or len(fixture["s10_owned_binding_ids"]) != 2
            or any(not isinstance(binding_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", binding_id)
                   for binding_id in fixture["s10_owned_binding_ids"])
            or len(set(fixture["s10_owned_binding_ids"])) != 2):
        raise SourcePrerequisite("S10 needs two pinned owned bindings and a separate Product observer")
    pinned_github_reader(environ)
    pinned_namespace = environ["S10_GITHUB_NAMESPACE"]
    pinned_repositories = frozenset(environ["S10_GITHUB_REPOSITORY_IDS"].split(","))
    _, site_id, project_id, _, board_id, _ = pinned_jira_selection(environ)
    owned = frozenset(fixture["s10_owned_binding_ids"])
    url = provider.base_url + project_path(fixture) + "/bindings?limit=100"

    def readback():
        response = api_json(provider.request, fixture["observer"], "get", url, expected=(200,))
        if (not isinstance(response, dict) or response.get("next_cursor") is not None
                or not isinstance(response.get("items"), list) or len(response["items"]) > 100):
            raise ValueError("independent Product binding inventory is incomplete")
        views = [item for item in response["items"] if isinstance(item, dict) and item.get("id") in owned]
        if len(views) != 2 or {item["id"] for item in views} != owned:
            raise ValueError("independent Product binding inventory differs from owned fixture")
        bindings = {}
        for view in views:
            selection = view.get("selection")
            if (view.get("project_id") != fixture["project_id"] or view.get("status") != "healthy"
                    or view.get("product_id", fixture["product_id"]) != fixture["product_id"]
                    or not isinstance(selection, dict) or selection.get("provider") not in ("github", "atlassian-mcp")
                    or not isinstance(selection.get("namespace"), str) or not selection["namespace"]
                    or type(view.get("generation")) is not int or view["generation"] < 1
                    or type(view.get("revision")) is not int or view["revision"] < 1
                    or not isinstance(view.get("source_revision"), str) or not view["source_revision"]):
                raise ValueError("independent Product binding selection differs from owned fixture")
            provider_name = "github" if selection["provider"] == "github" else "jira"
            if provider_name in bindings:
                raise ValueError("independent Product binding selection repeats a provider")
            if provider_name == "github" and (selection.get("kind") != "repository"
                    or selection["namespace"] != pinned_namespace
                    or selection.get("native_id") not in pinned_repositories):
                raise ValueError("independent Product binding selection differs from pinned GitHub repositories")
            if provider_name == "jira" and (selection.get("product_id") != fixture["product_id"]
                    or selection.get("kind") != "tracker" or selection["namespace"] != site_id
                    or selection.get("native_id") != project_id + ":" + board_id):
                raise ValueError("independent Product binding selection differs from owned fixture")
            bindings[provider_name] = {"id": view["id"], "namespace": selection["namespace"],
                                       "generation": view["generation"], "revision": view["revision"],
                                       "source_revision": view["source_revision"], "selection": selection}
            if provider_name == "jira":
                bindings[provider_name]["product_id"] = fixture["product_id"]
        if set(bindings) != {"github", "jira"}:
            raise ValueError("independent Product binding selection lacks a provider")
        return bindings

    return readback


def pinned_product_cleanup_reader(provider, fixture, required_connection=None):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite, api_json, project_path

    if (not isinstance(fixture, dict) or not all(isinstance(fixture.get(key), str) and fixture[key]
                                                 for key in ("tenant_id", "product_id", "project_id"))
            or not isinstance(fixture.get("owner"), dict) or not fixture["owner"].get("access_token")
            or not isinstance(fixture.get("observer"), dict) or not fixture["observer"].get("access_token")
            or fixture["observer"] is fixture["owner"]
            or fixture["observer"]["access_token"] == fixture["owner"]["access_token"]
            or not isinstance(fixture.get("s10_owned_binding_ids"), list)
            or not fixture["s10_owned_binding_ids"]
            or any(not isinstance(binding_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", binding_id)
                   for binding_id in fixture["s10_owned_binding_ids"])
            or len(set(fixture["s10_owned_binding_ids"])) != len(fixture["s10_owned_binding_ids"])):
        raise SourcePrerequisite("S10 needs pinned run-owned bindings and a separate authenticated Product cleanup observer")
    owned = frozenset(fixture["s10_owned_binding_ids"])
    base = provider.base_url + project_path(fixture)

    def connections():
        response = api_json(provider.request, fixture["observer"], "get", base + "/jira-context/connections",
                            expected=(200,))
        items = response.get("connections") if isinstance(response, dict) else None
        if not isinstance(items, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                                              or not item["id"] or not isinstance(item.get("site_id"), str)
                                              or not item["site_id"] for item in items):
            raise ValueError("independent Product shared connections are incomplete")
        identities = [(item["id"], item["site_id"]) for item in items]
        if len(identities) != len(set(identities)):
            raise ValueError("independent Product shared connections are ambiguous")
        return set(identities)

    before = connections()
    if required_connection is not None and required_connection not in before:
        raise SourcePrerequisite("S10 selected shared Jira connection is absent before owned cleanup")

    def readback():
        bindings = api_json(provider.request, fixture["observer"], "get", base + "/bindings?limit=100",
                            expected=(200,))
        if (not isinstance(bindings, dict) or bindings.get("next_cursor") is not None
                or not isinstance(bindings.get("items"), list) or len(bindings["items"]) > 100):
            raise ValueError("independent Product cleanup binding inventory is incomplete")
        views = [item for item in bindings["items"] if isinstance(item, dict) and item.get("id") in owned]
        if len(views) != len(owned) or len({item["id"] for item in views}) != len(owned):
            raise ValueError("independent Product cleanup cannot locate every owned binding")
        remaining = [item["id"] for item in views if item.get("status") != "unlinked"
                     or item.get("project_id") != fixture["project_id"]]
        after = connections()
        return {"remaining_owned_binding_ids": remaining,
                "shared_connections_retained": after == before and
                (required_connection is None or required_connection in after)}

    return readback


def pinned_github_reader(environ=None, fetch=None, *, include_items=False):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite, github_repository

    environ = os.environ if environ is None else environ
    namespace = environ.get("S10_GITHUB_NAMESPACE")
    raw_ids = environ.get("S10_GITHUB_REPOSITORY_IDS")
    token = environ.get("GITHUB_TOKEN") or environ.get("GH_TOKEN")
    ids = raw_ids.split(",") if isinstance(raw_ids, str) else []
    if (not isinstance(namespace, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", namespace)
            or not token or not 1 <= len(ids) <= 5
            or any(not re.fullmatch(r"[1-9][0-9]{0,18}", native_id) for native_id in ids)
            or len(ids) != len(set(ids))):
        raise SourcePrerequisite("S10 needs pinned GitHub namespace, repository IDs and authorized observer access")

    def readback():
        items = []
        for native_id in ids:
            repository = (fetch or github_repository)(
                "https://api.github.com/repositories/" + native_id, token)
            if (not isinstance(repository, dict) or type(repository.get("id")) is not int
                    or repository["id"] != int(native_id) or
                    not isinstance(repository.get("owner"), dict) or
                    github_owner_namespace(repository["owner"]) != namespace):
                raise ValueError("independent GitHub repository identity differs from pinned source")
            if include_items:
                if not isinstance(repository.get("name"), str) or not repository["name"]:
                    raise ValueError("independent GitHub repository name is missing")
                items.append({"id": repository["id"], "name": repository["name"],
                              "owner": {"id": repository["owner"]["id"]}})
        return {"namespace": namespace, "ids": list(ids), **({"items": items} if include_items else {})}

    return readback


def pinned_jira_selection(environ):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    connection_id = environ.get("S10_JIRA_CONNECTION_ID")
    site_id = environ.get("S10_JIRA_SITE_ID")
    project_id = environ.get("S10_JIRA_PROJECT_ID")
    project_key = environ.get("S10_JIRA_PROJECT_KEY")
    board_id = environ.get("S10_JIRA_BOARD_ID")
    board_type = environ.get("S10_JIRA_BOARD_TYPE")
    if (not isinstance(connection_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", connection_id)
            or not isinstance(site_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", site_id)
            or not isinstance(project_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", project_id)
            or not isinstance(project_key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", project_key)
            or not isinstance(board_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", board_id)
            or board_type not in ("scrum", "kanban", "simple")):
        raise SourcePrerequisite("S10 needs a pinned, Product-shared Jira connection, project and board")
    return connection_id, site_id, project_id, project_key, board_id, board_type


def pinned_provider_reuse_reader(provider, fixture, *, environ=None, fetch=None):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite, api_json, project_path

    environ = os.environ if environ is None else environ
    github = pinned_github_reader(environ, fetch, include_items=True)
    connection_id, site_id, project_id, project_key, board_id, board_type = pinned_jira_selection(environ)
    if (not isinstance(fixture, dict) or not all(isinstance(fixture.get(key), str) and fixture[key]
                                                 for key in ("tenant_id", "product_id", "project_id"))
            or not isinstance(fixture.get("owner"), dict) or not fixture["owner"].get("access_token")
            or not isinstance(fixture.get("observer"), dict) or not fixture["observer"].get("access_token")
            or fixture["observer"] is fixture["owner"]
            or fixture["observer"]["access_token"] == fixture["owner"]["access_token"]):
        raise SourcePrerequisite("S10 needs a separate authenticated Product observer to read the selected Jira board")
    base = provider.base_url + project_path(fixture) + "/jira-context/connections"

    def readback():
        repositories = github()
        def connection_state():
            connections = api_json(provider.request, fixture["observer"], "get", base, expected=(200,))
            items = connections.get("connections") if isinstance(connections, dict) else None
            if not isinstance(items, list) or len(items) > 500:
                raise ValueError("independent Jira connection differs from pinned Product scope")
            matches = [item for item in items if isinstance(item, dict) and item.get("id") == connection_id]
            if (len(matches) != 1 or matches[0].get("site_id") != site_id or
                    not isinstance(matches[0].get("revision"), str) or not matches[0]["revision"] or
                    matches[0].get("connection_method") not in ("service_account", "forge_app")):
                raise ValueError("independent Jira connection revision or method differs from pinned Product scope")
            return matches[0]["revision"], matches[0]["connection_method"]

        revision, method = connection_state()
        boards = []
        upstream_tool = None
        for index in range(5):
            query = urlencode({"kind": "boards", "query": project_key, "start_at": index * 50})
            response = api_json(provider.request, fixture["observer"], "get",
                                base + "/" + quote(connection_id, safe="") + "/resources?" + query,
                                expected=(200,))
            data = response.get("data") if isinstance(response, dict) else None
            if (not isinstance(data, dict) or data.get("startAt") != index * 50
                    or type(data.get("isLast")) is not bool or not isinstance(data.get("values"), list)
                    or len(data["values"]) > 50
                    or response.get("upstream_tool") not in ("listJiraBoards", "jira:boards")
                    or type(response.get("retrieved_at_ms")) is not int
                    or response["retrieved_at_ms"] <= 0):
                raise ValueError("independent Jira board page is incomplete")
            if upstream_tool is None:
                upstream_tool = response["upstream_tool"]
            elif response["upstream_tool"] != upstream_tool:
                raise ValueError("independent Jira board adapter changed during pagination")
            if (upstream_tool != {"service_account": "listJiraBoards", "forge_app": "jira:boards"}[method] or
                    connection_state() != (revision, method)):
                raise ValueError("independent Jira connection changed during board pagination")
            boards.extend(data["values"])
            if data["isLast"]:
                break
            if len(data["values"]) != 50:
                raise ValueError("independent Jira board page is incomplete")
        else:
            raise ValueError("independent Jira board search exceeded its page bound")
        selected = [board for board in boards if isinstance(board, dict) and str(board.get("id")) == board_id]
        if len(selected) != 1 or not isinstance(selected[0].get("location"), dict):
            raise ValueError("independent Jira board differs from pinned selection")
        board = selected[0]
        if (board.get("type") != board_type or str(board["location"].get("projectId")) != project_id
                or board["location"].get("projectKey") != project_key
                or not isinstance(board.get("name"), str) or not board["name"]
                or not jira_board_url_matches(board.get("self"), board_id)):
            raise ValueError("independent Jira board differs from pinned selection")
        return {"github": {"namespace": repositories["namespace"], "items": repositories["items"]},
                "jira": {"namespace": site_id, "items": [board]}}

    return readback


def pinned_product_operation_reader(provider, fixture):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite, api_json, project_path

    if (not isinstance(fixture, dict) or not all(isinstance(fixture.get(key), str) and fixture[key]
                                                 for key in ("tenant_id", "product_id", "project_id"))
            or not isinstance(fixture.get("owner"), dict) or not fixture["owner"].get("access_token")
            or not isinstance(fixture.get("observer"), dict) or not fixture["observer"].get("access_token")
            or fixture.get("observer") is fixture.get("owner")
            or fixture["observer"]["access_token"] == fixture["owner"]["access_token"]):
        raise SourcePrerequisite("S10 needs a separate authenticated Product operation observer")

    def readback(operation_id):
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError("Product operation identity is missing")
        result = api_json(provider.request, fixture["observer"], "get", provider.base_url + project_path(fixture)
                          + "/operations/" + quote(operation_id, safe=""), expected=(200,))
        if (not isinstance(result, dict) or result.get("id") != operation_id
                or result.get("tenant_id") != fixture["tenant_id"]
                or result.get("product_id") != fixture["product_id"]
                or result.get("project_id") != fixture["project_id"]
                or result.get("kind") != "discoverSources"):
            raise ValueError("independent Product operation identity differs from owned fixture")
        return result

    return readback


def product_devlake_discovery_attempt(provider, fixture, binding_id, attempt_key, *, cursor=None, environ=None):
    from tests.e2e.product_onboarding.product_v06_live import (
        SourcePrerequisite, api_json, idempotency_key, project_path,
    )

    environ = os.environ if environ is None else environ
    if (not isinstance(fixture, dict) or not isinstance(fixture.get("owner"), dict)
            or not fixture["owner"].get("access_token")
            or not all(isinstance(fixture.get(key), str) and fixture[key]
                       for key in ("tenant_id", "product_id", "project_id", "run_id"))
            or fixture.get("onboarding_session_id") is not None and
            (not isinstance(fixture["onboarding_session_id"], str) or not fixture["onboarding_session_id"])
            or not isinstance(fixture.get("s10_owned_binding_ids"), list)
            or not isinstance(binding_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", binding_id)
            or binding_id not in fixture["s10_owned_binding_ids"]
            or not isinstance(attempt_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", attempt_key)
            or cursor is not None and (not isinstance(cursor, str) or not cursor)):
        raise SourcePrerequisite("S10 needs a run-owned binding, actor session and bounded attempt key")
    read_operation = pinned_product_operation_reader(provider, fixture)
    pinned = pinned_github_reader(environ, include_items=True)
    base = provider.base_url + project_path(fixture)
    request = fixture["evidence_record"].request(provider.request) if fixture.get("evidence_record") else provider.request
    owner = fixture["owner"]
    bindings = api_json(request, owner, "get", base + "/bindings?limit=100", expected=(200,))
    if (not isinstance(bindings, dict) or bindings.get("next_cursor") is not None
            or not isinstance(bindings.get("items"), list)
            or len(bindings["items"]) > 100):
        raise SourcePrerequisite("S10 cannot prove the bounded owned binding inventory")
    matches = [item for item in bindings["items"] if isinstance(item, dict) and item.get("id") == binding_id]
    if len(matches) != 1 or matches[0].get("project_id") != fixture["project_id"] or matches[0].get("status") != "healthy":
        raise SourcePrerequisite("S10 selected source is not a healthy owned binding")
    independent = api_json(provider.request, fixture["observer"], "get", base + "/bindings?limit=100", expected=(200,))
    if (not isinstance(independent, dict) or independent.get("next_cursor") is not None
            or not isinstance(independent.get("items"), list) or len(independent["items"]) > 100):
        raise SourcePrerequisite("S10 cannot prove the bounded independent binding inventory")
    observed = [item for item in independent["items"] if isinstance(item, dict) and item.get("id") == binding_id]
    if (len(observed) != 1 or observed[0] != matches[0]
            or type(observed[0].get("generation")) is not int or observed[0]["generation"] < 1
            or type(observed[0].get("revision")) is not int or observed[0]["revision"] < 1
            or not isinstance(observed[0].get("source_revision"), str) or not observed[0]["source_revision"]):
        raise SourcePrerequisite("S10 independent binding identity or generation differs from the actor selection")
    selection = matches[0].get("selection")
    provider_before = pinned()
    if (not isinstance(selection, dict) or selection.get("provider") != "github"
            or selection.get("kind") != "repository"
            or selection.get("namespace") != environ["S10_GITHUB_NAMESPACE"]
            or str(selection.get("native_id")) not in provider_before["ids"]):
        raise SourcePrerequisite("S10 selected source differs from the pinned GitHub provider")
    session_id = fixture.get("onboarding_session_id")
    if session_id is None:
        initial_profile = api_json(request, owner, "get", base, expected=(200,))
        initial_revision = initial_profile.get("revision") if isinstance(initial_profile, dict) else None
        if type(initial_revision) is not int or initial_revision < 1:
            raise SourcePrerequisite("S10 Product published no profile revision for session startup")
        started = api_json(request, owner, "post", base + "/onboarding-sessions", body={}, headers={
            "Idempotency-Key": idempotency_key(fixture["run_id"], "s10-session"),
            "If-Profile-Revision": str(initial_revision),
        }, expected=(200, 201))
        session_id = started.get("id") if isinstance(started, dict) else None
        if (not isinstance(session_id, str) or not session_id
                or any(started.get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id"))):
            raise ValueError("S10 Product did not return the owned actor session")
        fixture["onboarding_session_id"] = session_id
    session = api_json(request, owner, "get", base + "/onboarding-sessions/" + quote(session_id, safe=""), expected=(200,))
    if (not isinstance(session, dict) or session.get("id") != session_id
            or any(session.get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id"))
            or session.get("state") not in ("open", "waiting_external")):
        raise SourcePrerequisite("S10 actor session differs from its owned Product fixture")
    profile = api_json(request, owner, "get", base, expected=(200,))
    revision = profile.get("revision") if isinstance(profile, dict) else None
    if type(revision) is not int or revision < 1:
        raise SourcePrerequisite("S10 Product published no profile revision for discovery")
    payload = {"adapter": "devlake", "binding_ids": [binding_id]}
    if cursor is not None:
        payload["cursor"] = cursor
    receipt = api_json(request, owner, "post", base + "/onboarding-sessions/" + quote(session_id, safe="")
                       + "/discoveries", body=payload, headers={
                           "Idempotency-Key": idempotency_key(fixture["run_id"], "s10-" + attempt_key),
                           "If-Profile-Revision": str(revision),
                       }, expected=(200, 202))
    operation_id = receipt.get("id") if isinstance(receipt, dict) else None
    if not isinstance(operation_id, str) or not operation_id:
        raise ValueError("S10 Product discovery returned no operation identity")
    readback = read_operation(operation_id)
    required = ("id", "tenant_id", "product_id", "project_id", "kind", "state", "coverage")
    if (any(key not in receipt or receipt[key] != readback.get(key) for key in required)
            or any((key in receipt) != (key in readback) or receipt.get(key) != readback.get(key)
                   for key in ("cursor", "checkpoint_sha256", "resources"))):
        raise ValueError("S10 Product discovery differs from separate authenticated operation readback")
    current = api_json(provider.request, fixture["observer"], "get", base + "/bindings?limit=100", expected=(200,))
    if (not isinstance(current, dict) or current.get("next_cursor") is not None
            or not isinstance(current.get("items"), list) or len(current["items"]) > 100):
        raise ValueError("S10 selected binding changed during discovery")
    latest = [item for item in current["items"] if isinstance(item, dict) and item.get("id") == binding_id]
    if len(latest) != 1 or latest[0] != observed[0]:
        raise ValueError("S10 selected binding changed during discovery")
    if pinned() != provider_before:
        raise ValueError("S10 independent GitHub source changed during discovery")
    return {"operation_id": operation_id, "receipt": receipt, "readback": readback,
            "binding": observed[0], "session_id": session_id}


def live_connector_case(request, case, oracle):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite
    from tests.e2e.product_onboarding.test_product_v06_live import owned_source_run

    if os.environ.get("S10_CONNECTORS_LIVE_ENABLED") != "1":
        pytest.skip("S10 needs authorized, pinned GitHub/Jira provider and owned Product fixtures")
    for variable in ("PRODUCT_EXPECTED_REVISION", "E2E_SCREENSHOT_DIR"):
        if not os.environ.get(variable):
            raise SourcePrerequisite("S10 needs " + variable + " from the authorized pinned workflow")
    read_provider_ids = pinned_github_reader(include_items=True) if case == "bounded_discovery" else None
    if case == "provider_reuse":
        pinned_github_reader()
        pinned_jira_selection(os.environ)

    def connector_ports(provider, fixture, directory, *, page):
        builder = getattr(provider, "s10_" + case + "_ports", None)
        if not callable(builder):
            raise SourcePrerequisite("S10 needs authenticated, independent provider, broker and Product readback ports for " + case)
        ports = builder(fixture, directory, page=page)
        if not isinstance(ports, dict):
            raise SourcePrerequisite("S10 needs authenticated Product cleanup ports")
        pinned_shared = pinned_jira_selection(os.environ)[:2] if case == "provider_reuse" else None
        ports = {**ports, "read_cleanup": pinned_product_cleanup_reader(provider, fixture, pinned_shared)}
        if read_provider_ids is not None:
            return {**ports, "read_provider_ids": read_provider_ids,
                    "read_operation": pinned_product_operation_reader(provider, fixture)}
        if case == "provider_reuse":
            return {**ports, "read_provider": pinned_provider_reuse_reader(provider, fixture),
                    "read_bindings": pinned_product_reuse_binding_reader(provider, fixture),
                    "read_operation": pinned_product_operation_reader(provider, fixture)}
        return ports

    with owned_source_run(request, builder=connector_ports, report="s10-" + case,
                          case="s10_" + case) as (fixture, ports, _):
        verify_connector_case(ports, oracle,
                              expected_product_id=fixture["product_id"] if case == "provider_reuse" else None,
                              require_provider_ids=case == "bounded_discovery", require_cleanup_readback=True)


def assert_two_provider_reuse(readback, connector_pages, gateway_receipts, bindings):
    providers = {"github": "repository", "jira": "tracker"}
    assert all(set(collection) == set(providers) for collection in (readback, connector_pages, gateway_receipts, bindings))
    for provider, kind in providers.items():
        source = readback[provider]
        namespace = bindings[provider]["namespace"]
        assert source["namespace"] == namespace and source["items"]
        native_ids = [str(item["id"]) for item in source["items"]]
        assert all(native_ids) and len(native_ids) == len(set(native_ids))
        assert all(isinstance(item.get("name"), str) and item["name"] for item in source["items"])
        source_names = {str(item["id"]): item["name"] for item in source["items"]}
        assert (type(bindings[provider]["generation"]) is int and bindings[provider]["generation"] >= 1
                and type(bindings[provider]["revision"]) is int and bindings[provider]["revision"] >= 1)
        if provider == "github":
            assert all(github_owner_namespace(item["owner"]) == namespace for item in source["items"])
            selection = bindings[provider]["selection"]
            assert (selection["provider"] == "github" and selection["kind"] == kind
                    and selection["namespace"] == namespace and selection["native_id"] in native_ids)
        else:
            selection = bindings[provider]["selection"]
            assert (selection["provider"] == "atlassian-mcp"
                    and selection["kind"] == kind
                    and selection["namespace"] == namespace
                    and selection["share_with_product"] is True
                    and selection["product_id"] == bindings[provider]["product_id"]
                    and len(source["items"]) == 1)
            board = source["items"][0]
            assert (type(selection["board_id"]) is int and str(selection["board_id"]) == str(board["id"]))
            assert selection["native_id"] == selection["jira_project_id"] + ":" + str(board["id"])
            assert (board["location"]["projectId"] == int(selection["jira_project_id"])
                    and board["location"]["projectKey"] == selection["jira_project_key"]
                    and board["type"] == selection["board_type"]
                    and jira_board_url_matches(board.get("self"), str(board["id"])))
        expected = {(kind, namespace, native_id) for native_id in native_ids}
        expected_revisions = {
            (kind, namespace, native_id): "observation-sha256:" + hashlib.sha256(
                "\0".join((kind, namespace, native_id, name)).encode()
            ).hexdigest()
            for native_id, name in source_names.items()
        }

        connector_items = []
        for index, page in enumerate(connector_pages[provider]):
            last = index == len(connector_pages[provider]) - 1
            assert page["contract_version"] == 1 and len(page["items"]) <= 100
            assert page["coverage"] == ("complete" if last else "partial")
            assert bool(page.get("next_cursor")) != last
            connector_items.extend(page["items"])
        assert all(item["provenance"] == "observation_only" for item in connector_items)

        gateway_items = []
        for index, receipt in enumerate(gateway_receipts[provider]):
            last = index == len(gateway_receipts[provider]) - 1
            assert receipt["state"] == "succeeded" and receipt["coverage"] == ("complete" if last else "partial")
            assert bool(receipt.get("cursor")) != last
            gateway_items.extend(receipt.get("resources", []))
        assert all(item["binding_id"] == bindings[provider]["id"] for item in gateway_items)
        assert len(connector_pages[provider]) == len(gateway_receipts[provider])
        for page, receipt in zip(connector_pages[provider], gateway_receipts[provider], strict=True):
            assert page["coverage"] == receipt["coverage"]
            assert len(page["items"]) == len(receipt.get("resources", []))
            fields = ("kind", "namespace", "native_id", "name", "source_revision")
            assert {tuple(item.get(field) for field in fields) for item in page["items"]} == {
                tuple(item.get(field) for field in fields) for item in receipt.get("resources", [])
            }

        for items in (connector_items, gateway_items):
            identities = [(item["kind"], item["namespace"], item["native_id"]) for item in items]
            assert len(identities) == len(expected) and set(identities) == expected
            assert all(item.get("name") == source_names[item["native_id"]]
                       and item.get("source_revision") == expected_revisions[
                           (item["kind"], item["namespace"], item["native_id"])] for item in items)


@pytest.fixture
def two_provider_readback():
    readback = {
        "github": {
            "namespace": "27",
            "items": [{"id": 35, "name": "catalog", "owner": {"id": 27}},
                      {"id": 36, "name": "payments", "owner": {"id": 27}}],
        },
        "jira": {"namespace": "registered-instance", "items": [{
            "id": 12, "name": "Planning", "type": "scrum",
            "self": "https://jira.invalid/rest/agile/1.0/board/12",
            "location": {"projectId": 7, "projectKey": "PLAN"},
        }]},
    }
    bindings = {
        "github": {"id": "github-binding", "namespace": "27", "generation": 1, "revision": 3,
                   "source_revision": "provider-revision",
                   "selection": {"provider": "github", "kind": "repository", "namespace": "27", "native_id": "35"}},
        "jira": {"id": "jira-binding", "namespace": "registered-instance", "product_id": "owned-product",
                 "generation": 1, "revision": 3, "source_revision": "provider-revision",
                 "selection": {"provider": "atlassian-mcp", "kind": "tracker", "namespace": "registered-instance",
                               "native_id": "7:12", "board_id": 12, "board_type": "scrum",
                               "jira_project_id": "7", "jira_project_key": "PLAN", "share_with_product": True,
                               "product_id": "owned-product"}},
    }
    observations = {
        ("repository", "27", "35"): ("catalog", "c82a06ac7d4b5f70b80fc89e0ee67c28407bad888bd6192386107ae626bc37ef"),
        ("repository", "27", "36"): ("payments", "d988e9eef0305a4e4e0b37b96a9f18585f8a99883e3dd5ed78d2dfad8d10f7d7"),
        ("tracker", "registered-instance", "12"): ("Planning", "c1d211add8c9f6f7d9e4ec4ab55e0178cf2ac341ac3c6bbbb0b2578ed35d5e23"),
    }

    def connector_item(kind, namespace, native_id):
        name, digest = observations[(kind, namespace, native_id)]
        return {
            "kind": kind,
            "namespace": namespace,
            "native_id": native_id,
            "provenance": "observation_only",
            "name": name,
            "source_revision": "observation-sha256:" + digest,
        }

    def gateway_item(kind, namespace, native_id, binding_id):
        name, digest = observations[(kind, namespace, native_id)]
        return {"kind": kind, "namespace": namespace, "native_id": native_id, "binding_id": binding_id,
                "name": name, "source_revision": "observation-sha256:" + digest}

    connector_pages = {
        "github": [
            {"contract_version": 1, "coverage": "partial", "next_cursor": "2", "items": [connector_item("repository", "27", "35")]},
            {"contract_version": 1, "coverage": "complete", "items": [connector_item("repository", "27", "36")]},
        ],
        "jira": [{"contract_version": 1, "coverage": "complete", "items": [connector_item("tracker", "registered-instance", "12")]}],
    }
    gateway_receipts = {
        "github": [
            {"state": "succeeded", "coverage": "partial", "cursor": "first-operation", "resources": [gateway_item("repository", "27", "35", "github-binding")]},
            {"state": "succeeded", "coverage": "complete", "resources": [gateway_item("repository", "27", "36", "github-binding")]},
        ],
        "jira": [
            {"state": "succeeded", "coverage": "complete", "resources": [gateway_item("tracker", "registered-instance", "12", "jira-binding")]}
        ],
    }
    for provider, receipts in gateway_receipts.items():
        for index, receipt in enumerate(receipts):
            receipt.update({"id": f"{provider}-operation-{index}", "tenant_id": "tenant-fixture",
                            "product_id": "owned-product", "project_id": "project-fixture",
                            "kind": "discoverSources"})
    return readback, connector_pages, gateway_receipts, bindings


def test_local_two_provider_readback_oracle(two_provider_readback):
    original = deepcopy(two_provider_readback)
    assert_two_provider_reuse(*two_provider_readback)
    assert two_provider_readback == original


@pytest.mark.parametrize("change", ["missing_provider", "foreign_namespace", "missing_record", "duplicate_record", "false_complete", "wrong_binding", "unavailable", "changed_provider_name", "forged_connector_revision", "forged_gateway_revision", "coordinated_forged_revision"])
def test_local_two_provider_oracle_rejects_false_green(two_provider_readback, change):
    readback, connector_pages, gateway_receipts, bindings = deepcopy(two_provider_readback)
    if change == "missing_provider":
        del readback["jira"]
    elif change == "foreign_namespace":
        connector_pages["github"][0]["items"][0]["namespace"] = "foreign-team"
    elif change == "missing_record":
        gateway_receipts["github"][1]["resources"] = []
    elif change == "duplicate_record":
        gateway_receipts["github"][1]["resources"][0]["native_id"] = "35"
    elif change == "false_complete":
        connector_pages["github"][0]["coverage"] = "complete"
    elif change == "wrong_binding":
        gateway_receipts["jira"][0]["resources"][0]["binding_id"] = "github-binding"
    elif change == "changed_provider_name":
        readback["github"]["items"][0]["name"] = "other-repository"
    elif change == "forged_connector_revision":
        connector_pages["github"][0]["items"][0]["source_revision"] = "observation-sha256:" + "a" * 64
    elif change == "forged_gateway_revision":
        gateway_receipts["jira"][0]["resources"][0]["source_revision"] = "observation-sha256:" + "a" * 64
    elif change == "coordinated_forged_revision":
        connector_pages["jira"][0]["items"][0]["source_revision"] = "observation-sha256:" + "a" * 64
        gateway_receipts["jira"][0]["resources"][0]["source_revision"] = "observation-sha256:" + "a" * 64
    else:
        gateway_receipts["jira"][0]["coverage"] = "unavailable"
    with pytest.raises(AssertionError):
        assert_two_provider_reuse(readback, connector_pages, gateway_receipts, bindings)


@pytest.mark.parametrize("change", ["gateway_page_swap", "connector_page_swap", "extra_gateway_page"])
def test_two_provider_reuse_refuses_uncorrelated_pages(two_provider_readback, change):
    readback, connector_pages, gateway_receipts, bindings = deepcopy(two_provider_readback)
    if change == "gateway_page_swap":
        first, second = gateway_receipts["github"]
        first["resources"], second["resources"] = second["resources"], first["resources"]
    elif change == "connector_page_swap":
        first, second = connector_pages["github"]
        first["items"], second["items"] = second["items"], first["items"]
    else:
        gateway_receipts["github"].insert(1, {
            "state": "succeeded", "coverage": "partial", "cursor": "extra-operation", "resources": [],
        })
    with pytest.raises(AssertionError):
        assert_two_provider_reuse(readback, connector_pages, gateway_receipts, bindings)


@pytest.mark.parametrize("change", ["board_id", "native_id", "project_id", "project_key",
                                    "board_type", "board_self", "self_http", "self_user", "self_query", "self_bad_port",
                                    "foreign_product", "unshared"])
def test_local_jira_board_oracle_rejects_changed_selection(two_provider_readback, change):
    readback, connector_pages, gateway_receipts, bindings = deepcopy(two_provider_readback)
    selection = bindings["jira"]["selection"]
    board = readback["jira"]["items"][0]
    if change == "board_id":
        selection["board_id"] = 13
    elif change == "native_id":
        selection["native_id"] = "8:12"
    elif change == "project_id":
        board["location"]["projectId"] = 8
    elif change == "project_key":
        board["location"]["projectKey"] = "OTHER"
    elif change == "board_type":
        board["type"] = "kanban"
    elif change == "board_self":
        board["self"] = "https://jira.invalid/rest/agile/1.0/board/13"
    elif change == "self_http":
        board["self"] = "http://jira.invalid/rest/agile/1.0/board/12"
    elif change == "self_user":
        board["self"] = "https://user@jira.invalid/rest/agile/1.0/board/12"
    elif change == "self_query":
        board["self"] += "?foreign=true"
    elif change == "self_bad_port":
        board["self"] = "https://jira.invalid:bad/rest/agile/1.0/board/12"
    elif change == "foreign_product":
        selection["product_id"] = "foreign"
    else:
        selection["share_with_product"] = False
    with pytest.raises(AssertionError):
        assert_two_provider_reuse(readback, connector_pages, gateway_receipts, bindings)


def assert_credential_lifecycle(grants, events):
    assert len(grants) == 2
    assert len({grant["tenant_id"] for grant in grants.values()}) == 1
    for field in ("project_id", "handle", "namespace"):
        assert len({grant[field] for grant in grants.values()}) == 2
    assert len(events) >= 2 and [event["phase"] for event in events[:2]] == ["start", "start"]
    assert {event["operation_id"] for event in events[:2]} == set(grants)
    assert all(events[index]["project_id"] == grants[events[index]["operation_id"]]["project_id"] for index in (0, 1))

    generations = {operation_id: grant["generation"] for operation_id, grant in grants.items()}
    revoked = set()
    denials = set()
    admitted = set()
    lifecycle = set()
    for event in events[2:]:
        operation_id = event["operation_id"]
        if event["phase"] == "rotate":
            assert operation_id in grants and operation_id not in revoked
            assert event["generation"] == generations[operation_id] + 1
            generations[operation_id] = event["generation"]
            lifecycle.add("rotate")
            continue
        if event["phase"] == "revoke":
            assert operation_id in grants
            revoked.add(operation_id)
            lifecycle.add("revoke")
            continue
        assert event["phase"] in ("dispatch", "page")
        grant = grants.get(operation_id)
        if grant is None:
            reason = "operation"
        elif event["project_id"] != grant["project_id"]:
            reason = "project"
        elif event["workload"] != grant["workload"]:
            reason = "workload"
        elif event["handle"] != grant["handle"]:
            reason = "handle"
        elif event["namespace"] != grant["namespace"]:
            reason = "namespace"
        elif operation_id in revoked:
            reason = "revoked"
        elif event["generation"] != generations[operation_id]:
            reason = "generation"
        else:
            reason = None
        if reason:
            denials.add(reason)
            assert event["coverage"] == "denied" and not event["records"]
            assert event["provider_calls"] == (1 if event["phase"] == "page" else 0)
        else:
            admitted.add(operation_id)
            assert event["coverage"] == "complete" and event["provider_calls"] == 1 and event["records"]
            assert all(
                record["project_id"] == grant["project_id"]
                and record["namespace"] == grant["namespace"]
                and record["native_id"]
                and not set(record) & {"secret", "handle", "credential_ref", "token", "authorization"}
                for record in event["records"]
            )
    assert lifecycle == {"rotate", "revoke"} and admitted == set(grants)
    assert denials == {"operation", "project", "workload", "handle", "namespace", "generation", "revoked"}


@pytest.fixture
def credential_lifecycle_trace():
    grants = {
        "operation-a": {"tenant_id": "tenant-fixture", "project_id": "project-a", "handle": "handle-a", "namespace": "team-a", "workload": "connector-api", "generation": 1},
        "operation-b": {"tenant_id": "tenant-fixture", "project_id": "project-b", "handle": "handle-b", "namespace": "team-b", "workload": "connector-api", "generation": 1},
    }

    def action(operation_id, phase, *, project_id=None, **changes):
        grant = grants[operation_id]
        return {
            "phase": phase,
            "operation_id": operation_id,
            "project_id": project_id or grant["project_id"],
            "handle": grant["handle"],
            "namespace": grant["namespace"],
            "workload": grant["workload"],
            "generation": grant["generation"],
            "coverage": "complete",
            "provider_calls": 1,
            "records": [{"project_id": grant["project_id"], "namespace": grant["namespace"], "native_id": operation_id}],
            **changes,
        }

    def denied(operation_id, phase, **changes):
        return {**action(operation_id, phase, **changes), "coverage": "denied", "provider_calls": 1 if phase == "page" else 0, "records": []}

    events = [
        {"phase": "start", "operation_id": "operation-a", "project_id": "project-a"},
        {"phase": "start", "operation_id": "operation-b", "project_id": "project-b"},
        action("operation-a", "dispatch"),
        action("operation-b", "dispatch"),
        denied("operation-a", "dispatch", project_id="project-b"),
        denied("operation-a", "dispatch", workload="foreign-workload"),
        denied("operation-a", "dispatch", handle="handle-b"),
        denied("operation-a", "dispatch", namespace="team-b"),
        {**denied("operation-a", "dispatch"), "operation_id": "unissued-operation"},
        {"phase": "rotate", "operation_id": "operation-a", "generation": 2},
        denied("operation-a", "page"),
        action("operation-a", "page", generation=2),
        {"phase": "revoke", "operation_id": "operation-b"},
        denied("operation-b", "page"),
    ]
    return grants, events


def test_local_credential_lifecycle_controls(credential_lifecycle_trace):
    original = deepcopy(credential_lifecycle_trace)
    assert_credential_lifecycle(*credential_lifecycle_trace)
    assert credential_lifecycle_trace == original


@pytest.mark.parametrize("index,change", [
    (0, {"operation_id": "operation-b"}),
    (3, {"records": [{"project_id": "project-a", "namespace": "team-b", "native_id": "foreign"}]}),
    (3, {"records": [{"project_id": "project-b", "namespace": "team-b", "native_id": "b", "credential_ref": "fixture-ref"}]}),
    (4, {"coverage": "complete"}),
    (5, {"provider_calls": 1}),
    (6, {"records": [{"native_id": "leaked"}]}),
    (9, {"generation": 1}),
    (10, {"coverage": "complete"}),
    (12, {"operation_id": "operation-a"}),
    (13, {"coverage": "complete"}),
])
def test_local_credential_lifecycle_controls_reject_false_green(credential_lifecycle_trace, index, change):
    grants, events = deepcopy(credential_lifecycle_trace)
    events[index].update(change)
    with pytest.raises(AssertionError):
        assert_credential_lifecycle(grants, events)


def assert_bounded_discovery(binding, provider_ids, attempts):
    assert binding["id"] and binding["namespace"] and binding["generation"] >= 1
    assert provider_ids and len(provider_ids) == len(set(provider_ids))
    assert len(attempts) == 3 and len({attempt["process_id"] for attempt in attempts}) >= 2
    assert len({attempt["operation_id"] for attempt in attempts}) == len(attempts)
    assert [attempt["receipt"]["coverage"] for attempt in attempts] == [
        "partial", "unavailable", "complete"]
    assert attempts[0]["process_id"] != attempts[1]["process_id"]
    expected_cursor = 1
    admitted = []
    parent = None
    for attempt in attempts:
        assert attempt["parent_cursor"] == parent and attempt["request_cursor"] == expected_cursor
        assert 0 < attempt["elapsed_seconds"] <= 30 and 1 <= len(attempt["calls"]) <= 5
        resources = []
        unavailable = False
        for index, call in enumerate(attempt["calls"]):
            assert call["cursor"] == expected_cursor and 1 <= call["limit"] <= 100
            assert len(call["items"]) <= call["limit"]
            if call["coverage"] == "unavailable":
                assert (index == len(attempt["calls"]) - 1 and not resources
                        and not call["items"] and not call.get("next_cursor"))
                unavailable = True
                break
            assert call["coverage"] in ("partial", "complete")
            next_cursor = call.get("next_cursor")
            assert (call["coverage"] == "partial") == bool(next_cursor)
            if next_cursor:
                assert set(next_cursor) == {"contract_version", "cursor", "binding_id", "generation", "namespace"}
                assert next_cursor["contract_version"] == 1 and isinstance(next_cursor["cursor"], str) and next_cursor["cursor"]
                assert next_cursor != expected_cursor
                assert (next_cursor["binding_id"], next_cursor["generation"], next_cursor["namespace"]) == (
                    binding["id"], binding["generation"], binding["namespace"]
                )
            expected_cursor = next_cursor or 1
            resources.extend(call["items"])
        receipt = attempt["receipt"]
        readback = attempt["readback"]
        assert readback["id"] == attempt["operation_id"] and readback["kind"] == "discoverSources"
        assert readback["state"] == "succeeded" and readback["coverage"] == receipt["coverage"]
        assert readback.get("resources", []) == receipt["resources"]
        assert readback.get("cursor") == receipt.get("cursor")
        assert readback.get("checkpoint_sha256") == receipt.get("checkpoint_sha256")
        assert receipt["coverage"] == ("unavailable" if unavailable else "partial" if expected_cursor != 1 else "complete")
        if isinstance(expected_cursor, dict):
            assert receipt["checkpoint_sha256"] == hashlib.sha256(
                json.dumps(expected_cursor, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
        else:
            assert "checkpoint_sha256" not in receipt
        assert receipt["page"] == expected_cursor and bool(receipt.get("cursor")) == (expected_cursor != 1)
        assert receipt["resources"] == resources
        assert all(item["binding_id"] == binding["id"] and item["namespace"] == binding["namespace"] for item in resources)
        admitted.extend(item["native_id"] for item in resources)
        if expected_cursor != 1:
            assert receipt["cursor"] == attempt["operation_id"]
            parent = attempt["operation_id"]
    assert expected_cursor == 1 and admitted == provider_ids


@pytest.fixture
def bounded_discovery_trace():
    binding = {"id": "fixture-binding", "namespace": "27", "provider": "github", "generation": 1}
    continuation = {"contract_version": 1, "cursor": "page-two", "binding_id": binding["id"], "generation": 1, "namespace": "27"}

    def item(native_id):
        name = {"35": "catalog", "36": "payments"}[native_id]
        digest = hashlib.sha256("\0".join(("repository", binding["namespace"], native_id, name)).encode()).hexdigest()
        return {"binding_id": binding["id"], "namespace": binding["namespace"], "native_id": native_id,
                "kind": "repository", "name": name, "provenance": "observation_only",
                "source_revision": "observation-sha256:" + digest}

    def attempt(operation_id, process_id, parent, cursor, coverage, items, next_cursor):
        receipt = {"coverage": coverage, "resources": items, "page": next_cursor or cursor}
        if coverage == "complete":
            receipt["page"] = 1
        else:
            receipt["cursor"] = operation_id
        if isinstance(receipt["page"], dict):
            receipt["checkpoint_sha256"] = hashlib.sha256(
                json.dumps(receipt["page"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {
            "operation_id": operation_id,
            "process_id": process_id,
            "parent_cursor": parent,
            "request_cursor": cursor,
            "elapsed_seconds": 2,
            "calls": [{
                "cursor": cursor,
                "limit": 100,
                "coverage": coverage,
                "items": items,
                "next_cursor": next_cursor if coverage == "partial" else None,
            }],
            "receipt": receipt,
            "readback": {"id": operation_id, "tenant_id": "tenant-fixture", "product_id": "owned-product",
                         "project_id": "project-fixture", "kind": "discoverSources", "state": "succeeded",
                         **{key: value for key, value in receipt.items() if key != "page"}},
        }

    first = attempt("operation-one", "worker-one", None, 1, "partial", [item("35")], continuation)
    throttled = attempt("operation-two", "worker-two", first["operation_id"], continuation, "unavailable", [], None)
    resumed = attempt("operation-three", "worker-two", throttled["operation_id"], continuation, "complete", [item("36")], None)
    return binding, ["35", "36"], [first, throttled, resumed]


def test_local_bounded_restart_oracle(bounded_discovery_trace):
    original = deepcopy(bounded_discovery_trace)
    assert_bounded_discovery(*bounded_discovery_trace)
    assert bounded_discovery_trace == original


@pytest.mark.parametrize("change", [
    "skipped_page", "foreign_namespace", "stale_generation", "missing_readback", "admitted_throttle",
    "false_complete", "oversize_page", "too_many_calls", "slow_attempt", "duplicate_record",
    "missing_record", "replayed_operation", "repeated_cursor", "unavailable_healthy",
    "missing_checkpoint", "changed_checkpoint",
])
def test_local_bounded_restart_oracle_rejects_false_green(bounded_discovery_trace, change):
    binding, provider_ids, attempts = deepcopy(bounded_discovery_trace)
    first, throttled, resumed = attempts
    if change == "skipped_page":
        resumed["request_cursor"] = 1
    elif change == "foreign_namespace":
        first["calls"][0]["next_cursor"]["namespace"] = "other-team"
    elif change == "stale_generation":
        binding["generation"] = 2
    elif change == "missing_readback":
        throttled["readback"]["checkpoint_sha256"] = None
    elif change == "admitted_throttle":
        throttled["receipt"]["resources"] = [first["receipt"]["resources"][0]]
    elif change == "false_complete":
        first["receipt"]["coverage"] = "complete"
    elif change == "oversize_page":
        first["calls"][0]["limit"] = 101
    elif change == "too_many_calls":
        first["calls"] = first["calls"] * 6
    elif change == "slow_attempt":
        first["elapsed_seconds"] = 31
    elif change == "duplicate_record":
        resumed["calls"][0]["items"][0]["native_id"] = "35"
    elif change == "missing_record":
        provider_ids.append("37")
    elif change == "replayed_operation":
        resumed["operation_id"] = throttled["operation_id"]
    elif change == "repeated_cursor":
        first["calls"].append({**first["calls"][0], "cursor": first["calls"][0]["next_cursor"]})
    elif change == "missing_checkpoint":
        first["receipt"].pop("checkpoint_sha256")
    elif change == "changed_checkpoint":
        throttled["receipt"]["checkpoint_sha256"] = "0" * 64
    else:
        throttled["receipt"]["coverage"] = "complete"
    with pytest.raises(AssertionError):
        assert_bounded_discovery(binding, provider_ids, attempts)


@pytest.mark.parametrize("change", ["throttle_omitted", "hidden_page", "restart_delayed"])
def test_local_bounded_restart_refuses_missing_phase_or_hidden_page(bounded_discovery_trace, change):
    binding, provider_ids, attempts = deepcopy(bounded_discovery_trace)
    first, throttled, resumed = attempts
    if change == "throttle_omitted":
        cursor = {**throttled["request_cursor"], "cursor": "page-three"}
        throttled["calls"][0].update(coverage="partial", next_cursor=cursor)
        throttled["receipt"].update(coverage="partial", page=cursor)
        throttled["readback"] = deepcopy(throttled["receipt"])
        resumed["request_cursor"] = cursor
        resumed["calls"][0]["cursor"] = cursor
    elif change == "hidden_page":
        throttled["calls"].append({**throttled["calls"][0], "coverage": "complete",
                                   "items": [{"binding_id": binding["id"],
                                              "namespace": binding["namespace"], "native_id": "37"}]})
    else:
        first["process_id"] = throttled["process_id"]
        resumed["process_id"] = "worker-three"
    with pytest.raises(AssertionError):
        assert_bounded_discovery(binding, provider_ids, attempts)


def assert_deployment_gate(evidence):
    required = {(surface, flag) for surface in ("gateway", "go", "broker") for flag in (None, "false", "invalid")}
    disabled = evidence["disabled"]
    assert {(item["surface"], item["flag"]) for item in disabled} == required and len(disabled) == len(required)
    for item in disabled:
        assert item["code"] == "feature_disabled"
        assert (item["provider_requests"], item["new_jobs"], item["imported_records"]) == (0, 0, 0)

    admission = evidence["admission"]
    assert admission["surface"] == "gateway" and admission["flag"] == "true"
    assert admission["module_enabled"] is False and admission["code"] == "feature_disabled"
    unavailable = evidence["unauthorized"]
    assert unavailable["surface"] == "gateway" and unavailable["flag"] == "true"
    assert unavailable["module_enabled"] is True and unavailable["authority"] is False
    assert unavailable["code"] == "connector_unavailable"
    foreign = evidence["foreign_actor"]
    assert foreign["surface"] == "gateway" and foreign["code"] == "not_found"
    for item in (admission, unavailable, foreign):
        assert (item["provider_requests"], item["new_jobs"], item["imported_records"]) == (0, 0, 0)

    pending = evidence["pending"]
    assert {item["disabled_by"] for item in pending} == {"master", "admission"} and len(pending) == 2
    for item in pending:
        assert item["provider_requests_before"] == item["provider_requests_after"] == 1
        assert item["operation_state"] == "cancelled" and item["coverage"] == "denied"
        assert not item["resources"] and not item.get("cursor") and item["imported_records"] == 0

    native = evidence["native"]
    assert native["adapter"] == "native" and native["flag"] is None
    assert native["provider_requests"] == 1 and native["coverage"] == "complete" and native["resources"] == ["native-repository"]


@pytest.fixture
def deployment_gate_trace():
    def refusal(surface, flag, code="feature_disabled"):
        return {"surface": surface, "flag": flag, "code": code, "provider_requests": 0, "new_jobs": 0, "imported_records": 0}

    disabled = [
        refusal(surface, flag)
        for surface in ("gateway", "go", "broker")
        for flag in (None, "false", "invalid")
    ]
    pending = [
        {"disabled_by": gate, "provider_requests_before": 1, "provider_requests_after": 1,
         "operation_state": "cancelled", "coverage": "denied", "resources": [], "cursor": None, "imported_records": 0}
        for gate in ("master", "admission")
    ]
    return {
        "disabled": disabled,
        "admission": {**refusal("gateway", "true"), "module_enabled": False},
        "unauthorized": {**refusal("gateway", "true", "connector_unavailable"), "module_enabled": True, "authority": False},
        "foreign_actor": refusal("gateway", "false", "not_found"),
        "pending": pending,
        "native": {"adapter": "native", "flag": None, "provider_requests": 1, "coverage": "complete", "resources": ["native-repository"]},
    }


def test_local_deployment_gate_controls(deployment_gate_trace):
    original = deepcopy(deployment_gate_trace)
    assert_deployment_gate(deployment_gate_trace)
    assert deployment_gate_trace == original


@pytest.mark.parametrize("change", [
    "missing_surface", "missing_flag", "false_healthy", "provider_request", "new_job", "imported_record",
    "flag_grants_access", "foreign_actor_leaks", "pending_page_admitted", "pending_cursor", "late_provider_request",
    "pending_import", "native_disabled",
])
def test_local_deployment_gate_rejects_false_green(deployment_gate_trace, change):
    evidence = deepcopy(deployment_gate_trace)
    if change == "missing_surface":
        evidence["disabled"] = [item for item in evidence["disabled"] if item["surface"] != "broker"]
    elif change == "missing_flag":
        evidence["disabled"].pop()
    elif change == "false_healthy":
        evidence["disabled"][0]["code"] = "healthy"
    elif change == "provider_request":
        evidence["disabled"][1]["provider_requests"] = 1
    elif change == "new_job":
        evidence["admission"]["new_jobs"] = 1
    elif change == "imported_record":
        evidence["unauthorized"]["imported_records"] = 1
    elif change == "flag_grants_access":
        evidence["unauthorized"]["code"] = "complete"
    elif change == "foreign_actor_leaks":
        evidence["foreign_actor"]["code"] = "feature_disabled"
    elif change == "pending_page_admitted":
        evidence["pending"][0]["resources"] = ["late-repository"]
    elif change == "pending_cursor":
        evidence["pending"][1]["cursor"] = "late-page"
    elif change == "late_provider_request":
        evidence["pending"][0]["provider_requests_after"] = 2
    elif change == "pending_import":
        evidence["pending"][1]["imported_records"] = 1
    else:
        evidence["native"]["coverage"] = "feature_disabled"
    with pytest.raises(AssertionError):
        assert_deployment_gate(evidence)


@pytest.mark.live_only
def test_provider_reuse(request):
    live_connector_case(request, "provider_reuse", assert_two_provider_reuse)


@pytest.mark.live_only
def test_credential_lifecycle(request):
    live_connector_case(request, "credential_lifecycle", assert_credential_lifecycle)


@pytest.mark.live_only
def test_bounded_discovery(request):
    live_connector_case(request, "bounded_discovery", assert_bounded_discovery)


@pytest.mark.live_only
def test_deployment_gate(request):
    live_connector_case(request, "deployment_gate", assert_deployment_gate)


def test_live_selector_refuses_missing_fixture_or_authenticated_ports(monkeypatch):
    from contextlib import contextmanager

    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite
    from tests.e2e.product_onboarding import test_product_v06_live

    for variable in ("S10_CONNECTORS_LIVE_ENABLED", "PRODUCT_EXPECTED_REVISION", "E2E_SCREENSHOT_DIR"):
        monkeypatch.delenv(variable, raising=False)
    with pytest.raises(pytest.skip.Exception):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    monkeypatch.setenv("S10_CONNECTORS_LIVE_ENABLED", "1")
    with pytest.raises(SourcePrerequisite, match="PRODUCT_EXPECTED_REVISION"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    monkeypatch.setenv("PRODUCT_EXPECTED_REVISION", "a" * 40)
    monkeypatch.setenv("E2E_SCREENSHOT_DIR", "/private/fixture")
    monkeypatch.setenv("S10_GITHUB_NAMESPACE", "27")
    monkeypatch.setenv("S10_GITHUB_REPOSITORY_IDS", "35")
    monkeypatch.setenv("GH_TOKEN", "test-only-observer-token")
    for name, value in {"S10_JIRA_CONNECTION_ID": "connection-fixture", "S10_JIRA_SITE_ID": "registered-instance",
                        "S10_JIRA_PROJECT_ID": "7", "S10_JIRA_PROJECT_KEY": "PLAN",
                        "S10_JIRA_BOARD_ID": "12", "S10_JIRA_BOARD_TYPE": "scrum"}.items():
        monkeypatch.setenv(name, value)

    @contextmanager
    def fixture_run(_, *, builder, report, case):
        assert report == "s10-provider_reuse" and case == "s10_provider_reuse"
        builder(object(), {"run_id": "owned"}, None, page=object())
        yield

    monkeypatch.setattr(test_product_v06_live, "owned_source_run", fixture_run)
    with pytest.raises(SourcePrerequisite, match="authenticated, independent"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)


def test_s10_product_fixture_cases_are_separate_and_once_only():
    from types import SimpleNamespace

    from tests.e2e.new_ui.product_fixture_provider import BrowserFixtureProvider
    from tests.e2e.new_ui.product_recovery import S10_CASES

    class State:
        binding = {"run_id": "product-123-1", "tenant_id": "tenant-fixture", "actor_id": "actor-fixture",
                   "source_revision": "a" * 40}

        def __init__(self):
            self.document = {"cases": {}}

        def save(self, document):
            self.document = deepcopy(document)

    provider = object.__new__(BrowserFixtureProvider)
    provider.state = State()
    provider.binding = provider.state.binding
    provider.run_id = provider.binding["run_id"]
    provider.request = object()
    provider.base_url = "https://product.invalid"
    provider.owner = {"access_token": "test-only-owner-token"}
    provider.observer = {"access_token": "test-only-observer-token"}
    provider.nonmember = {}
    provider.frontend = {}
    provider.evidence_context = {}
    provider.membership = SimpleNamespace(revoke=lambda _: None)
    provider.snapshot = lambda: {"shared": "unchanged"}
    provider.cleanup = lambda case, _: {"case": case, "fixture_removed": True}
    original_run = provider.run
    names = []

    def run(case, document):
        original_run(case, document)
        names.append(document["request"]["name"])
        return SimpleNamespace(record_intent=lambda body, key: None,
                               reconcile=lambda request, base_url: {"product_id": "product-" + case,
                                                                    "project_id": "project-" + case})

    provider.run = run
    for case in S10_CASES:
        record = SimpleNamespace(request=lambda request: request, cleanup=[])
        with provider.fixture(case, record) as fixture:
            assert fixture["product_id"] == "product-" + case
            assert fixture["state_store"].case == case
        assert record.cleanup == [{"case": case, "fixture_removed": True}]
    assert names == ["eval-product-product-123-1-" + case for case in S10_CASES]
    assert set(provider.state.document["cases"]) == set(S10_CASES)
    for case in (S10_CASES[0], "s10_unlisted"):
        with pytest.raises(ValueError, match="recover the original case"):
            with provider.fixture(case, SimpleNamespace(request=lambda request: request, cleanup=[])):
                pytest.fail("duplicate or unlisted fixture acquired")


@pytest.mark.parametrize("case, oracle", [("credential_lifecycle", assert_credential_lifecycle),
                                            ("deployment_gate", assert_deployment_gate)])
def test_s10_live_selector_chooses_distinct_product_case_before_ports(monkeypatch, case, oracle):
    from contextlib import contextmanager

    from tests.e2e.product_onboarding import test_product_v06_live
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    for name, value in {"S10_CONNECTORS_LIVE_ENABLED": "1", "PRODUCT_EXPECTED_REVISION": "a" * 40,
                        "E2E_SCREENSHOT_DIR": "/private/fixture"}.items():
        monkeypatch.setenv(name, value)

    @contextmanager
    def fixture_run(_, *, builder, report, **kwargs):
        assert report == "s10-" + case and kwargs == {"case": "s10_" + case}
        builder(object(), {"run_id": "owned"}, None, page=None)
        yield

    monkeypatch.setattr(test_product_v06_live, "owned_source_run", fixture_run)
    with pytest.raises(SourcePrerequisite, match="authenticated, independent"):
        live_connector_case(None, case, oracle)


def test_live_selector_passes_only_with_oracle_and_retired_owned_bindings(two_provider_readback):
    events = []

    def cleanup():
        events.append("cleanup")
        return {"remaining_owned_binding_ids": [], "shared_connections_retained": True}

    ports = {"observe": lambda: deepcopy(two_provider_readback), "cleanup": cleanup,
             "read_provider": lambda: deepcopy(two_provider_readback[0]),
             "read_bindings": lambda: deepcopy(two_provider_readback[3]),
             "read_operation": lambda operation_id: next(
                 deepcopy(receipt) for receipts in two_provider_readback[2].values()
                 for receipt in receipts if receipt["id"] == operation_id)}
    verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    assert events == ["cleanup"]
    foreign = deepcopy(two_provider_readback)
    foreign[3]["jira"]["product_id"] = "foreign-product"
    foreign[3]["jira"]["selection"]["product_id"] = "foreign-product"
    ports["observe"] = lambda: foreign
    with pytest.raises(AssertionError):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    assert events == ["cleanup", "cleanup"]


def test_live_selector_refuses_claimed_cleanup_without_independent_product_readback(two_provider_readback):
    ports = {"observe": lambda: deepcopy(two_provider_readback),
             "read_provider": lambda: deepcopy(two_provider_readback[0]),
             "cleanup": lambda: {"remaining_owned_binding_ids": [], "shared_connections_retained": True}}
    with pytest.raises(AssertionError, match="separate authenticated Product cleanup readback"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product",
                              require_cleanup_readback=True)
    ports["read_bindings"] = lambda: deepcopy(two_provider_readback[3])
    ports["read_operation"] = lambda operation_id: next(
        deepcopy(receipt) for receipts in two_provider_readback[2].values()
        for receipt in receipts if receipt["id"] == operation_id)
    ports["read_cleanup"] = lambda: {"remaining_owned_binding_ids": ["still-linked"],
                                     "shared_connections_retained": True}
    with pytest.raises(AssertionError, match="independent Product cleanup differs"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product",
                              require_cleanup_readback=True)
    ports["read_cleanup"] = lambda: {"remaining_owned_binding_ids": [], "shared_connections_retained": False}
    with pytest.raises(AssertionError, match="independent Product cleanup differs"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product",
                              require_cleanup_readback=True)


@pytest.mark.parametrize("change", [None, "linked", "foreign_project", "missing_binding", "duplicate_binding",
                                    "hidden_binding_page", "changed_shared_connection", "missing_connections",
                                    "missing_shared_connection"])
def test_pinned_product_cleanup_reader_refuses_false_green(change):
    from types import SimpleNamespace
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    fixture = {"tenant_id": "tenant-fixture", "product_id": "owned-product", "project_id": "project-fixture",
               "owner": {"access_token": "test-only-actor-token"},
               "observer": {"access_token": "test-only-observer-token"},
               "s10_owned_binding_ids": ["binding-fixture"]}
    binding = {"id": "binding-fixture", "project_id": "project-fixture", "status": "unlinked"}
    bindings = {"items": [binding], "next_cursor": None}
    connections = {"connections": [{"id": "shared-fixture", "site_id": "site-fixture"}]}
    calls = []

    def get(url, **options):
        calls.append(url)
        assert options["headers"]["Authorization"] == "Bearer test-only-observer-token"
        assert url.startswith("https://product.invalid/api/v1/products/owned-product/projects/project-fixture/")
        if url.endswith("/jira-context/connections"):
            if len(calls) > 1 and change == "changed_shared_connection":
                return SimpleNamespace(status=200, headers={}, json=lambda: {"connections": []})
            if len(calls) > 1 and change == "missing_connections":
                return SimpleNamespace(status=200, headers={}, json=lambda: {})
            return SimpleNamespace(status=200, headers={}, json=lambda: connections)
        assert url.endswith("/bindings?limit=100")
        return SimpleNamespace(status=200, headers={}, json=lambda: bindings)

    provider = SimpleNamespace(base_url="https://product.invalid", request=SimpleNamespace(get=get))
    if change == "missing_shared_connection":
        connections["connections"] = []
        with pytest.raises(SourcePrerequisite, match="selected shared Jira connection"):
            pinned_product_cleanup_reader(provider, fixture, ("shared-fixture", "site-fixture"))
        assert len(calls) == 1
        return
    reader = pinned_product_cleanup_reader(provider, fixture, ("shared-fixture", "site-fixture"))
    if change == "linked":
        binding["status"] = "healthy"
    elif change == "foreign_project":
        binding["project_id"] = "other-project"
    elif change == "missing_binding":
        bindings["items"] = []
    elif change == "duplicate_binding":
        bindings["items"].append(deepcopy(binding))
    elif change == "hidden_binding_page":
        bindings["next_cursor"] = "more-bindings"
    if change in ("missing_binding", "duplicate_binding", "hidden_binding_page", "missing_connections"):
        with pytest.raises(ValueError, match="independent Product"):
            reader()
    else:
        assert reader() == {"remaining_owned_binding_ids": ["binding-fixture"] if change in ("linked", "foreign_project") else [],
                            "shared_connections_retained": change != "changed_shared_connection"}
    assert len(calls) in (2, 3)


@pytest.mark.parametrize("change", ["missing_ids", "duplicate_ids", "missing_observer", "reused_token"])
def test_pinned_product_cleanup_reader_refuses_unowned_or_unobserved_fixture(change):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    fixture = {"tenant_id": "tenant-fixture", "product_id": "owned-product", "project_id": "project-fixture",
               "owner": {"access_token": "test-only-actor-token"},
               "observer": {"access_token": "test-only-observer-token"},
               "s10_owned_binding_ids": ["binding-fixture"]}
    if change == "missing_ids":
        fixture["s10_owned_binding_ids"] = []
    elif change == "duplicate_ids":
        fixture["s10_owned_binding_ids"].append("binding-fixture")
    elif change == "missing_observer":
        fixture["observer"] = None
    else:
        fixture["observer"]["access_token"] = fixture["owner"]["access_token"]
    with pytest.raises(SourcePrerequisite, match="pinned run-owned bindings"):
        pinned_product_cleanup_reader(None, fixture)


def test_live_reuse_refuses_absent_or_changed_independent_provider_readback(two_provider_readback):
    cleaned = []
    ports = {
        "observe": lambda: deepcopy(two_provider_readback),
        "cleanup": lambda: cleaned.append(True) or {
            "remaining_owned_binding_ids": [], "shared_connections_retained": True},
    }
    with pytest.raises(AssertionError, match="separate authenticated provider readback"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    changed = deepcopy(two_provider_readback[0])
    changed["jira"]["items"][0]["name"] = "changed native board"
    ports["read_provider"] = lambda: changed
    with pytest.raises(AssertionError, match="independent provider readback changed"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    assert cleaned == [True, True]


@pytest.mark.parametrize("change", ["jira_native_id", "github_native_id", "generation", "revision", "source_revision"])
def test_live_reuse_refuses_absent_or_changed_independent_binding_readback(two_provider_readback, change):
    cleaned = []
    ports = {
        "observe": lambda: deepcopy(two_provider_readback),
        "read_provider": lambda: deepcopy(two_provider_readback[0]),
        "cleanup": lambda: cleaned.append(True) or {
            "remaining_owned_binding_ids": [], "shared_connections_retained": True},
    }
    with pytest.raises(AssertionError, match="separate authenticated Product binding readback"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    changed = deepcopy(two_provider_readback[3])
    if change == "jira_native_id":
        changed["jira"]["selection"]["native_id"] = "foreign-board"
    elif change == "github_native_id":
        changed["github"]["selection"]["native_id"] = "36"
    else:
        changed["github"][change] = "different" if change == "source_revision" else changed["github"][change] + 1
    ports["read_bindings"] = lambda: changed
    with pytest.raises(AssertionError, match="independent Product binding selection changed"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    assert cleaned == [True, True]


@pytest.mark.parametrize("change", ["missing_reader", "missing_id", "duplicate_id", "changed_scope",
                                    "changed_resources", "changed_state", "changed_cursor"])
def test_live_reuse_refuses_unverified_product_operations(two_provider_readback, change):
    observations = deepcopy(two_provider_readback)
    independent = {receipt["id"]: deepcopy(receipt) for receipts in two_provider_readback[2].values()
                   for receipt in receipts}
    cleaned = []
    ports = {
        "observe": lambda: observations,
        "read_provider": lambda: deepcopy(two_provider_readback[0]),
        "read_bindings": lambda: deepcopy(two_provider_readback[3]),
        "read_operation": lambda operation_id: deepcopy(independent[operation_id]),
        "cleanup": lambda: cleaned.append(True) or {
            "remaining_owned_binding_ids": [], "shared_connections_retained": True},
    }
    receipt = observations[2]["jira"][0]
    if change == "missing_reader":
        del ports["read_operation"]
    elif change == "missing_id":
        del receipt["id"]
    elif change == "duplicate_id":
        receipt["id"] = observations[2]["github"][0]["id"]
    elif change == "changed_scope":
        receipt["project_id"] = "foreign-project"
    elif change == "changed_resources":
        receipt["resources"][0]["name"] = "forged"
    elif change == "changed_state":
        receipt["state"] = "pending"
    else:
        receipt["cursor"] = "forged-cursor"
    with pytest.raises(AssertionError, match="Product operation|Product continuation"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")
    assert cleaned == [True]


def controlled_github_readback(namespace="27", ids=("35", "36")):
    names = {"35": "catalog", "36": "payments"}
    return {"namespace": namespace, "ids": list(ids),
            "items": [{"id": int(native_id), "name": names.get(native_id, "other"),
                       "owner": {"id": int(namespace)}} for native_id in ids]}


def test_live_bounded_discovery_requires_independent_provider_ids(bounded_discovery_trace):
    cleaned = []
    ports = {
        "observe": lambda: deepcopy(bounded_discovery_trace),
        "cleanup": lambda: cleaned.append(True) or {
            "remaining_owned_binding_ids": [], "shared_connections_retained": True},
    }
    with pytest.raises(AssertionError,
                       match="separate authenticated provider identities"):
        verify_connector_case(ports, assert_bounded_discovery,
                              require_provider_ids=True)
    ports["read_provider_ids"] = lambda: controlled_github_readback(ids=("35", "37"))
    with pytest.raises(AssertionError, match="independent provider identities changed"):
        verify_connector_case(ports, assert_bounded_discovery,
                              require_provider_ids=True)
    ports["read_provider_ids"] = lambda: controlled_github_readback(namespace="28")
    with pytest.raises(AssertionError):
        verify_connector_case(ports, assert_bounded_discovery, require_provider_ids=True)
    ports["read_provider_ids"] = controlled_github_readback
    with pytest.raises(AssertionError, match="separate authenticated Product operation"):
        verify_connector_case(ports, assert_bounded_discovery, require_provider_ids=True)
    ports["read_operation"] = lambda operation_id: next(
        attempt["readback"] for attempt in bounded_discovery_trace[2] if attempt["operation_id"] == operation_id)
    verify_connector_case(ports, assert_bounded_discovery, require_provider_ids=True)
    unchanged = ports["read_operation"]
    ports["read_operation"] = lambda operation_id: {
        **unchanged(operation_id), "checkpoint_sha256": "0" * 64}
    with pytest.raises(AssertionError, match="independent Product continuation changed"):
        verify_connector_case(ports, assert_bounded_discovery, require_provider_ids=True)
    assert cleaned == [True] * 6


@pytest.mark.parametrize("change", ["missing_names", "changed_name", "changed_id", "changed_owner",
                                    "changed_resource_name", "changed_revision", "missing_revision",
                                    "changed_provenance", "changed_kind", "changed_namespace"])
def test_live_bounded_discovery_refuses_changed_independent_repository(bounded_discovery_trace, change):
    recorded = deepcopy(bounded_discovery_trace)
    provider = controlled_github_readback()
    if change == "missing_names":
        provider.pop("items")
    elif change == "changed_name":
        provider["items"][0]["name"] = "other"
    elif change == "changed_id":
        provider["items"][0]["id"] = 37
    elif change == "changed_owner":
        provider["items"][0]["owner"]["id"] = 28
    else:
        resource = recorded[2][0]["calls"][0]["items"][0]
        if change == "changed_resource_name":
            resource["name"] = "changed in Product"
        elif change == "changed_revision":
            resource["source_revision"] = "observation-sha256:" + "0" * 64
        elif change == "missing_revision":
            resource.pop("source_revision")
        elif change == "changed_provenance":
            resource["provenance"] = "inferred"
        elif change == "changed_kind":
            resource["kind"] = "tracker"
        else:
            resource["namespace"] = "foreign-team"
    cleanup = []
    ports = {"observe": lambda: recorded, "read_provider_ids": lambda: provider,
             "cleanup": lambda: cleanup.append(True) or {
                 "remaining_owned_binding_ids": [], "shared_connections_retained": True}}
    with pytest.raises(AssertionError, match="GitHub|Product discovery resource"):
        verify_connector_case(ports, assert_bounded_discovery, require_provider_ids=True)
    assert cleanup == [True]


@pytest.mark.parametrize("change", ["tenant_id", "product_id", "project_id", "cursor", "missing_cursor",
                                    "missing_scope", "operation_id", "resources"])
def test_live_bounded_discovery_refuses_changed_independent_operation(bounded_discovery_trace, change):
    binding, provider_ids, attempts = bounded_discovery_trace
    independent = {attempt["operation_id"]: deepcopy(attempt["readback"]) for attempt in attempts}
    recorded = deepcopy(bounded_discovery_trace)
    if change == "missing_cursor":
        recorded[2][0]["readback"].pop("cursor")
    elif change == "missing_scope":
        recorded[2][0]["readback"].pop("tenant_id")
    elif change == "operation_id":
        recorded[2][0]["readback"]["id"] = "different-operation"
    elif change == "resources":
        recorded[2][0]["readback"]["resources"] = []
    else:
        recorded[2][0]["readback"][change] = "changed"
    cleanup = []
    ports = {
        "observe": lambda: recorded,
        "read_provider_ids": lambda: controlled_github_readback(namespace=binding["namespace"], ids=provider_ids),
        "read_operation": lambda operation_id: independent[operation_id],
        "cleanup": lambda: cleanup.append(True) or {
            "remaining_owned_binding_ids": [], "shared_connections_retained": True},
    }
    with pytest.raises(AssertionError, match="independent Product"):
        verify_connector_case(ports, assert_bounded_discovery, require_provider_ids=True)
    assert cleanup == [True]


def test_pinned_github_reader_uses_external_id_readback_without_new_connection():
    calls = []
    environment = {"S10_GITHUB_NAMESPACE": "27", "S10_GITHUB_REPOSITORY_IDS": "35,36",
                   "GH_TOKEN": "test-only-observer-token"}

    def fetch(url, token):
        calls.append(url)
        if token != environment["GH_TOKEN"]:
            raise AssertionError("observer token selection differs")
        return {"id": int(url.rsplit("/", 1)[-1]), "owner": {"login": "team", "id": 27}}

    readback = pinned_github_reader(environment, fetch)
    assert calls == []
    assert readback() == {"namespace": "27", "ids": ["35", "36"]}
    assert calls == ["https://api.github.com/repositories/35",
                     "https://api.github.com/repositories/36"]


def test_pinned_github_reader_binds_numeric_owner_id_not_login():
    environment = {"S10_GITHUB_NAMESPACE": "27", "S10_GITHUB_REPOSITORY_IDS": "35",
                   "GH_TOKEN": "test-only-observer-token"}

    def repository(owner_id):
        return {"id": 35, "name": "catalog", "owner": {"login": "team", "id": owner_id}}

    assert pinned_github_reader(environment, lambda *_: repository(27), include_items=True)() == {
        "namespace": "27", "ids": ["35"],
        "items": [{"id": 35, "name": "catalog", "owner": {"id": 27}}]}
    with pytest.raises(ValueError, match="independent GitHub repository identity"):
        pinned_github_reader(environment, lambda *_: repository(28))()
    with pytest.raises(ValueError, match="independent GitHub repository identity"):
        pinned_github_reader(environment, lambda *_: {"id": 35, "owner": {"login": "27"}})()


@pytest.mark.parametrize("change", ["missing_token", "missing_namespace", "missing_ids",
                                    "duplicate_ids", "invalid_id", "too_many_ids"])
def test_pinned_github_reader_refuses_unpinned_source(change):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    environment = {"S10_GITHUB_NAMESPACE": "27", "S10_GITHUB_REPOSITORY_IDS": "35,36",
                   "GH_TOKEN": "test-only-observer-token"}
    if change == "missing_token":
        del environment["GH_TOKEN"]
    elif change == "missing_namespace":
        del environment["S10_GITHUB_NAMESPACE"]
    elif change == "missing_ids":
        del environment["S10_GITHUB_REPOSITORY_IDS"]
    elif change == "duplicate_ids":
        environment["S10_GITHUB_REPOSITORY_IDS"] = "35,35"
    elif change == "invalid_id":
        environment["S10_GITHUB_REPOSITORY_IDS"] = "35,abc"
    else:
        environment["S10_GITHUB_REPOSITORY_IDS"] = ",".join(str(value) for value in range(1, 7))
    with pytest.raises(SourcePrerequisite, match="pinned GitHub namespace") as error:
        pinned_github_reader(environment, lambda *_: pytest.fail("provider called before preflight"))
    assert "test-only-observer-token" not in str(error.value)


@pytest.mark.parametrize("response", [
    {"id": 37, "owner": {"login": "team", "id": 27}},
    {"id": 35, "owner": {"login": "team", "id": 28}},
    {"id": 35, "owner": {"login": "team"}},
    {"id": "35", "owner": {"login": "team", "id": 27}},
])
def test_pinned_github_reader_refuses_changed_external_identity(response):
    environment = {"S10_GITHUB_NAMESPACE": "27", "S10_GITHUB_REPOSITORY_IDS": "35",
                   "GH_TOKEN": "test-only-observer-token"}
    with pytest.raises(ValueError, match="independent GitHub repository identity") as error:
        pinned_github_reader(environment, lambda *_: response)()
    assert "test-only-observer-token" not in str(error.value)


@pytest.fixture
def pinned_provider_reuse_case(two_provider_readback):
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit

    expected = deepcopy(two_provider_readback[0])
    environment = {
        "S10_GITHUB_NAMESPACE": "27", "S10_GITHUB_REPOSITORY_IDS": "35,36",
        "GH_TOKEN": "test-only-observer-token", "S10_JIRA_CONNECTION_ID": "connection-fixture",
        "S10_JIRA_SITE_ID": "registered-instance", "S10_JIRA_PROJECT_ID": "7",
        "S10_JIRA_PROJECT_KEY": "PLAN", "S10_JIRA_BOARD_ID": "12", "S10_JIRA_BOARD_TYPE": "scrum",
    }
    fixture = {"tenant_id": "tenant-fixture", "product_id": "owned-product", "project_id": "project-fixture",
               "owner": {"access_token": "test-only-actor-token"},
               "observer": {"access_token": "test-only-product-observer-token"},
               "s10_owned_binding_ids": ["github-binding", "jira-binding"]}
    calls = []
    board_page = {"data": {"startAt": 0, "isLast": True, "values": deepcopy(expected["jira"]["items"])},
                  "upstream_tool": "listJiraBoards", "retrieved_at_ms": 123456789}
    connections = {"connections": [{"id": "connection-fixture", "site_id": "registered-instance",
                                    "revision": "pin-revision", "connection_method": "service_account"}]}
    bindings = {"items": [
        {"id": "github-binding", "project_id": "project-fixture", "status": "healthy",
         "generation": 1, "revision": 3, "source_revision": "provider-revision",
         "selection": {"provider": "github", "kind": "repository", "namespace": "27", "native_id": "35"}},
        {"id": "jira-binding", "project_id": "project-fixture", "status": "healthy",
         "generation": 1, "revision": 3, "source_revision": "provider-revision",
         "selection": deepcopy(two_provider_readback[3]["jira"]["selection"])},
    ], "next_cursor": None}
    operations = {receipt["id"]: deepcopy(receipt) for receipts in two_provider_readback[2].values()
                  for receipt in receipts}

    def get(url, **options):
        assert options["headers"]["Authorization"] == "Bearer test-only-product-observer-token"
        calls.append(url)
        if "/operations/" in url:
            assert url.startswith("https://product.invalid/api/v1/products/owned-product/projects/project-fixture/operations/")
            body = operations.get(url.rsplit("/", 1)[-1])
            if body is None:
                return SimpleNamespace(status=404, headers={}, json=lambda: {})
        elif url.endswith("/bindings?limit=100"):
            body = bindings
        elif url.endswith("/connections"):
            body = connections
        else:
            assert url.startswith("https://product.invalid/api/v1/products/owned-product/projects/project-fixture/jira-context/connections")
            query = parse_qs(urlsplit(url).query)
            assert query == {"kind": ["boards"], "query": ["PLAN"], "start_at": ["0"]}
            body = board_page
        return SimpleNamespace(status=200, headers={}, json=lambda: body)

    def github(url, token):
        assert token == "test-only-observer-token"
        calls.append(url)
        return next(item for item in expected["github"]["items"] if str(item["id"]) == url.rsplit("/", 1)[-1])

    provider = SimpleNamespace(base_url="https://product.invalid", request=SimpleNamespace(get=get),
                               operations=operations, bindings=bindings)
    return provider, fixture, environment, github, expected, board_page, connections, calls


def test_pinned_provider_reuse_reader_reads_named_github_and_shared_jira(pinned_provider_reuse_case):
    provider, fixture, environment, github, expected, _, _, calls = pinned_provider_reuse_case
    readback = pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)
    assert calls == []
    assert readback() == expected
    assert len(calls) == 5
    assert calls[0:2] == ["https://api.github.com/repositories/35", "https://api.github.com/repositories/36"]


@pytest.mark.parametrize("change", [None, "missing", "duplicate", "hidden_page", "foreign_project",
                                    "unlinked", "changed_selection", "foreign_product", "wrong_kind",
                                    "foreign_repository", "missing_native_id", "missing_generation",
                                    "missing_revision", "missing_source_revision", "foreign_jira_board", "mutated_pins"])
def test_pinned_product_reuse_binding_reader_uses_observer_and_refuses_changed_selection(
        pinned_provider_reuse_case, two_provider_readback, change):
    provider, fixture, environment, _, _, _, _, calls = pinned_provider_reuse_case
    reader = pinned_product_reuse_binding_reader(provider, fixture, environ=environment)
    if change == "missing":
        provider.bindings["items"].pop()
    elif change == "duplicate":
        provider.bindings["items"].append(deepcopy(provider.bindings["items"][0]))
    elif change == "hidden_page":
        provider.bindings["next_cursor"] = "hidden"
    elif change == "foreign_project":
        provider.bindings["items"][0]["project_id"] = "foreign-project"
    elif change == "unlinked":
        provider.bindings["items"][0]["status"] = "unlinked"
    elif change == "changed_selection":
        provider.bindings["items"][1]["selection"]["board_id"] = 13
    elif change == "foreign_product":
        provider.bindings["items"][1]["selection"]["product_id"] = "foreign-product"
    elif change == "wrong_kind":
        provider.bindings["items"][0]["selection"]["kind"] = "tracker"
    elif change == "foreign_repository":
        provider.bindings["items"][0]["selection"]["native_id"] = "37"
    elif change == "missing_native_id":
        provider.bindings["items"][0]["selection"].pop("native_id")
    elif change == "missing_generation":
        provider.bindings["items"][0].pop("generation")
    elif change == "missing_revision":
        provider.bindings["items"][0].pop("revision")
    elif change == "missing_source_revision":
        provider.bindings["items"][0].pop("source_revision")
    elif change == "foreign_jira_board":
        provider.bindings["items"][1]["selection"]["native_id"] = "7:14"
    elif change == "mutated_pins":
        environment["S10_GITHUB_NAMESPACE"] = "28"
        provider.bindings["items"][0]["selection"]["namespace"] = "28"
    if change in (None, "changed_selection"):
        result = reader()
        if change is None:
            assert result == two_provider_readback[3]
        else:
            assert result != two_provider_readback[3]
    else:
        with pytest.raises(ValueError, match="independent Product binding"):
            reader()
    assert len(calls) == 1 and calls[0].endswith("/bindings?limit=100")

@pytest.mark.parametrize("change", ["native_id", "generation", "revision", "source_revision"])
def test_pinned_product_reuse_readback_catches_changed_binding_after_observation(
        pinned_provider_reuse_case, two_provider_readback, change):
    provider, fixture, environment, _, _, _, _, _ = pinned_provider_reuse_case
    readback = pinned_product_reuse_binding_reader(provider, fixture, environ=environment)
    assert readback() == two_provider_readback[3]
    if change == "native_id":
        provider.bindings["items"][0]["selection"]["native_id"] = "36"
    elif change == "source_revision":
        provider.bindings["items"][0]["source_revision"] = "changed-revision"
    else:
        provider.bindings["items"][0][change] += 1
    ports = {"observe": lambda: deepcopy(two_provider_readback),
             "read_provider": lambda: deepcopy(two_provider_readback[0]),
             "read_bindings": readback,
             "cleanup": lambda: {"remaining_owned_binding_ids": [], "shared_connections_retained": True}}
    with pytest.raises(AssertionError, match="independent Product binding selection changed"):
        verify_connector_case(ports, assert_two_provider_reuse, expected_product_id="owned-product")




def test_pinned_product_reuse_binding_reader_refuses_reused_observer(pinned_provider_reuse_case):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    provider, fixture, _, _, _, _, _, calls = pinned_provider_reuse_case
    fixture["observer"]["access_token"] = fixture["owner"]["access_token"]
    with pytest.raises(SourcePrerequisite, match="separate Product observer"):
        pinned_product_reuse_binding_reader(provider, fixture)
    assert calls == []


@pytest.mark.parametrize("changed_tool", [False, True])
def test_pinned_provider_reuse_reader_follows_bounded_jira_pages(pinned_provider_reuse_case, changed_tool):
    from types import SimpleNamespace

    provider, fixture, environment, github, expected, first_page, _, calls = pinned_provider_reuse_case
    original_get = provider.request.get
    first_page["data"] = {
        "startAt": 0, "isLast": False,
        "values": [{"id": 100 + index, "name": "other board"} for index in range(50)],
    }

    def get(url, **options):
        if "start_at=50" in url:
            assert options["headers"]["Authorization"] == "Bearer test-only-product-observer-token"
            calls.append(url)
            return SimpleNamespace(status=200, headers={}, json=lambda: {
                "data": {"startAt": 50, "isLast": True, "values": expected["jira"]["items"]},
                "upstream_tool": "jira:boards" if changed_tool else first_page["upstream_tool"], "retrieved_at_ms": 123456790})
        return original_get(url, **options)

    provider.request.get = get
    readback = pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)
    if changed_tool:
        with pytest.raises(ValueError, match="adapter changed during pagination"):
            readback()
    else:
        assert readback() == expected
    assert len(calls) == (6 if changed_tool else 7)
    assert calls[-1].endswith("start_at=50" if changed_tool else "/connections")


@pytest.mark.parametrize("change", ["missing_board", "invalid_board", "invalid_project", "invalid_site"])
def test_reuse_selector_refuses_unpinned_jira_before_owned_fixture(monkeypatch, pinned_provider_reuse_case, change):
    from tests.e2e.product_onboarding import test_product_v06_live
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    _, _, environment, _, _, _, _, _ = pinned_provider_reuse_case
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    for name, value in {**environment, "S10_CONNECTORS_LIVE_ENABLED": "1",
                        "PRODUCT_EXPECTED_REVISION": "a" * 40,
                        "E2E_SCREENSHOT_DIR": "/private/fixture"}.items():
        monkeypatch.setenv(name, value)
    if change == "missing_board":
        monkeypatch.delenv("S10_JIRA_BOARD_ID")
    elif change == "invalid_board":
        monkeypatch.setenv("S10_JIRA_BOARD_ID", "0")
    elif change == "invalid_project":
        monkeypatch.setenv("S10_JIRA_PROJECT_KEY", "other")
    else:
        monkeypatch.setenv("S10_JIRA_SITE_ID", "https://untrusted.invalid")
    monkeypatch.setattr(test_product_v06_live, "owned_source_run",
                        lambda *_args, **_kwargs: pytest.fail("owned fixture created before pin check"))
    with pytest.raises(SourcePrerequisite, match="pinned, Product-shared Jira"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)


@pytest.mark.parametrize("change", ["missing", "empty", "reused_token", "reused_session"])
def test_pinned_provider_reuse_reader_refuses_actor_as_product_observer(pinned_provider_reuse_case, change):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    provider, fixture, environment, github, _, _, _, calls = pinned_provider_reuse_case
    if change == "missing":
        fixture.pop("observer")
    elif change == "empty":
        fixture["observer"] = {}
    elif change == "reused_token":
        fixture["observer"]["access_token"] = fixture["owner"]["access_token"]
    else:
        fixture["observer"] = fixture["owner"]
    with pytest.raises(SourcePrerequisite, match="separate authenticated Product observer"):
        pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)
    assert calls == []


@pytest.mark.parametrize("change", ["missing_pin", "changed_site", "duplicate_connection", "missing_board",
                                    "changed_board", "incomplete_page", "foreign_tool", "missing_retrieval",
                                    "plain_text_board", "embedded_user", "board_query", "changed_github_name",
                                    "missing_connection_revision", "missing_connection_method", "wrong_connection_method"])
def test_pinned_provider_reuse_reader_refuses_changed_source(pinned_provider_reuse_case, change):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    provider, fixture, environment, github, expected, board_page, connections, calls = pinned_provider_reuse_case
    if change == "missing_pin":
        environment.pop("S10_JIRA_BOARD_ID")
        with pytest.raises(SourcePrerequisite, match="pinned, Product-shared Jira"):
            pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)
        assert calls == []
        return
    if change == "changed_site":
        connections["connections"][0]["site_id"] = "other-instance"
    elif change == "duplicate_connection":
        connections["connections"].append({"id": "connection-fixture", "site_id": "other-instance"})
    elif change == "missing_connection_revision":
        connections["connections"][0].pop("revision")
    elif change == "missing_connection_method":
        connections["connections"][0].pop("connection_method")
    elif change == "wrong_connection_method":
        connections["connections"][0]["connection_method"] = "unknown"
    elif change == "missing_board":
        board_page["data"]["values"] = []
    elif change == "changed_board":
        board_page["data"]["values"][0]["location"]["projectKey"] = "OTHER"
    elif change == "incomplete_page":
        board_page["data"]["isLast"] = False
    elif change == "foreign_tool":
        board_page["upstream_tool"] = "searchJiraIssuesUsingJql"
    elif change == "missing_retrieval":
        board_page.pop("retrieved_at_ms")
    elif change == "plain_text_board":
        board_page["data"]["values"][0]["self"] = "http://jira.invalid/rest/agile/1.0/board/12"
    elif change == "embedded_user":
        board_page["data"]["values"][0]["self"] = "https://user@jira.invalid/rest/agile/1.0/board/12"
    elif change == "board_query":
        board_page["data"]["values"][0]["self"] += "?foreign=true"
    else:
        expected["github"]["items"][0]["name"] = ""
    with pytest.raises(ValueError, match="independent"):
        pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)()


@pytest.mark.parametrize("change", ["revision", "method", "site", "revoked"])
def test_pinned_provider_reuse_reader_refuses_connection_change_after_board_read(pinned_provider_reuse_case, change):
    provider, fixture, environment, github, _, _, connections, calls = pinned_provider_reuse_case
    original_get = provider.request.get

    def get(url, **options):
        response = original_get(url, **options)
        if "/resources?" in url:
            if change == "revision":
                connections["connections"][0]["revision"] = "rotated"
            elif change == "method":
                connections["connections"][0]["connection_method"] = "forge_app"
            elif change == "site":
                connections["connections"][0]["site_id"] = "other-site"
            else:
                connections["connections"] = []
        return response

    provider.request.get = get
    with pytest.raises(ValueError, match="connection"):
        pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)()
    assert calls[-1].endswith("/connections")


def test_pinned_provider_reuse_reader_accepts_matching_forge_method(pinned_provider_reuse_case):
    provider, fixture, environment, github, expected, board_page, connections, _ = pinned_provider_reuse_case
    connections["connections"][0]["connection_method"] = "forge_app"
    board_page["upstream_tool"] = "jira:boards"
    assert pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)() == expected
    board_page["upstream_tool"] = "listJiraBoards"
    with pytest.raises(ValueError, match="connection changed during board pagination"):
        pinned_provider_reuse_reader(provider, fixture, environ=environment, fetch=github)()


def test_reuse_selector_overrides_builder_readback_with_authenticated_sources(monkeypatch, pinned_provider_reuse_case,
                                                                               two_provider_readback):
    from contextlib import contextmanager

    from tests.e2e.product_onboarding import product_v06_live, test_product_v06_live

    provider, fixture, environment, github, _, board_page, _, calls = pinned_provider_reuse_case
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    for name, value in {**environment, "S10_CONNECTORS_LIVE_ENABLED": "1",
                        "PRODUCT_EXPECTED_REVISION": "a" * 40,
                        "E2E_SCREENSHOT_DIR": "/private/fixture"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(product_v06_live, "github_repository", github)
    monkeypatch.setitem(live_connector_case.__globals__, "pinned_product_cleanup_reader",
                        lambda *_: lambda: {"remaining_owned_binding_ids": [], "shared_connections_retained": True})
    cleaned = []
    provider.s10_provider_reuse_ports = lambda *_args, **_kwargs: {
        "observe": lambda: deepcopy(two_provider_readback),
        "read_provider": lambda: {"github": {}, "jira": {}},
        "read_bindings": lambda: (_ for _ in ()).throw(AssertionError("builder binding readback is not independent")),
        "read_operation": lambda *_: (_ for _ in ()).throw(AssertionError("builder readback is not independent")),
        "cleanup": lambda: cleaned.append(True) or {
            "remaining_owned_binding_ids": [], "shared_connections_retained": True},
    }

    @contextmanager
    def fixture_run(_, *, builder, report, case):
        assert report == "s10-provider_reuse" and case == "s10_provider_reuse"
        yield fixture, builder(provider, fixture, None, page=None), None

    monkeypatch.setattr(test_product_v06_live, "owned_source_run", fixture_run)
    live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    assert cleaned == [True] and len(calls) == 9
    board_page["data"]["values"][0]["name"] = "changed at provider"
    with pytest.raises(AssertionError, match="independent provider readback changed"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    assert cleaned == [True, True] and len(calls) == 14
    board_page["data"]["values"][0]["name"] = "Planning"
    provider.bindings["items"][1]["selection"]["board_id"] = 13
    with pytest.raises(AssertionError, match="independent Product binding selection changed"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    assert cleaned == [True, True, True] and len(calls) == 20
    provider.bindings["items"][1]["selection"]["board_id"] = 12
    provider.operations["jira-operation-0"]["resources"][0]["name"] = "changed at Product"
    with pytest.raises(AssertionError, match="independent Product operation readback changed"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    assert cleaned == [True, True, True, True] and len(calls) == 29
    del provider.operations["jira-operation-0"]
    with pytest.raises(ValueError, match="HTTP 404"):
        live_connector_case(None, "provider_reuse", assert_two_provider_reuse)
    assert cleaned == [True, True, True, True, True] and len(calls) == 38


@pytest.mark.parametrize("change", [None, "id", "tenant_id", "product_id", "project_id", "kind"])
def test_pinned_product_operation_reader_uses_observer_and_rejects_changed_scope(change):
    from types import SimpleNamespace

    fixture = {"tenant_id": "tenant-a", "product_id": "product-a", "project_id": "project-a",
               "owner": {"access_token": "test-only-actor-token"},
               "observer": {"access_token": "test-only-observer-token"}}
    body = {"id": "operation-a", "tenant_id": "tenant-a", "product_id": "product-a",
            "project_id": "project-a", "kind": "discoverSources", "state": "succeeded", "coverage": "partial"}
    if change is not None:
        body[change] = "different"
    calls = []

    def get(url, **options):
        calls.append(url)
        assert url == "https://product.invalid/api/v1/products/product-a/projects/project-a/operations/operation-a"
        assert options["headers"]["Authorization"] == "Bearer test-only-observer-token"
        return SimpleNamespace(status=200, headers={}, json=lambda: body)

    provider = SimpleNamespace(base_url="https://product.invalid", request=SimpleNamespace(get=get))
    reader = pinned_product_operation_reader(provider, fixture)
    if change is None:
        assert reader("operation-a") == body
    else:
        with pytest.raises(ValueError, match="operation identity differs") as error:
            reader("operation-a")
        assert "test-only-actor-token" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.parametrize("observer", [None, {}, {"access_token": "test-only-actor-token"}])
def test_pinned_product_operation_reader_refuses_absent_or_actor_observer(observer):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    fixture = {"tenant_id": "tenant-a", "product_id": "product-a", "project_id": "project-a",
               "owner": {"access_token": "test-only-actor-token"}, "observer": observer}
    with pytest.raises(SourcePrerequisite, match="separate authenticated Product operation observer"):
        pinned_product_operation_reader(None, fixture)


@pytest.fixture
def devlake_actor_case(monkeypatch):
    from types import SimpleNamespace

    from tests.e2e.product_onboarding import product_v06_live

    fixture = {"tenant_id": "tenant-fixture", "product_id": "owned-product", "project_id": "project-fixture",
               "run_id": "run-fixture", "onboarding_session_id": "session-fixture",
               "s10_owned_binding_ids": ["binding-fixture"], "owner": {"access_token": "test-only-actor-token"},
               "observer": {"access_token": "test-only-observer-token"}}
    environment = {"S10_GITHUB_NAMESPACE": "27", "S10_GITHUB_REPOSITORY_IDS": "35",
                   "GH_TOKEN": "test-only-github-token"}
    binding = {"id": "binding-fixture", "project_id": "project-fixture", "status": "healthy",
               "generation": 1, "revision": 3, "source_revision": "provider-revision",
               "selection": {"provider": "github", "kind": "repository", "namespace": "27", "native_id": "35"}}
    session = {"id": "session-fixture", "tenant_id": "tenant-fixture", "product_id": "owned-product",
               "project_id": "project-fixture", "state": "open"}
    operation = {"id": "operation-fixture", "tenant_id": "tenant-fixture", "product_id": "owned-product",
                 "project_id": "project-fixture", "kind": "discoverSources", "state": "succeeded",
                 "coverage": "partial", "cursor": "operation-fixture", "resources": []}
    bodies = {"bindings": {"items": [binding], "next_cursor": None},
              "observer_bindings": {"items": [deepcopy(binding)], "next_cursor": None}, "session": session,
              "profile": {"revision": 7}, "receipt": deepcopy(operation), "readback": deepcopy(operation),
              "repository": {"id": 35, "name": "catalog", "owner": {"login": "team", "id": 27}}}
    calls = []

    def github(url, token):
        assert url == "https://api.github.com/repositories/35" and token == "test-only-github-token"
        calls.append(("github", url))
        return deepcopy(bodies.get("repository_after", bodies["repository"])
                        if any(call[0] == "POST" for call in calls) else bodies["repository"])

    def response(body, status=200):
        return SimpleNamespace(status=status, headers={}, json=lambda: body)

    def get(url, **options):
        authorization = options["headers"]["Authorization"]
        calls.append(("GET", url))
        if url.endswith("/bindings?limit=100"):
            assert authorization in ("Bearer test-only-actor-token", "Bearer test-only-observer-token")
            return response((bodies.get("observer_bindings_after", bodies["observer_bindings"])
                             if any(call[0] == "POST" for call in calls) else bodies["observer_bindings"])
                            if authorization == "Bearer test-only-observer-token"
                            else bodies["bindings"])
        if url.endswith("/operations/operation-fixture"):
            assert authorization == "Bearer test-only-observer-token"
            return response(bodies["readback"])
        assert authorization == "Bearer test-only-actor-token"
        if url.endswith("/onboarding-sessions/session-fixture"):
            return response(bodies["session"])
        if url.endswith("/projects/project-fixture"):
            return response(bodies["profile"])
        raise AssertionError("unexpected Product read path")

    def post(url, **options):
        calls.append(("POST", url, options))
        assert options["headers"]["Authorization"] == "Bearer test-only-actor-token"
        if url.endswith("/onboarding-sessions"):
            return response(bodies["session"], 201)
        return response(bodies["receipt"], 202)

    monkeypatch.setattr(product_v06_live, "github_repository", github)
    provider = SimpleNamespace(base_url="https://product.invalid", request=SimpleNamespace(get=get, post=post))
    return provider, fixture, environment, bodies, calls


def test_product_devlake_discovery_attempt_uses_actor_and_separate_readback(devlake_actor_case):
    provider, fixture, environment, bodies, calls = devlake_actor_case
    attempt = product_devlake_discovery_attempt(provider, fixture, "binding-fixture", "first",
                                                 environ=environment)
    assert attempt == {"operation_id": "operation-fixture", "receipt": bodies["receipt"],
                       "readback": bodies["readback"], "binding": bodies["bindings"]["items"][0],
                       "session_id": "session-fixture"}
    posts = [call for call in calls if call[0] == "POST"]
    assert len(posts) == 1
    _, url, options = posts[0]
    assert url.endswith("/onboarding-sessions/session-fixture/discoveries")
    assert options["data"] == {"adapter": "devlake", "binding_ids": ["binding-fixture"]}
    assert options["headers"]["Idempotency-Key"] == "run-fixture-s10-first"
    assert options["headers"]["If-Profile-Revision"] == "7"
    assert [call for call in calls if call[0] == "GET" and call[1].endswith("/bindings?limit=100")] == [
        ("GET", "https://product.invalid/api/v1/products/owned-product/projects/project-fixture/bindings?limit=100")
    ] * 3
    assert calls[-1] == ("github", "https://api.github.com/repositories/35")
    assert [call[0] for call in calls].count("github") == 2


@pytest.mark.parametrize("change", ["provider_name", "provider_owner", "binding_generation",
                                    "binding_status", "binding_hidden_page", "binding_missing",
                                    "binding_replayed"])
def test_product_devlake_discovery_attempt_refuses_changed_source_after_dispatch(devlake_actor_case, change):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    provider, fixture, environment, bodies, calls = devlake_actor_case
    if change.startswith("provider_"):
        altered = deepcopy(bodies["repository"])
        if change == "provider_name":
            altered["name"] = "other-repository"
        else:
            altered["owner"]["id"] = 37
        bodies["repository_after"] = altered
    else:
        altered = deepcopy(bodies["observer_bindings"])
        if change == "binding_generation":
            altered["items"][0]["generation"] += 1
        elif change == "binding_status":
            altered["items"][0]["status"] = "restricted"
        elif change == "binding_hidden_page":
            altered["next_cursor"] = "unseen"
        elif change == "binding_missing":
            altered["items"].clear()
        else:
            altered["items"].append(deepcopy(altered["items"][0]))
        bodies["observer_bindings_after"] = altered
    with pytest.raises((SourcePrerequisite, ValueError)):
        product_devlake_discovery_attempt(provider, fixture, "binding-fixture", "first", environ=environment)
    assert len([call for call in calls if call[0] == "POST"]) == 1


def test_product_devlake_discovery_attempt_passes_pinned_parent_cursor(devlake_actor_case):
    provider, fixture, environment, _, calls = devlake_actor_case
    product_devlake_discovery_attempt(provider, fixture, "binding-fixture", "resume",
                                      cursor="parent-operation", environ=environment)
    post = next(call for call in calls if call[0] == "POST")
    assert post[2]["data"] == {"adapter": "devlake", "binding_ids": ["binding-fixture"],
                               "cursor": "parent-operation"}
    assert post[2]["headers"]["Idempotency-Key"] == "run-fixture-s10-resume"


def test_product_devlake_discovery_attempt_recovers_owned_actor_session(devlake_actor_case):
    provider, fixture, environment, _, calls = devlake_actor_case
    del fixture["onboarding_session_id"]
    product_devlake_discovery_attempt(provider, fixture, "binding-fixture", "first", environ=environment)
    assert fixture["onboarding_session_id"] == "session-fixture"
    posts = [call for call in calls if call[0] == "POST"]
    assert len(posts) == 2 and posts[0][1].endswith("/onboarding-sessions")
    assert posts[0][2]["data"] == {}
    assert posts[0][2]["headers"]["Idempotency-Key"] == "run-fixture-s10-session"
    assert posts[0][2]["headers"]["If-Profile-Revision"] == "7"
    assert posts[1][1].endswith("/onboarding-sessions/session-fixture/discoveries")


@pytest.mark.parametrize("change", ["foreign_binding", "restricted_binding", "changed_selection",
                                    "changed_observer_generation", "changed_observer_revision",
                                    "changed_observer_selection", "missing_observer_binding", "observer_hidden_page",
                                    "foreign_session", "closed_session", "missing_revision", "missing_token",
                                    "missing_observer_token", "missing_product_observer", "reused_actor_token", "invalid_cursor",
                                    "wrong_operation_scope", "changed_cursor"])
def test_product_devlake_discovery_attempt_refuses_unpinned_actor_or_result(devlake_actor_case, change):
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    provider, fixture, environment, bodies, calls = devlake_actor_case
    if change == "foreign_binding":
        fixture["s10_owned_binding_ids"] = ["foreign-binding"]
    elif change == "restricted_binding":
        bodies["bindings"]["items"][0]["status"] = "restricted"
    elif change == "changed_selection":
        bodies["bindings"]["items"][0]["selection"]["native_id"] = "36"
    elif change == "changed_observer_generation":
        bodies["observer_bindings"]["items"][0]["generation"] = 2
    elif change == "changed_observer_revision":
        bodies["observer_bindings"]["items"][0]["revision"] = 4
    elif change == "changed_observer_selection":
        bodies["observer_bindings"]["items"][0]["selection"]["native_id"] = "36"
    elif change == "missing_observer_binding":
        bodies["observer_bindings"]["items"] = []
    elif change == "observer_hidden_page":
        bodies["observer_bindings"]["next_cursor"] = "unseen"
    elif change == "foreign_session":
        bodies["session"]["product_id"] = "foreign-product"
    elif change == "closed_session":
        bodies["session"]["state"] = "completed"
    elif change == "missing_revision":
        bodies["profile"]["revision"] = None
    elif change == "missing_token":
        fixture["owner"] = {}
    elif change == "missing_observer_token":
        environment.pop("GH_TOKEN")
    elif change == "missing_product_observer":
        fixture.pop("observer")
    elif change == "reused_actor_token":
        fixture["observer"] = fixture["owner"]
    elif change == "invalid_cursor":
        cursor = ""
    elif change == "wrong_operation_scope":
        bodies["readback"]["product_id"] = "foreign-product"
    else:
        bodies["readback"]["cursor"] = "foreign-cursor"
    with pytest.raises((SourcePrerequisite, ValueError)):
        product_devlake_discovery_attempt(provider, fixture, "binding-fixture", "first",
                                          cursor=cursor if change == "invalid_cursor" else None,
                                          environ=environment)
    if change not in ("wrong_operation_scope", "changed_cursor"):
        assert not any(call[0] == "POST" for call in calls)


def test_bounded_selector_refuses_missing_observer_before_owned_fixture(monkeypatch):
    from tests.e2e.product_onboarding import test_product_v06_live
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite

    for name, value in {"S10_CONNECTORS_LIVE_ENABLED": "1", "PRODUCT_EXPECTED_REVISION": "a" * 40,
                        "E2E_SCREENSHOT_DIR": "/private/fixture"}.items():
        monkeypatch.setenv(name, value)
    for name in ("S10_GITHUB_NAMESPACE", "S10_GITHUB_REPOSITORY_IDS", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(test_product_v06_live, "owned_source_run",
                        lambda *_args, **_kwargs: pytest.fail("owned fixture created before pin check"))
    with pytest.raises(SourcePrerequisite, match="pinned GitHub namespace"):
        live_connector_case(None, "bounded_discovery", assert_bounded_discovery)


def test_bounded_live_selector_overrides_builder_claim_with_native_provider_readback(monkeypatch,
                                                                                       bounded_discovery_trace):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from tests.e2e.product_onboarding import product_v06_live, test_product_v06_live

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    for name, value in {"S10_CONNECTORS_LIVE_ENABLED": "1", "PRODUCT_EXPECTED_REVISION": "a" * 40,
                        "E2E_SCREENSHOT_DIR": "/private/fixture", "S10_GITHUB_NAMESPACE": "27",
                        "S10_GITHUB_REPOSITORY_IDS": "35,36", "GH_TOKEN": "test-only-observer-token"}.items():
        monkeypatch.setenv(name, value)
    calls = []
    changed = {"identity": False, "name": False}

    def read_repository(url, token):
        if token != "test-only-observer-token":
            raise AssertionError("observer token selection differs")
        calls.append(url)
        return {"id": int(url.rsplit("/", 1)[-1]) + changed["identity"],
                "name": ("unrelated repository" if changed["name"] and url.endswith("/35") else
                         {"35": "catalog", "36": "payments"}[url.rsplit("/", 1)[-1]]),
                "owner": {"login": "team", "id": 27}}

    monkeypatch.setitem(live_connector_case.__globals__, "pinned_product_operation_reader",
                        lambda *_: lambda operation_id: next(attempt["readback"] for attempt in bounded_discovery_trace[2]
                                                             if attempt["operation_id"] == operation_id))
    monkeypatch.setitem(live_connector_case.__globals__, "pinned_product_cleanup_reader",
                        lambda *_: lambda: {"remaining_owned_binding_ids": [], "shared_connections_retained": True})
    monkeypatch.setattr(product_v06_live, "github_repository", read_repository)
    cleaned = []

    @contextmanager
    def fixture_run(_, *, builder, report, case):
        assert report == "s10-bounded_discovery" and case == "s10_bounded_discovery"
        provider = SimpleNamespace(s10_bounded_discovery_ports=lambda *_args, **_kwargs: {
            "observe": lambda: deepcopy(bounded_discovery_trace),
            "read_provider_ids": lambda: {"namespace": "team", "ids": ["wrong"]},
            "cleanup": lambda: cleaned.append(True) or {
                "remaining_owned_binding_ids": [], "shared_connections_retained": True}})
        yield {"product_id": "owned-product"}, builder(provider, {"product_id": "owned-product"}, None, page=None), None

    monkeypatch.setattr(test_product_v06_live, "owned_source_run", fixture_run)
    live_connector_case(None, "bounded_discovery", assert_bounded_discovery)
    assert calls == ["https://api.github.com/repositories/35", "https://api.github.com/repositories/36"]
    changed["identity"] = True
    with pytest.raises(ValueError, match="independent GitHub repository identity"):
        live_connector_case(None, "bounded_discovery", assert_bounded_discovery)
    assert cleaned == [True, True]
    changed["identity"], changed["name"] = False, True
    with pytest.raises(AssertionError, match="Product discovery resource differs"):
        live_connector_case(None, "bounded_discovery", assert_bounded_discovery)
    assert cleaned == [True, True, True]


def test_live_selector_checks_oracle_and_cleanup_even_on_refusal():
    events = []

    def observe():
        events.append("observe")
        return ("provider-readback",)

    def cleanup():
        events.append("cleanup")
        return {"remaining_owned_binding_ids": [], "shared_connections_retained": True}

    def refuse(_):
        raise AssertionError("independent provider readback differs")

    ports = {"observe": observe, "cleanup": cleanup}
    with pytest.raises(AssertionError, match="provider readback differs"):
        verify_connector_case(ports, refuse)
    assert events == ["observe", "cleanup"]
    ports["cleanup"] = lambda: {"remaining_owned_binding_ids": ["orphan"], "shared_connections_retained": True}
    with pytest.raises(AssertionError):
        verify_connector_case(ports, lambda _: None)
