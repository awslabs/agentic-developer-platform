"""Capture real provider and Profile reads, never a pilot criterion pass receipt."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from provider_evidence import PROVIDERS, selection_digest


DESTINATIONS = {
    "sonarqube": ("advanced", "observability", "quality_project"),
    "jenkins": ("advanced", "pipelines", "ci_job"),
    "argocd": ("advanced", "deployments", "deployment_application"),
    "gitlab": ("basic", "repositories", "repository"),
    "pagerduty": ("advanced", "support", "incident_service"),
    "linear": ("basic", "trackers", "tracker_team"),
    "slack": ("basic", "collaboration", "communication_channel"),
}


def upstream_identity(provider, document):
    try:
        if provider == "sonarqube":
            return document["component"]["key"], document["component"]["name"]
        if provider == "jenkins":
            return document["fullName"], document["name"]
        if provider == "argocd":
            return document["metadata"]["name"], document["metadata"]["name"]
        if provider == "gitlab":
            return document["id"], document["name"]
        if provider == "pagerduty":
            return document["service"]["id"], document["service"]["name"]
        if provider == "linear":
            return document["data"]["team"]["id"], document["data"]["team"]["name"]
        if provider == "slack" and document["ok"] is True:
            return document["channel"]["id"], document["channel"]["name"]
    except (KeyError, TypeError):
        pass
    raise ValueError("provider source identity is unavailable")


def upstream_namespace(provider, document, selected):
    try:
        if provider == "argocd":
            return selected == document["spec"]["project"] + "/" + document["metadata"]["namespace"]
        if provider == "gitlab":
            return (selected == "user:" + str(document["owner"]["id"]) and
                    document["namespace"]["kind"] == "user") if selected.startswith("user:") else \
                   selected == str(document["namespace"]["id"])
        if provider == "slack" and selected != "/":
            return selected in (document["channel"].get("context_team_id"), document["channel"].get("team_id"))
    except (KeyError, TypeError):
        return False
    return True


def upstream_revisions(provider, document, namespace):
    native_id, name = upstream_identity(provider, document)
    fields = [DESTINATIONS[provider][2], namespace, str(native_id), name]
    try:
        if provider == "jenkins":
            fields.append(document["fullName"])
            document = {key: document[key] for key in ("fullName", "name", "_class")}
        elif provider == "gitlab":
            fields.append(document["path_with_namespace"])
        if not all(isinstance(value, str) and value for value in fields):
            raise ValueError()
        profile_revision = hashlib.sha256("\x00".join(fields).encode()).hexdigest()
        binding_revision = hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("provider source revision is unavailable") from error
    return "observation-sha256:" + profile_revision, "observation-sha256:" + binding_revision


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, destination):
        raise ValueError("live source redirected")


def private_json(path):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("source input must be an absolute private file")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            details = os.fstat(source.fileno())
            if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or
                    stat.S_IMODE(details.st_mode) != 0o600 or details.st_size > 65536):
                raise ValueError("source input must be private and bounded")
            document = json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("source input is unavailable or invalid") from error
    if not isinstance(document, dict):
        raise ValueError("source input must be an object")
    return document


def validate_access(url, authorization, allowed_hosts):
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.username or parsed.password or
            parsed.fragment or parsed.hostname not in allowed_hosts or parsed.port not in (None, 443) or
            not parsed.path):
        raise ValueError("source endpoint is not an approved HTTPS address")
    if (not isinstance(authorization, str) or
            not authorization.startswith(("Bearer ", "Basic ", "PRIVATE-TOKEN ", "Token token=", "API-KEY ")) or
            not authorization.split(" ", 1)[1]):
        raise ValueError("source access is missing")
    return parsed


def read_json(url, authorization, allowed_hosts, *, body=None):
    parsed = validate_access(url, authorization, allowed_hosts)
    headers = {"Accept": "application/json"}
    if authorization.startswith("PRIVATE-TOKEN "):
        headers["PRIVATE-TOKEN"] = authorization.removeprefix("PRIVATE-TOKEN ")
    elif authorization.startswith("API-KEY "):
        if body is None or parsed.path != "/graphql":
            raise ValueError("API key source must be an approved GraphQL query")
        headers["Authorization"] = authorization.removeprefix("API-KEY ")
    else:
        headers["Authorization"] = authorization
    if body is not None:
        if parsed.path != "/graphql" or not isinstance(body, dict):
            raise ValueError("source query is not approved")
        headers["Content-Type"] = "application/json"
    try:
        with build_opener(NoRedirect()).open(
                Request(url, headers=headers, data=json.dumps(body).encode() if body is not None else None),
                timeout=30) as response:
            if response.status != 200:
                raise ValueError("live source returned a non-success response")
            raw = response.read(1024 * 1024 + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise ValueError("live source is unavailable") from error
    if len(raw) > 1024 * 1024:
        raise ValueError("live source response is too large")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("live source response is invalid") from error
    if not isinstance(document, dict):
        raise ValueError("live source response must be an object")
    return document, hashlib.sha256(raw).hexdigest()


def shared_jira_board_config(source, gateway, hosts):
    profile_url = gateway.get("profile_url")
    connection_id = source.get("connection_id")
    project_key = source.get("project_key")
    if (not isinstance(hosts, list) or not hosts or
            any(not isinstance(host, str) or not host for host in hosts) or
            not isinstance(profile_url, str) or not isinstance(connection_id, str) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", connection_id) or
            not isinstance(source.get("namespace"), str) or not source["namespace"] or
            not str(source.get("native_id") or "").isdecimal() or
            not str(source.get("project_id") or "").isdecimal() or
            not isinstance(project_key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", project_key) or
            not isinstance(gateway.get("authorization"), str) or
            not gateway["authorization"].startswith("Bearer ") or not gateway["authorization"][7:]):
        raise ValueError("shared Jira source requires a pinned Product connection and observer access")
    parsed = urlsplit(profile_url)
    if (not isinstance(gateway.get("product_id"), str) or not gateway["product_id"] or
            not isinstance(gateway.get("project_id"), str) or not gateway["project_id"] or
            parsed.scheme != "https" or parsed.hostname not in hosts or parsed.port not in (None, 443) or
            parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.path.endswith(
                "/products/" + gateway["product_id"] + "/projects/" + gateway["project_id"])):
        raise ValueError("shared Jira source requires a pinned Product scope")
    return profile_url + "/jira-context/connections", connection_id, project_key


def shared_jira_board(source, gateway, read, hosts):
    base, connection_id, project_key = shared_jira_board_config(source, gateway, hosts)
    def connection_state():
        listing, _ = read(base, gateway["authorization"], hosts)
        connections = listing.get("connections") if isinstance(listing, dict) else None
        if not isinstance(connections, list) or len(connections) > 500:
            raise ValueError("independent Jira connection differs from pinned Product scope")
        matches = [item for item in connections if isinstance(item, dict) and item.get("id") == connection_id]
        if len(matches) != 1:
            raise ValueError("independent Jira connection differs from pinned Product scope")
        connection = matches[0]
        if (connection.get("site_id") != source["namespace"] or
                not isinstance(connection.get("revision"), str) or not connection["revision"] or
                connection.get("connection_method") not in ("service_account", "forge_app")):
            raise ValueError("independent Jira connection revision or method is unavailable")
        return connection["revision"], connection["connection_method"]

    revision, method = connection_state()
    boards = []
    page_digests = []
    upstream_tool = None
    for index in range(5):
        url = base + "/" + quote(connection_id, safe="") + "/resources?" + urlencode(
            {"kind": "boards", "query": project_key, "start_at": index * 50})
        response, _ = read(url, gateway["authorization"], hosts)
        data = response.get("data") if isinstance(response, dict) else None
        if (not isinstance(data, dict) or data.get("startAt") != index * 50 or
                type(data.get("isLast")) is not bool or not isinstance(data.get("values"), list) or
                len(data["values"]) > 50 or
                response.get("upstream_tool") not in ("listJiraBoards", "jira:boards") or
                type(response.get("retrieved_at_ms")) is not int or response["retrieved_at_ms"] <= 0):
            raise ValueError("independent Jira board page is incomplete")
        if upstream_tool is None:
            upstream_tool = response["upstream_tool"]
        elif response["upstream_tool"] != upstream_tool:
            raise ValueError("independent Jira board adapter changed during pagination")
        if (upstream_tool != {"service_account": "listJiraBoards", "forge_app": "jira:boards"}[method] or
                connection_state() != (revision, method)):
            raise ValueError("independent Jira connection changed during board pagination")
        boards.extend(data["values"])
        page_digests.append(hashlib.sha256(json.dumps(
            {"data": data, "upstream_tool": response["upstream_tool"]},
            sort_keys=True, separators=(",", ":")).encode()).hexdigest())
        if data["isLast"]:
            break
        if len(data["values"]) != 50:
            raise ValueError("independent Jira board page is incomplete")
    else:
        raise ValueError("independent Jira board search exceeded its page bound")
    selected = [board for board in boards if isinstance(board, dict) and
                str(board.get("id")) == str(source["native_id"])]
    if len(selected) != 1:
        raise ValueError("independent Jira board differs from pinned selection")
    digest = hashlib.sha256(json.dumps(page_digests, separators=(",", ":")).encode()).hexdigest()
    return selected[0], digest


def validate_selection(config, revision, provider_selection=None):
    if not isinstance(config, dict) or config.get("source_revision") != revision or not revision:
        raise ValueError("source revision does not match selected release")
    hosts, providers, gateway = (config.get(field) for field in ("allowed_hosts", "providers", "gateway"))
    if (not isinstance(hosts, list) or not hosts or
            any(not isinstance(host, str) or not host for host in hosts) or
            not isinstance(providers, dict) or set(providers) != ({"github", "jira"} | PROVIDERS if provider_selection else {"github", "jira"}) or
            not isinstance(gateway, dict)):
        raise ValueError("approved provider sources and a Profile API are required")
    if provider_selection is not None:
        selection_digest(provider_selection, revision)
    for provider in ("github", "jira"):
        source = providers[provider]
        if (not isinstance(source, dict) or not str(source.get("native_id") or "") or
                not isinstance(source.get("namespace"), str) or not source["namespace"] or
                (provider == "github" and
                 (not source["namespace"].isdecimal() or not isinstance(source.get("owner_login"), str)
                  or not source["owner_login"])) or
                (provider == "jira" and
                 (not str(source.get("project_id") or "").isdecimal() or
                  not isinstance(source.get("project_key"), str) or not source["project_key"]))):
            raise ValueError("provider source identity is missing")
        if provider == "jira" and source.get("connection_id") is not None:
            shared_jira_board_config(source, gateway, hosts)
        else:
            validate_access(source.get("url"), source.get("authorization"), hosts)
    if any(not isinstance(gateway.get(field), str) or not gateway[field] for field in
           ("profile_url", "bindings_url", "authorization", "tenant_id", "product_id", "project_id")):
        raise ValueError("Profile API access or project scope is missing")
    for field in ("profile_url", "bindings_url"):
        validate_access(gateway[field], gateway["authorization"], hosts)
    if (urlsplit(gateway["bindings_url"]).query or urlsplit(gateway["bindings_url"]).fragment or
            not urlsplit(gateway["bindings_url"]).path.endswith("/bindings")):
        raise ValueError("Profile API scope or bounded binding readback is incomplete")
    return hosts, providers, gateway


def collect(config, revision, read=None, selection=None):
    read = read or read_json
    hosts, providers, gateway = validate_selection(config, revision, selection)
    observations = {}
    native_sources = {}
    snapshots = []
    shared_jira = None
    for provider in ("github", "jira"):
        source = providers[provider]
        if provider == "jira" and source.get("connection_id") is not None:
            upstream, digest = shared_jira_board(source, gateway, read, hosts)
            shared_jira = (upstream, digest)
        else:
            upstream, digest = read(source.get("url"), source.get("authorization"), hosts)
            snapshots.append((source["url"], source["authorization"], upstream, digest))
        if not isinstance(upstream, dict):
            raise ValueError("provider source identity differs from approved selection")
        native_id = str(upstream.get("id") or "")
        if (native_id != str(source["native_id"]) or
                not isinstance(upstream.get("name"), str) or not upstream["name"] or
                (provider == "github" and
                 (not isinstance(upstream.get("owner"), dict) or
                  str(upstream["owner"].get("id") or "") != source["namespace"] or
                  upstream["owner"].get("login") != source.get("owner_login"))) or
                (provider == "jira" and
                 (not isinstance(upstream.get("self"), str) or
                  urlsplit(upstream["self"]).scheme != "https" or
                  urlsplit(upstream["self"]).username or urlsplit(upstream["self"]).password or
                  (urlsplit(upstream["self"]).netloc != urlsplit(source.get("url") or "").netloc
                   if source.get("connection_id") is None else
                   urlsplit(upstream["self"]).hostname not in hosts or
                   urlsplit(upstream["self"]).port not in (None, 443)) or
                  urlsplit(upstream["self"]).query or urlsplit(upstream["self"]).fragment or
                  urlsplit(upstream["self"]).path != "/rest/agile/1.0/board/" + native_id or
                  not isinstance(upstream.get("location"), dict) or
                  str(upstream["location"].get("projectId") or "") != str(source.get("project_id")) or
                  upstream["location"].get("projectKey") != source.get("project_key") or
                  not isinstance(upstream.get("type"), str) or not upstream["type"]))):
            raise ValueError("provider source identity differs from approved selection")
        native_sources[provider] = upstream
        observations[provider] = {"response_sha256": digest,
                                  "native_id_sha256": hashlib.sha256(native_id.encode()).hexdigest()}
    profile, profile_digest = read(gateway["profile_url"], gateway["authorization"], hosts)
    snapshots.append((gateway["profile_url"], gateway["authorization"], profile, profile_digest))
    bindings = []
    binding_pages = []
    seen_bindings = set()
    cursor = None
    while True:
        address = gateway["bindings_url"] + ("?cursor=" + quote(cursor, safe="") if cursor else "")
        listing, digest = read(address, gateway["authorization"], hosts)
        page = listing.get("items") if isinstance(listing, dict) else None
        next_cursor = listing.get("next_cursor") if isinstance(listing, dict) else None
        if (not isinstance(page, list) or len(page) > 50 or len(bindings) + len(page) > 500 or
                not isinstance(digest, str) or len(digest) != 64 or
                any(character not in "0123456789abcdef" for character in digest) or
                next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor or
                                             not page or len(page) != 50 or
                                             not isinstance(page[-1], dict) or next_cursor != page[-1].get("id"))):
            raise ValueError("Profile API scope or bounded binding readback is incomplete")
        ids = [item.get("id") if isinstance(item, dict) else None for item in page]
        if (any(not isinstance(identifier, str) or not identifier or identifier in seen_bindings
                for identifier in ids) or len(ids) != len(set(ids)) or
                ids != sorted(ids) or (cursor is not None and ids and ids[0] <= cursor)):
            raise ValueError("independent provider, binding and Profile API readbacks differ")
        seen_bindings.update(ids)
        bindings.extend(page)
        binding_pages.append(digest)
        snapshots.append((address, gateway["authorization"], listing, digest))
        if next_cursor is None:
            break
        if len(bindings) == 500:
            raise ValueError("Profile API scope or bounded binding readback is incomplete")
        cursor = next_cursor
    bindings_digest = (binding_pages[0] if len(binding_pages) == 1 else
                       hashlib.sha256(json.dumps(binding_pages, separators=(",", ":")).encode()).hexdigest())
    if not isinstance(profile, dict):
        raise ValueError("Profile API scope or bounded binding readback is incomplete")
    basic = profile.get("configuration", {}).get("basic") if isinstance(profile.get("configuration"), dict) else None
    if (profile.get("tenant_id") != gateway["tenant_id"] or
            profile.get("product_id") != gateway["product_id"] or
            profile.get("project_id") != gateway["project_id"] or
            type(profile.get("revision")) is not int or profile["revision"] < 1 or
            not isinstance(basic, dict) or not isinstance(profile.get("provenance"), list)):
        raise ValueError("Profile API scope or bounded binding readback is incomplete")
    selected_bindings = []
    for provider, field, kind in (("github", "repositories", "repository"), ("jira", "trackers", "tracker")):
        native_id = str(providers[provider]["native_id"])
        namespace = providers[provider]["namespace"]
        native_revision = "observation-sha256:" + hashlib.sha256(
            "\0".join((kind, namespace, native_id, native_sources[provider]["name"])).encode()).hexdigest()
        selected_provider = "atlassian-mcp" if provider == "jira" else provider
        selected_native = f"{providers[provider]['project_id']}:{native_id}" if provider == "jira" else native_id
        matched = [item for item in bindings if isinstance(item, dict) and
                   item.get("status") == "healthy" and
                   isinstance(item.get("selection"), dict) and
                   item["selection"].get("provider") == selected_provider and
                   item["selection"].get("kind") == kind and
                   item["selection"].get("namespace") == namespace and
                   item["selection"].get("native_id") == selected_native and
                   (provider != "jira" or
                    (item["selection"].get("share_with_product") is True and
                     item["selection"].get("product_id") == gateway["product_id"] and
                     item["selection"].get("jira_project_id") == str(providers[provider]["project_id"]) and
                     item["selection"].get("jira_project_key") == providers[provider]["project_key"] and
                     type(item["selection"].get("board_id")) is int and
                     str(item["selection"]["board_id"]) == native_id and
                     item["selection"].get("board_type") == native_sources[provider]["type"]))]
        refs = basic.get(field)
        if not isinstance(refs, list):
            raise ValueError("Profile API source reference is missing")
        connection = matched[0]["selection"].get("connection_ref") if len(matched) == 1 else None
        expected_ref = {"tenant_id": gateway["tenant_id"], "project_id": gateway["project_id"],
                        "source_connection_id": connection.get("id") if isinstance(connection, dict) else None,
                        "record_type": kind, "record_id": native_id, "record_revision": native_revision}
        expected_refs = [expected_ref]
        if selection is not None:
            expected_refs.extend({"tenant_id": current["tenant_id"], "project_id": current["project_id"],
                                  "source_connection_id": current["connection_id"], "record_type": extra_kind,
                                  "record_id": current["record_id"], "record_revision": current["record_revision"]}
                                 for other, current in selection["providers"].items()
                                 for section, extra_field, extra_kind in (DESTINATIONS[other],)
                                 if section == "basic" and extra_field == field)
        proofs = [proof for proof in profile["provenance"] if isinstance(proof, dict) and
                  proof.get("state") == "accepted" and proof.get("method") == "connector" and
                  proof.get("coverage") == "complete" and proof.get("paths") ==
                  ["/configuration/basic/" + field] and proof.get("source_refs") == [expected_ref] and
                  proof.get("binding_id") == (matched[0].get("id") if len(matched) == 1 else None) and
                  proof.get("binding_generation") == (matched[0].get("generation") if len(matched) == 1 else None) and
                  proof.get("field_map_version") == "devlake-profile-v1" and
                  proof.get("revision_basis") == "observation_only" and proof.get("observed_at")]
        if (len(matched) != 1 or len(refs) != len(expected_refs) or
                any(refs.count(reference) != 1 for reference in expected_refs) or len(proofs) != 1 or
                not isinstance(connection, dict) or not isinstance(connection.get("id"), str) or
                not connection["id"] or connection.get("kind") != (
                    "credential" if provider == "jira" else "github_installation") or
                (provider == "jira" and providers[provider].get("connection_id") is not None and
                 connection["id"] != providers[provider]["connection_id"]) or
                not isinstance(matched[0].get("id"), str) or not matched[0]["id"] or
                matched[0].get("project_id") != gateway["project_id"] or
                type(matched[0].get("generation")) is not int or matched[0]["generation"] < 1 or
                type(matched[0].get("revision")) is not int or matched[0]["revision"] < 1):
            raise ValueError("independent provider, binding and Profile API readbacks differ")
        selected_bindings.append((provider, matched[0]["id"], matched[0]["generation"],
                                  matched[0]["revision"], native_id))
    if selected_bindings[0][1] == selected_bindings[1][1]:
        raise ValueError("independent provider, binding and Profile API readbacks differ")
    for url, authorization, original, digest in snapshots:
        confirmation, confirmation_digest = read(url, authorization, hosts)
        if confirmation != original or confirmation_digest != digest:
            raise ValueError("provider or Profile readback changed during collection")
    if shared_jira is not None and shared_jira_board(providers["jira"], gateway, read, hosts) != shared_jira:
        raise ValueError("provider or Profile readback changed during collection")
    observations["profile"] = {"response_sha256": profile_digest,
                               "bindings_sha256": bindings_digest, "revision": profile["revision"],
                               "scope_sha256": hashlib.sha256(
                                   (gateway["product_id"] + "\0" + gateway["project_id"]).encode()).hexdigest(),
                               "selected_bindings_sha256": hashlib.sha256(
                                   json.dumps(selected_bindings, separators=(",", ":")).encode()).hexdigest()}
    if selection is not None:
        for provider in sorted(PROVIDERS):
            current = selection["providers"][provider]
            source = providers[provider]
            if (not isinstance(source, dict) or str(source.get("native_id")) != current["record_id"] or
                    current["project_id"] != gateway["project_id"] or
                    current["record_type"] != DESTINATIONS[provider][2] or
                    not isinstance(source.get("namespace"), str) or not source["namespace"]):
                raise ValueError("approved provider selection differs from source scope")
            if provider == "linear" and read is read_json:
                upstream, digest = read_json(source.get("url"), source.get("authorization"), hosts,
                                             body={"query": "query { team(id: " + json.dumps(current["record_id"]) + ") { id name } }"})
            else:
                upstream, digest = read(source.get("url"), source.get("authorization"), hosts)
            native_id, name = upstream_identity(provider, upstream)
            if str(native_id) != current["record_id"] or not isinstance(name, str) or not name:
                raise ValueError("provider source identity differs from approved selection")
            namespace = source["namespace"]
            if not upstream_namespace(provider, upstream, namespace):
                raise ValueError("provider source namespace differs from approved selection")
            profile_revision, binding_revision = upstream_revisions(provider, upstream, namespace)
            if current["record_revision"] != profile_revision:
                raise ValueError("independent provider, binding and Profile API readbacks differ")
            section, field, kind = DESTINATIONS[provider]
            content = profile.get("configuration", {}).get(section, {})
            refs = content.get(field) if isinstance(content, dict) else None
            path = f"/configuration/{section}/{field}"
            linked = [ref for ref in refs if isinstance(ref, dict) and
                      ref.get("tenant_id") == current["tenant_id"] and
                      ref.get("project_id") == current["project_id"] and
                      ref.get("source_connection_id") == current["connection_id"] and
                      ref.get("record_type") == kind and
                      str(ref.get("record_id")) == current["record_id"] and
                      ref.get("record_revision") == current["record_revision"]] if isinstance(refs, list) else []
            matched = [item for item in listing["items"] if isinstance(item, dict) and
                       item.get("id") == current["binding_id"] and
                       item.get("project_id") == current["project_id"] and
                       item.get("revision") == current["binding_revision"] and
                       item.get("generation") == current["source_generation"] and
                       item.get("status") == "healthy" and
                       isinstance(item.get("selection"), dict) and
                       item["selection"].get("provider") == provider and
                       item["selection"].get("kind") == kind and
                       item["selection"].get("namespace") == namespace and
                       str(item["selection"].get("native_id")) == current["record_id"] and
                       item.get("source_revision") == binding_revision]
            proofs = [proof for proof in profile["provenance"] if isinstance(proof, dict) and
                      proof.get("state") == "accepted" and proof.get("method") == "connector" and
                      proof.get("coverage") == "complete" and proof.get("paths") == [path] and
                      proof.get("source_refs") == linked and matched and
                      proof.get("binding_id") == matched[0]["id"]]
            if len(linked) != 1 or len(matched) != 1 or len(proofs) != 1:
                raise ValueError("independent provider, binding and Profile API readbacks differ")
            observations[provider] = {"revision": current, "response_sha256": digest,
                                      "binding_sha256": hashlib.sha256(json.dumps(matched[0], sort_keys=True).encode()).hexdigest()}
    return {"scope": "live-source-measurement", "source_revision": revision,
            "observed_at": datetime.now(timezone.utc).isoformat(), "observations": observations,
            **({"provider_selection_digest": selection_digest(selection, revision)} if selection is not None else {})}


def collect_campaign(config, manifest, revision, read=None, selection=None):
    from verify_campaign import _pilot_pins

    pins = _pilot_pins(manifest)
    if (pins["source_revision"] != revision or config.get("source_revision") != revision or
            not re.fullmatch(r"[0-9a-f]{40}", revision) or
            not re.fullmatch(r"[0-9a-f]{40}", pins["definition_revision"])):
        raise ValueError("Profile measurement differs from selected campaign revision")
    providers = config.get("providers")
    jira = providers.get("jira") if isinstance(providers, dict) else None
    if (not isinstance(jira, dict) or not isinstance(jira.get("connection_id"), str) or
            "url" in jira or "authorization" in jira):
        raise ValueError("campaign Profile measurement requires the Product-shared Jira connection")
    gateway = config.get("gateway")
    if not isinstance(gateway, dict):
        raise ValueError("campaign Profile measurement requires an independent Product observer")
    shared_jira_board_config(jira, gateway, config.get("allowed_hosts"))
    return {**collect(config, revision, read, selection), **pins}


def collect_execution(config, manifest, read=None, image_inspect=None):
    """Read independently authorized Go executions against one pinned OCI layout."""
    from verify_campaign import _pilot_pins

    connections = config.get("connections")
    if connections is None:
        measurement, _ = _collect_execution_one(config, manifest, read, image_inspect, "jenkins")
        return measurement
    if (not isinstance(connections, list) or len(connections) != 2 or
            not all(isinstance(connection, dict) for connection in connections)):
        raise ValueError("S10 requires exactly two selected connections")
    observed = {}
    identities = []
    for provider, connection in zip(("jenkins", "argocd"), connections):
        if set(connection) != {"gateway", provider}:
            raise ValueError("S10 provider selection differs from the two pinned connections")
        measured, identity = _collect_execution_one(
            {**config, **connection}, manifest, read, image_inspect, provider)
        observed[provider] = {**measured, "identity_sha256": {
            field: hashlib.sha256(str(value).encode()).hexdigest()
            for field, value in identity.items() if field != "scope"}}
        identities.append(identity)
    for field in ("operation_id", "binding_id", "connection_id"):
        if identities[0][field] == identities[1][field]:
            raise ValueError("S10 connections and operations must remain independent")
    if identities[0]["scope"] != identities[1]["scope"]:
        raise ValueError("S10 operations differ from the selected Product scope")
    return {**_pilot_pins(manifest), "scope": "two-provider-execution-measurement",
            "observations": observed}


def _collect_execution_one(config, manifest, read, image_inspect, provider):
    """Compare the Go page, current broker, Product operation and native readback."""
    import publish
    from verify_campaign import _instant, _pilot_pins

    pins = _pilot_pins(manifest)
    read = read or read_json
    hosts = config.get("allowed_hosts")
    gateway, native, image = (config.get(key) for key in ("gateway", provider, "image"))
    if (config.get("source_revision") != pins["source_revision"] or
            not isinstance(hosts, list) or not hosts or
            not all(isinstance(part, dict) for part in (gateway, native, image))):
        raise ValueError("execution source configuration or revision is missing")
    keys = ("tenant_id", "product_id", "project_id", "operation_id", "binding_id")
    if any(not isinstance(gateway.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", gateway[key]) for key in keys):
        raise ValueError("execution source operation scope is missing")
    base = gateway.get("profile_url")
    validate_access(base, gateway.get("authorization"), hosts)
    parsed = urlsplit(base)
    if parsed.query or not parsed.path.endswith("/products/" + gateway["product_id"] + "/projects/" + gateway["project_id"]):
        raise ValueError("execution source Product scope differs")
    validate_access(native.get("url"), native.get("authorization"), hosts)
    namespace = native.get("namespace")
    name = native.get("full_name") if provider == "jenkins" else native.get("name")
    if not isinstance(name, str) or not name or len(name) > 512 or not isinstance(namespace, str):
        raise ValueError("execution source native selection is missing")
    provider_url = urlsplit(native["url"])
    if provider == "jenkins":
        job_path = "/" + "/".join("job/" + quote(part, safe="") for part in name.split("/")) + "/api/json"
        if (any(part in ("", ".", "..") for part in name.split("/")) or
                namespace != (name.rpartition("/")[0] or "/") or
                not provider_url.path.endswith(job_path) or provider_url.query):
            raise ValueError("execution source native read is not the selected Jenkins job")
    else:
        parts = namespace.split("/")
        if (len(parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", part) for part in parts) or
                not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", name) or
                not provider_url.path.endswith("/applications/" + quote(name, safe="")) or
                provider_url.query != urlencode({"project": parts[0], "appNamespace": parts[1]})):
            raise ValueError("execution source native read is not the selected Argo CD application")
    layout = Path(image.get("layout") or "")
    if not layout.is_absolute() or layout.is_symlink():
        raise ValueError("execution source requires the independently retained OCI layout")
    inspected = (image_inspect or publish.inspect_execution)(layout, image.get("image_digest"), pins["source_revision"])
    if inspected.get("image_digest") != "sha256:" + pins["component_digests"]["connector"]:
        raise ValueError("execution image differs from accepted campaign component")
    operation_url = base + "/operations/" + gateway["operation_id"]
    evidence_url = operation_url + "/execution"
    bindings_url = base + "/bindings?limit=100"
    snapshots = []

    def observe(url, auth):
        document, sha = read(url, auth, hosts)
        snapshots.append((url, auth, document, sha))
        return document

    evidence = observe(evidence_url, gateway["authorization"])
    operation = observe(operation_url, gateway["authorization"])
    bindings = observe(bindings_url, gateway["authorization"])
    native_read_url = native["url"] + "?tree=fullName%2Cname%2C_class" if provider == "jenkins" else native["url"]
    upstream = observe(native_read_url, native["authorization"])
    if (not isinstance(evidence, dict) or evidence.get("schema_version") != "profile-discovery-execution/1" or
            any(evidence.get(key) != gateway[key] for key in keys[:-1]) or
            not isinstance(evidence.get("pages"), list) or len(evidence["pages"]) != 1 or
            not isinstance(operation, dict) or operation.get("id") != gateway["operation_id"] or
            any(operation.get(key) != gateway[key] for key in keys[:3]) or
            operation.get("kind") != "discoverSources" or operation.get("state") != "succeeded" or
            operation.get("coverage") != "complete" or operation.get("cursor") or
            not isinstance(bindings, dict) or bindings.get("next_cursor") is not None or
            not isinstance(bindings.get("items"), list) or len(bindings["items"]) > 100 or
            not isinstance(upstream, dict) or
            (provider == "jenkins" and (upstream.get("fullName") != name or
             upstream.get("name") != name.rsplit("/", 1)[-1] or upstream.get("_class") not in
             ("hudson.model.FreeStyleProject", "org.jenkinsci.plugins.workflow.job.WorkflowJob"))) or
            (provider == "argocd" and (upstream.get("metadata", {}).get("name") != name or
             upstream.get("metadata", {}).get("namespace") != namespace.split("/")[1] or
             upstream.get("spec", {}).get("project") != namespace.split("/")[0]))):
        raise ValueError("execution source readback differs from pinned operation or native job")
    if _instant(evidence.get("expires_at")) <= datetime.now(timezone.utc):
        raise ValueError("execution source readback has expired")
    selected = [item for item in bindings["items"] if isinstance(item, dict) and item.get("id") == gateway["binding_id"]]
    page = evidence["pages"][0]
    runtime, broker, output = (page.get(key) for key in ("runtime", "broker", "page"))
    if not all(isinstance(part, dict) for part in (runtime, broker, output)) or len(selected) != 1:
        raise ValueError("execution source lacks its independent binding or Go page")
    binding = selected[0]
    request, work = runtime.get("request"), broker.get("work")
    selection = binding.get("selection")
    if (not isinstance(request, dict) or not isinstance(work, dict) or not isinstance(selection, dict) or
            any(request.get(key) != gateway[key] for key in keys) or request.get("provider") != provider or
            not request.get("attempt_id") or request.get("cursor") != "" or request.get("limit") != 100 or
            any(work.get(key) != value for key, value in request.items()) or
            binding.get("status") != "healthy" or binding.get("project_id") != gateway["project_id"] or
            binding.get("generation") != work.get("binding_generation") or
            selection.get("provider") != provider or selection.get("kind") != DESTINATIONS[provider][2] or
            selection.get("namespace") != namespace or selection.get("native_id") != name or
            selection.get("connection_ref") != {"kind": "credential", "id": work.get("connection_id")} or
            work.get("installation") is not False or
            work.get("namespace") != namespace or
            runtime.get("provider_function") !=
            f"github.com/apache/devlake/plugins/{provider}/api.ADPListRemoteScopes" or
            any(runtime.get(key) != inspected.get(key) for key in
                ("customization_commit", "source_manifest_sha256", "executable_sha256")) or
            broker.get("action") != ("jenkins.job.read" if provider == "jenkins" else "argocd.application.read")):
        raise ValueError("execution source authority, selected image or executed function differs")
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    native_data = ({key: upstream[key] for key in ("fullName", "name", "_class")}
                   if provider == "jenkins" else upstream)
    envelope = {"jobs": [native_data]} if provider == "jenkins" else {"items": [native_data]}
    if broker.get("response_sha256") != hashlib.sha256(canonical(envelope)).hexdigest():
        raise ValueError("execution broker result differs from independent native readback")
    items = output.get("items")
    resources = operation.get("resources")
    display = upstream["name"] if provider == "jenkins" else name
    kind = DESTINATIONS[provider][2]
    fields = [kind, namespace, name, display]
    if provider == "jenkins":
        fields.append(name)
    expected = {"kind": kind, "namespace": namespace, "native_id": name,
                "name": display, "provenance": "observation_only",
                "source_revision": "observation-sha256:" + hashlib.sha256("\0".join(fields).encode()).hexdigest()}
    if provider == "jenkins":
        expected["full_name"] = name
    if (output.get("contract_version") != 1 or output.get("coverage") != "complete" or output.get("next_cursor") != "" or
            not isinstance(items, list) or len(items) != 1 or
            not isinstance(resources, list) or len(resources) != 1 or
            not isinstance(items[0], dict) or not isinstance(resources[0], dict) or
            set(items[0]) - (set(expected) | {"observed_at", "upstream_revision"}) or
            set(resources[0]) - (set(expected) | {"observed_at", "binding_id"}) or
            any(items[0].get(key) != value or resources[0].get(key) != value for key, value in expected.items()) or
            resources[0].get("binding_id") != gateway["binding_id"]):
        raise ValueError("actual Go page and admitted result differ from independent native job")
    for url, authorization, original, sha in snapshots:
        confirmation, confirmed_sha = read(url, authorization, hosts)
        if confirmation != original or confirmed_sha != sha:
            raise ValueError("execution readback changed during collection")
    measured = {**pins, "scope": "partial-jenkins-execution-measurement" if provider == "jenkins"
                else "partial-argocd-execution-measurement", "image": inspected,
                "provider_function": runtime["provider_function"],
                "execution_sha256": hashlib.sha256(canonical(evidence)).hexdigest(),
                "operation_sha256": hashlib.sha256(canonical(operation)).hexdigest(),
                "native_sha256": hashlib.sha256(canonical(native_data)).hexdigest(),
                "bindings_sha256": hashlib.sha256(canonical(bindings)).hexdigest()}
    identity = {"scope": tuple(gateway[key] for key in keys[:3]),
                "operation_id": gateway["operation_id"], "binding_id": gateway["binding_id"],
                "connection_id": work["connection_id"]}
    return measured, identity


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read independent provider and Profile API sources")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--require-providers", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = private_json(args.manifest)
        if manifest.get("source_revision") != args.revision:
            raise ValueError("campaign manifest differs from source revision")
        selection = manifest.get("provider_selection")
        if args.require_providers:
            protected = json.loads(os.environ.get("ADP_DEVLAKE_PROVIDER_SELECTION", "null"))
            if selection != protected or selection is None:
                raise ValueError("protected provider selection differs from campaign manifest")
        result = collect_campaign(private_json(args.config), manifest, args.revision, selection=selection)
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
    except (ValueError, OSError) as error:
        print(f"FAIL provider/Profile source: {error if isinstance(error, ValueError) else 'output unavailable'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
