"""Optional Product/workspace discovery for the verified Superplane webhook.

Only planning metadata crosses this boundary; execution still revalidates all
workspace and spending authority. Old gateways/outages leave dispatch available.
"""

import base64
import hashlib
import json
import logging
import os
import re
import time
import urllib.request

import botocore.auth
import botocore.awsrequest
import botocore.session

MAX_CONTEXT_BYTES = 16384
LOOKUP_SECONDS = 8
log = logging.getLogger(__name__)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def source_for(envelope):
    ref = envelope["source_ref"]
    return {
        "provider": "github",
        "instance": "https://github.com",
        "repository_id": ref.get("provider_repository_id"),
        "repository": ref["repo"],
        "issue": ref["issue"],
    }


def unavailable(source):
    return {
        "schema_version": 1,
        "status": "unavailable",
        "source": source,
        "choices": [],
    }


def _named(value):
    return (
        isinstance(value, dict)
        and set(value) == {"id", "name"}
        and isinstance(value["id"], str)
        and re.fullmatch(r"[A-Za-z0-9_.:-]{1,255}", value["id"]) is not None
        and isinstance(value["name"], str)
        and 0 < len(value["name"]) <= 200
        and not any(ord(char) < 32 or ord(char) == 127 for char in value["name"])
    )


def validate_context(value, source):
    if (
        not isinstance(value, dict)
        or len(canonical(value).encode()) > MAX_CONTEXT_BYTES
        or set(value)
        - {
            "schema_version",
            "status",
            "source",
            "choices",
            "choices_truncated",
            "product",
            "project",
            "superplane",
        }
        or value.get("schema_version") != 1
        or value.get("source") != source
        or value.get("status")
        not in {"resolved", "selection_required", "unbound", "unavailable"}
        or not isinstance(value.get("choices"), list)
        or len(value["choices"]) > 8
    ):
        raise ValueError("invalid planning context")
    if "choices_truncated" in value and type(value["choices_truncated"]) is not bool:
        raise ValueError("invalid planning context")
    for choice in value["choices"]:
        if (
            not isinstance(choice, dict)
            or set(choice) != {"product", "project"}
            or not all(_named(choice[k]) for k in choice)
        ):
            raise ValueError("invalid planning choice")
    if value["status"] == "resolved":
        if (
            not _named(value.get("product"))
            or not _named(value.get("project"))
            or value["choices"]
        ):
            raise ValueError("invalid resolved planning context")
    elif "product" in value or "project" in value:
        raise ValueError("unresolved planning context has selected scope")
    workspace = value.get("superplane")
    if workspace is not None:
        if (
            not isinstance(workspace, dict)
            or set(workspace)
            - {"status", "workspaces", "selected_workspace_id", "code"}
            or workspace.get("status")
            not in {"resolved", "selection_required", "unbound", "unavailable"}
            or not isinstance(workspace.get("workspaces"), list)
            or len(workspace["workspaces"]) > 64
            or not all(_named(row) for row in workspace["workspaces"])
            or (
                "code" in workspace
                and (
                    not isinstance(workspace["code"], str)
                    or re.fullmatch(r"workspace_[a-z_]{1,64}", workspace["code"])
                    is None
                )
            )
        ):
            raise ValueError("invalid workspace planning context")
        if workspace.get("selected_workspace_id") is not None:
            if (
                workspace["status"] != "resolved"
                or len(workspace["workspaces"]) != 1
                or workspace["workspaces"][0]["id"]
                != workspace["selected_workspace_id"]
            ):
                raise ValueError("invalid selected workspace")
        ids = [row["id"] for row in workspace["workspaces"]]
        if len(ids) != len(set(ids)) or (
            workspace["status"] == "resolved"
            and workspace.get("selected_workspace_id") not in ids
        ):
            raise ValueError("invalid workspace selection")
        if value["status"] != "resolved" and workspace["workspaces"]:
            raise ValueError("workspace has no resolved Product")
    return value


def restore_snapshot(envelope, execution):
    """Restore first dispatch context, including its absence on legacy runs."""
    encoded = execution.get("repository_context", {}).get("S")
    envelope.pop("repository_context", None)
    if encoded is not None:
        envelope["repository_context"] = validate_context(
            json.loads(encoded), source_for(envelope)
        )


def lookup_context(envelope, event):
    source = source_for(envelope)
    fallback = unavailable(source)
    started = time.monotonic()
    try:
        if (
            type(source["repository_id"]) is not int
            or source["repository_id"] < 1
            or type(source["issue"]) is not int
            or source["issue"] < 1
            or envelope["tenant_id"] != event.tenant_id
            or source["repository"] != event.repo
        ):
            return fallback
        endpoint = os.environ.get("ADP_AGENT_CONTROL_ENDPOINT", "").rstrip("/")
        match = re.fullmatch(
            r"https://[a-z0-9]+\.execute-api\.([a-z0-9-]+)\.amazonaws\.com(?:\.cn)?/[A-Za-z0-9_-]+(?:/agent)?/internal/v1/agent",
            endpoint,
        )
        if not match:
            return fallback
        installation = envelope["source_ref"]["installation_id"]
        if type(installation) is not int or installation < 1:
            return fallback
        document = {
            "tenant_id": event.tenant_id,
            "human_id": event.human_id,
            "source": source,
            "installation_id": installation,
        }
        data = canonical(document).encode()
        credentials = botocore.session.get_session().get_credentials()
        if credentials is None:
            return fallback
        frozen = credentials.get_frozen_credentials()
        region = match[1]
        proof = botocore.awsrequest.AWSRequest(
            method="POST",
            url=f"https://sts.{region}.amazonaws.com/",
            data="Action=GetCallerIdentity&Version=2011-06-15",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "x-adp-work-invocation": hashlib.sha256(data).hexdigest(),
            },
        )
        botocore.auth.SigV4Auth(frozen, "sts", region).add_auth(proof)
        proof_header = base64.b64encode(
            canonical({k.lower(): v for k, v in proof.headers.items()}).encode()
        ).decode()
        url = endpoint + "/work/repository-context"
        signed = botocore.awsrequest.AWSRequest(
            method="POST",
            url=url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Adp-Producer-Proof": proof_header,
            },
        )
        botocore.auth.SigV4Auth(frozen, "execute-api", region).add_auth(signed)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        remaining = LOOKUP_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            return fallback
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        with opener.open(
            urllib.request.Request(
                url, data=data, headers=dict(signed.headers), method="POST"
            ),
            timeout=remaining,
        ) as response:
            raw = response.read(MAX_CONTEXT_BYTES + 1)
            if (
                response.status != 200
                or len(raw) > MAX_CONTEXT_BYTES
                or time.monotonic() - started >= LOOKUP_SECONDS
            ):
                return fallback
        return validate_context(json.loads(raw), source)
    except Exception as error:
        log.info("Optional repository context unavailable (%s)", type(error).__name__)
        return fallback
