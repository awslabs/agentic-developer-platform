"""Independent receipt and provider observations for financial recovery."""

import base64
import hashlib
import json
import os
import re
from urllib.parse import quote

import requests

from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import session_url


def confirmation_receipts(provider, fixture, session_id, record):
    """Correlate stored fingerprints with executed CLI keys; reject unknown writes."""
    payload = api_json(record.request(provider.request), fixture["observer"], "get",
                       session_url(provider.base_url, fixture, session_id, "/receipts?limit=100"))
    if (payload.get("session_id") != session_id
            or any(payload.get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id"))
            or payload.get("next_cursor") is not None
            or payload.get("idempotency_fingerprint_algorithm") != "sha256-json-key-v1"
            or not isinstance(payload.get("items"), list)):
        raise AssertionError("Independent confirmation receipts are incomplete or belong to another scope")
    keys = {}
    for event in record.cli_events:
        arguments = list(event.get("command", []))
        if arguments[:2] == ["adp", "onboard"]:
            arguments = arguments[2:]
        if not arguments or arguments[0] != "step" or event.get("exit_code", 0) != 0:
            continue
        expected = {"--product": fixture["product_id"], "--project": fixture["project_id"],
                    "--session": session_id, "--section": "financials"}
        options = {}
        for name in (*expected, "--idempotency-key"):
            if arguments.count(name) == 1 and arguments.index(name) + 1 < len(arguments):
                options[name] = arguments[arguments.index(name) + 1]
        if any(options.get(name) != value for name, value in expected.items()):
            continue
        key = options.get("--idempotency-key")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
            continue
        digest = hashlib.sha256(json.dumps({"key": key}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        keys[digest] = key
    receipts, seen = [], set()
    for receipt in payload["items"]:
        if receipt.get("action") != "confirm":
            continue
        if (receipt.get("step_id") != "financials" or not receipt.get("id") or receipt["id"] in seen
                or receipt.get("idempotency_fingerprint") not in keys):
            raise AssertionError("Independent confirmation receipt has no matching executed request")
        seen.add(receipt["id"])
        # The raw key comes from the executed client. Its fingerprint and
        # operation identity come independently from committed server history.
        receipts.append({**receipt, "idempotency_key": keys[receipt["idempotency_fingerprint"]]})
    return receipts


def document_observer(binding, source_ref):
    """Read the source through the workflow's separate read-only GitHub credential."""
    repository, separator, path = binding["native_id"].partition(":")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if (not token or not separator or repository != os.environ.get("GITHUB_REPOSITORY_ID")
            or not re.fullmatch(r"[1-9][0-9]{0,19}", repository)
            or not path or len(path) > 400 or any(part in ("", ".", "..") for part in path.split("/"))
            or "\\" in path or any(ord(character) < 32 for character in path)):
        raise ValueError("Financial source observation needs the workflow's authorized repository and document")

    def read_json(suffix):
        response = requests.get("https://api.github.com" + suffix, timeout=30, allow_redirects=False,
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        if response.status_code != 200:
            raise AssertionError("Independent financial source read is unavailable")
        if len(response.content) > 256 * 1024:
            raise AssertionError("Independent financial source read exceeded its bound")
        return response.json()

    def observe():
        repo = read_json("/repositories/" + repository)
        name = repo.get("full_name")
        if (str(repo.get("id")) != repository or not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", name)
                or name.split("/")[1] in (".", "..")):
            raise AssertionError("Independent provider returned a different repository")
        document = read_json("/repos/" + name + "/contents/" + quote(path, safe="/"))
        if (document.get("type") != "file" or document.get("path") != path or document.get("encoding") != "base64"
                or type(document.get("size")) is not int or not 0 < document["size"] <= 65536
                or not isinstance(document.get("content"), str) or len(document["content"]) > 131072):
            raise AssertionError("Independent financial source is not the selected bounded file")
        content = base64.b64decode(document["content"].replace("\n", ""), validate=True)
        blob = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content, usedforsecurity=False).hexdigest()
        if (len(content) != document["size"] or blob != document.get("sha")
                or source_ref.get("record_id") != binding["native_id"] or blob != source_ref.get("record_revision")):
            raise AssertionError("Financial source content differs from the imported proposal")
        return {"repository_id": repository, "native_id": binding["native_id"], "git_blob_sha": blob,
                "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}

    return observe
