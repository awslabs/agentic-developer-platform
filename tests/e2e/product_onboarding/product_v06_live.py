"""Deployed issue-8256 AC-01 source producer: a real client run, not a report reader.

The reviewed SCN-01 check in ``test_v06.py`` validates a protected attempt
report. Nothing in the repository produced that report, so 8256/AC-01 had no
deployed test producer and the fail-closed completion inventory refused the
regression attempt before any live case could run.

This module performs the deployed work behind the SCN-01 report: source
discovery on the run-owned Project, run-owned binding creation and
verification, independent API, installed-CLI, browser and provider readback,
and retirement of exactly the bindings the run created. The reviewed validator
is applied to the assembled report before it is written, so an incomplete,
shared or uncleaned observation fails the producer instead of being published.

Deployment access is injected as named ports, so the orchestration is exercised
offline with fakes and a capability that is not authorized for the run raises
``SourcePrerequisite`` naming the missing endpoint or fixture instead of
fabricating an observation. SCN-02 and SCN-03 keep failing the inventory guard
until their producers land.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from tests.e2e.product_onboarding.test_v06 import collect_pinned_source_reuse, verify_live_source_reuse

CLIENT_SURFACES = ("api", "installed_cli", "browser")
SELECTION_KINDS = ("repository", "environment")
BINDING_ID_CHARACTERS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")

PREREQUISITES = {
    "discover": (
        "Deployed source discovery is unavailable: GET /api/v1/products/{product}/projects/{project}/sources"
        " must answer for the run-owned Project before issue-8256 can be observed"
    ),
    "environment_selection": (
        "Issue-8256 needs an authorized AWS environment selection from the dev-environment connection: "
        "GET /api/v1/products/{product}/projects/{project}/sources?connection_kind=environment returned no "
        "resource, and the protected browser fixture configuration publishes only GitHub repository "
        "selections, so no verified_environment can be produced"
    ),
    "installed_cli_sources": (
        "The served CLI publishes no source or binding readback command, so the installed_cli surface of "
        "issue-8256 cannot be observed; a served CLI source readback command must be published for this run"
    ),
    "browser_sources": (
        "The served UI exposes no run-observable sources surface for this Project, so the browser surface of "
        "issue-8256 cannot be observed"
    ),
    "create_binding": (
        "POST /api/v1/products/{product}/projects/{project}/bindings is unavailable for the run-owned Project"
    ),
    "verify_binding": (
        "POST /api/v1/products/{product}/projects/{project}/bindings/{binding}/verify is unavailable for the "
        "run-owned Project"
    ),
    "list_bindings": (
        "GET /api/v1/products/{product}/projects/{project}/bindings is unavailable, so bindings cannot be "
        "read back independently"
    ),
    "unlink_binding": (
        "DELETE /api/v1/products/{product}/projects/{project}/bindings/{binding} is unavailable, so the run "
        "cannot own its own cleanup"
    ),
    "read_surface": "An independent client surface for issue-8256 is not available to this run",
    "read_provider": (
        "Issue-8256 needs an independent read-only provider readback (authorized GitHub repository GET and "
        "sts:GetCallerIdentity); no independent provider credential is published to this run"
    ),
    "provider_calls": "The independent provider readback does not record its own calls",
    "artifact": "The run has no private capture directory for durable surface artifacts",
}


class SourcePrerequisite(RuntimeError):
    """An authorized deployed capability for issue-8256 is not published to this run."""


def utc_now():
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def port(ports, name):
    """Return a published port, or refuse with the exact missing endpoint or fixture."""
    value = ports.get(name) if isinstance(ports, dict) else None
    if not callable(value):
        raise SourcePrerequisite(PREREQUISITES.get(name, "Deployed capability " + str(name) + " is unavailable"))
    return value


def checked_ref(value, surface):
    if not isinstance(value, str) or not value:
        raise ValueError("The " + str(surface) + " surface produced no durable artifact reference")
    return value


def checked_binding_id(binding):
    identifier = binding.get("id") if isinstance(binding, dict) else binding
    if (not isinstance(identifier, str) or not identifier or len(identifier) > 64
            or set(identifier) - BINDING_ID_CHARACTERS):
        raise ValueError("Deployed source binding readback has no bounded identifier")
    return identifier


def listed_ids(views):
    if not isinstance(views, list):
        raise ValueError("Deployed source binding readback is not a list")
    return [checked_binding_id(view) for view in views]


def require_selections(selections):
    """Refuse to continue unless both a repository and an environment source are selected."""
    if not isinstance(selections, dict) or set(selections) != set(SELECTION_KINDS):
        raise SourcePrerequisite(PREREQUISITES["environment_selection"])
    for kind in SELECTION_KINDS:
        selection = selections[kind]
        if (not isinstance(selection, dict) or selection.get("kind") != kind
                or not isinstance(selection.get("native_id"), str) or not selection["native_id"]):
            raise SourcePrerequisite(PREREQUISITES["environment_selection"])
    return selections


def surface_views(views, surface):
    """Keep a client surface from reporting a source it did not actually read back."""
    if not isinstance(views, dict):
        raise ValueError("The " + str(surface) + " surface produced no source readback")
    for kind in SELECTION_KINDS:
        view = views.get(kind)
        if not isinstance(view, dict) or view.get("kind") != kind:
            raise ValueError("The " + str(surface) + " surface did not read back the " + kind + " source")
    return views


def protected_report(path, payload):
    """Write a run-owned report that only this run can read."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("Protected source report must not be a symlink")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
    path.chmod(0o600)
    return str(path)


def retire_owned(ports, owned, run_id, source_revision, provider_before):
    """Unlink exactly the bindings this run created and read the result back independently."""
    owned = sorted(owned)
    unlink = port(ports, "unlink_binding")
    attempts = 0
    for binding_id in owned:
        unlink(binding_id)
        attempts += 1
    remaining = [binding_id for binding_id in listed_ids(port(ports, "list_bindings")()) if binding_id in owned]
    provider_after = port(ports, "read_provider")()
    return {
        "run_id": run_id,
        "source_revision": source_revision,
        "unlinked_binding_ids": owned,
        "remaining_owned_binding_ids": remaining,
        "independent_provider_unchanged": provider_after == provider_before,
        "cleanup_attempts": attempts,
        "observed_at": utc_now(),
    }


def run_source_reuse(ports, *, run_id, tmp_path, report_path):
    """SCN-01: reuse selected sources on every independent surface, then retire them."""
    pinned = collect_pinned_source_reuse(tmp_path, run_id)
    source_revision, requirements_revision = pinned["source_revision"], pinned["requirements_revision"]
    selections = require_selections(port(ports, "discover")())
    provider_before = port(ports, "read_provider")()
    owned, bindings, observations = [], {}, {}
    try:
        for kind in SELECTION_KINDS:
            binding = port(ports, "create_binding")(selections[kind])
            owned.append(checked_binding_id(binding))
            bindings[kind] = port(ports, "verify_binding")(binding)
        owned.sort()
        for surface in CLIENT_SURFACES:
            views = surface_views(port(ports, "read_surface")(surface, bindings), surface)
            observations[surface] = {
                "status": "passed",
                "artifact_ref": checked_ref(views.get("artifact_ref"), surface),
                "run_id": run_id,
                "source_revision": source_revision,
                "repository": views["repository"],
                "environment": views["environment"],
            }
        provider_after = port(ports, "read_provider")()
        observations["independent_provider"] = {
            "status": "passed",
            "artifact_ref": checked_ref(port(ports, "artifact")("independent-provider"), "independent_provider"),
            "run_id": run_id,
            "source_revision": source_revision,
            "calls": list(port(ports, "provider_calls")()),
            "before": provider_before,
            "after": provider_after,
        }
    finally:
        receipt = retire_owned(ports, owned, run_id, source_revision, provider_before)
    report = {
        "run_id": run_id,
        "source_revision": source_revision,
        "requirements_revision": requirements_revision,
        "owned_binding_ids": sorted(owned),
        "observations": observations,
        "cleanup": receipt,
    }
    case = collect_pinned_source_reuse(tmp_path, run_id, sorted(owned))
    if not verify_live_source_reuse(case, report):
        raise ValueError("The deployed source reuse report was not accepted by the reviewed SCN-01 check")
    return protected_report(report_path, report)


def project_path(fixture):
    return ("/api/v1/products/" + quote(fixture["product_id"], safe="")
            + "/projects/" + quote(fixture["project_id"], safe=""))


def owner_headers(owner, **extra):
    return {"Authorization": "Bearer " + owner["access_token"], **extra}


def api_json(provider, owner, method, url, *, body=None, headers=None, expected=(200, 201, 202)):
    options = {"headers": owner_headers(owner, **(headers or {})), "timeout": 30_000}
    if body is not None:
        options["data"] = body
        options["headers"]["Content-Type"] = "application/json"
    response = getattr(provider.request, method)(url, **options)
    if response.status not in expected:
        raise ValueError("The deployed source API answered HTTP " + str(response.status)
                         + " for " + method.upper() + " " + url.rpartition("/api/")[2])
    return {} if response.status == 204 else response.json()


def flatten_binding(view):
    """Present a deployed binding as the surface observation the reviewed check reads."""
    if not isinstance(view, dict):
        raise ValueError("Deployed binding readback is not an object")
    selection = view.get("selection") if isinstance(view.get("selection"), dict) else {}
    observation = {key: value for key, value in view.items() if key != "selection"}
    for key, value in selection.items():
        observation.setdefault(key, value)
    return observation


def independent_provider_readback(resources, calls, environ=None):
    """Read the real providers back read-only, independently of the Product API."""
    environ = os.environ if environ is None else environ
    slug = resources.get("repository_slug")
    token = environ.get("GITHUB_TOKEN") or environ.get("GH_TOKEN")
    if not slug or not token:
        raise SourcePrerequisite(PREREQUISITES["read_provider"])
    import urllib.request

    url = "https://api.github.com/repos/" + slug
    request = urllib.request.Request(url, headers={  # noqa: S310 - fixed https host
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    calls.append("GET " + url)
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https host
        repository = json.loads(response.read().decode("utf-8"))
    try:
        import boto3

        identity = boto3.client("sts").get_caller_identity()
    except Exception as error:  # noqa: BLE001 - an absent authorized readback is a prerequisite
        raise SourcePrerequisite(PREREQUISITES["read_provider"]) from error
    calls.append("sts:GetCallerIdentity")
    return {
        "repository": {"id": repository["id"], "owner": {"id": repository["owner"]["id"]},
                       "updated_at": repository["updated_at"]},
        "environment": {"account_id": identity["Account"],
                        "region": environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                        "role_ref": identity["Arn"]},
    }


def build_source_ports(provider, fixture, directory, *, page=None, environ=None):
    """Wire the deployed capabilities this run can authorize; omit the rest by name."""
    from tests.e2e.product_onboarding.product_v02_record import private_json

    environ = os.environ if environ is None else environ
    base = provider.base_url + project_path(fixture)
    owner, directory = fixture["owner"], Path(directory)
    calls, discovered = [], {}

    def artifact(name, payload=None):
        return private_json(directory / (fixture["run_id"] + "-v06-" + name + ".json"),
                            {"run_id": fixture["run_id"], "surface": name} if payload is None else payload)

    def sources(kind):
        query = urlencode({"connection_kind": kind, "limit": 50})
        return api_json(provider, owner, "get", base + "/sources?" + query, expected=(200,))

    def discover():
        selections = {}
        for kind in SELECTION_KINDS:
            resources = sources(kind).get("resources") or []
            if not resources:
                raise SourcePrerequisite(PREREQUISITES["environment_selection"])
            resource = resources[0]
            selections[kind] = {"kind": kind, "provider": resource.get("provider"),
                                "namespace": resource.get("namespace"), "native_id": resource.get("native_id"),
                                "connection_id": resource.get("connection_id")}
            if kind == "repository":
                discovered["repository_slug"] = resource.get("full_name") or resource.get("slug")
        return selections

    def bindings_url(binding_id=None, suffix=""):
        if binding_id is None:
            return base + "/bindings"
        return base + "/bindings/" + quote(binding_id, safe="") + suffix

    def create_binding(selection):
        return api_json(provider, owner, "post", bindings_url(), body={"selection": selection},
                        headers={"Idempotency-Key": fixture["run_id"] + "-bind-" + str(selection.get("kind"))})

    def list_bindings():
        return api_json(provider, owner, "get", bindings_url(), expected=(200,)).get("bindings") or []

    def verify_binding(binding):
        binding_id = checked_binding_id(binding)
        api_json(provider, owner, "post", bindings_url(binding_id, "/verify"), body={},
                 headers={"Idempotency-Key": fixture["run_id"] + "-verify-" + binding_id})
        for view in list_bindings():
            if view.get("id") == binding_id:
                return flatten_binding(view)
        raise ValueError("A verified source binding is missing from its own independent readback")

    def unlink_binding(binding_id):
        api_json(provider, owner, "delete", bindings_url(binding_id), expected=(200, 202, 204))

    def observed_kinds(views):
        flattened = [flatten_binding(view) for view in views]
        return {view.get("kind"): view for view in flattened}

    def read_api_surface():
        views = observed_kinds(list_bindings())
        return {"repository": views.get("repository"), "environment": views.get("environment"),
                "artifact_ref": artifact("api", views)}

    def read_browser_surface():
        if page is None:
            raise SourcePrerequisite(PREREQUISITES["browser_sources"])
        from tests.e2e.chat.helpers import inject_tokens_and_navigate
        from tests.e2e.new_ui.product_navigation import open_product_section

        inject_tokens_and_navigate(page, owner, path=project_path(fixture).replace("/api/v1", ""))
        with page.expect_response(
            lambda response: response.url.endswith("/bindings") and response.request.method == "GET"
        ) as captured:
            open_product_section(page, "Sources")
        body = captured.value.json()
        views = observed_kinds(body.get("bindings") or [])
        return {"repository": views.get("repository"), "environment": views.get("environment"),
                "artifact_ref": artifact("browser", body)}

    def read_surface(surface, bindings):
        if surface == "api":
            return read_api_surface()
        if surface == "browser":
            return read_browser_surface()
        raise SourcePrerequisite(PREREQUISITES["installed_cli_sources"])

    return {
        "discover": discover,
        "create_binding": create_binding,
        "verify_binding": verify_binding,
        "list_bindings": list_bindings,
        "unlink_binding": unlink_binding,
        "read_surface": read_surface,
        "read_provider": lambda: independent_provider_readback(discovered, calls, environ),
        "provider_calls": lambda: list(calls),
        "artifact": artifact,
    }
