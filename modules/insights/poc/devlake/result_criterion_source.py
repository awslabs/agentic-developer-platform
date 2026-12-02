"""Observe published result data and independent API/CLI decisions for frozen criteria."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request

import infrastructure_source
import native_source
import served_result_source
import verify_campaign


CLI = Path(__file__).resolve().parents[3] / "gateway/cli/adp-insights.py"
MAX_RESULT = native_source.MAX_RESPONSE


def _endpoint(binding, *, cursor=None, limit=100):
    if (not isinstance(binding, dict) or
            any(not isinstance(binding.get(key), str) or not binding[key]
                for key in ("url", "authorization", "project_id", "product_id", "as_of")) or
            not isinstance(binding.get("allowed_hosts"), list) or not binding["allowed_hosts"] or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", binding["project_id"]) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", binding["product_id"]) or
            type(limit) is not int or limit not in (1, 100) or
            cursor is not None and (not isinstance(cursor, str) or
                                    not re.fullmatch(r"[A-Za-z0-9_.-]{1,512}", cursor))):
        raise ValueError("approved result reader selection is incomplete")
    parsed = urlsplit(binding["url"])
    expected = f"/engineering-insights/v1/projects/{binding['project_id']}/results"
    if (parsed.scheme != "https" or parsed.hostname not in binding["allowed_hosts"] or
            parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment or
            parsed.query or parsed.path not in (expected, "/api" + expected) or
            not binding["authorization"].startswith("Bearer ") or
            not binding["authorization"][7:]):
        raise ValueError("approved result reader endpoint differs from selected scope")
    query = [("view", "business_context"), ("product_id", binding["product_id"]),
             ("as_of", binding["as_of"]), ("limit", str(limit))]
    if cursor is not None:
        query.append(("cursor", cursor))
    return urlunsplit(parsed._replace(query=urlencode(query)))


def api_read(binding, *, cursor=None, limit=100):
    endpoint = _endpoint(binding, cursor=cursor, limit=limit)
    request = Request(endpoint, headers={"Authorization": binding["authorization"],
                                         "Accept": "application/json"})
    try:
        with native_source.build_opener(native_source.NoRedirect()).open(request, timeout=30) as response:
            status, raw = response.status, response.read(MAX_RESULT + 1)
    except HTTPError as error:
        if error.code not in (401, 404, 409):
            raise ValueError("result API readback failed") from error
        status, raw = error.code, error.read(MAX_RESULT + 1)
    except (URLError, TimeoutError, OSError) as error:
        raise ValueError("result API readback failed") from error
    if len(raw) > MAX_RESULT:
        raise ValueError("result API readback exceeds source bound")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("result API readback is invalid") from error
    if not isinstance(document, dict) or status not in (200, 401, 404, 409):
        raise ValueError("result API readback is invalid")
    return status, document


def cli_read(binding, *, cursor=None):
    _endpoint(binding, cursor=cursor)
    home = binding.get("cli_home")
    if not isinstance(home, str) or not Path(home).is_absolute() or not Path(home).is_dir():
        raise ValueError("approved CLI session is missing")
    command = [sys.executable, str(CLI), "context", "show", "--project", binding["project_id"],
               "--product", binding["product_id"], "--as-of", binding["as_of"], "--json"]
    if cursor is not None:
        command.extend(("--cursor", cursor))
    try:
        result = subprocess.run(command, capture_output=True, timeout=45, check=False,
                                env={"HOME": home, "ADP_HOME": home, "PATH": os.environ.get("PATH", "")})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("result CLI readback is unavailable") from error
    if len(result.stdout) > MAX_RESULT or len(result.stderr) > MAX_RESULT:
        raise ValueError("result CLI readback exceeds source bound")
    try:
        body = json.loads(result.stdout)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("result CLI readback is invalid") from error
    if not isinstance(body, dict) or result.returncode not in (0, 4, 5):
        raise ValueError("result CLI readback is invalid")
    return result.returncode, body


def read_policy_transition(binding, selection, stage, previous=None):
    _endpoint(binding)
    if (not isinstance(selection, dict) or
            any(not isinstance(selection.get(key), str) or
                not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", selection[key])
                for key in ("binding_id", "unlink_key", "create_key", "verify_key")) or
            not isinstance(selection.get("source_connection_id"), str) or not selection["source_connection_id"] or
            any(len(selection[key]) < 16 or len(selection[key]) > 128
                for key in ("unlink_key", "create_key", "verify_key")) or
            len({selection[key] for key in ("unlink_key", "create_key", "verify_key")}) != 3 or
            stage not in ("authorized", "revoked", "restored")):
        raise ValueError("selected source transition is incomplete")
    parsed = urlsplit(binding["url"])
    prefix = "/api" if parsed.path.startswith("/api/") else ""
    base = (f"{prefix}/v1/products/{binding['product_id']}/projects/"
            f"{binding['project_id']}")

    def request(path, *, method="GET", payload=None, revision=None, key=None, status=200):
        headers = {"Authorization": binding["authorization"], "Accept": "application/json"}
        if revision is not None:
            headers.update({"If-Profile-Revision": str(revision), "Idempotency-Key": key})
        if payload is not None:
            headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode() if payload is not None else None
        resource, _, query = path.partition("?")
        call = Request(urlunsplit(parsed._replace(path=base + resource, query=query)), data=body,
                       headers=headers, method=method)
        try:
            with native_source.build_opener(native_source.NoRedirect()).open(call, timeout=30) as response:
                if response.status not in (status if isinstance(status, tuple) else (status,)):
                    raise ValueError("current source transition readback failed")
                raw = response.read(MAX_RESULT + 1)
                profile_revision = response.headers.get("Profile-Revision")
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            raise ValueError("current source transition readback failed") from error
        if len(raw) > MAX_RESULT:
            raise ValueError("current source transition readback exceeds source bound")
        try:
            result = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("current source transition readback is invalid") from error
        if not isinstance(result, dict):
            raise ValueError("current source transition readback is invalid")
        if (not isinstance(profile_revision, str) or not profile_revision.isdecimal() or
                not 1 <= int(profile_revision) <= 9007199254740991):
            raise ValueError("current source profile revision is unavailable")
        return result, int(profile_revision)

    if stage != "authorized" and (not isinstance(previous, dict) or
                                   type(previous.get("profile_revision")) is not int):
        raise ValueError("prior source profile revision required")
    if stage == "revoked":
        desired = previous.get("binding", {}).get("selection")
        if (not isinstance(desired, dict) or not isinstance(desired.get("connection_ref"), dict) or
                desired["connection_ref"].get("id") != selection["source_connection_id"]):
            raise ValueError("selected source cannot be restored after unlink")
        try:
            unlink, revision = request("/bindings/" + selection["binding_id"], method="DELETE",
                                       revision=previous["profile_revision"], key=selection["unlink_key"])
            if unlink.get("id") != selection["binding_id"] or unlink.get("status") != "unlinked" or revision != previous["profile_revision"] + 1:
                raise ValueError("selected source unlink was not acknowledged")
        except ValueError as error:
            try:
                listing, revision = request("/bindings?limit=100")
                if any(item.get("id") == selection["binding_id"] and item.get("status") == "unlinked"
                       for item in listing.get("items", []) if isinstance(item, dict)):
                    read_policy_transition(binding, selection, "restored",
                                           {"profile_revision": revision, "desired": desired})
            except (ValueError, TypeError) as recovery_error:
                raise ValueError("selected source unlink may require operator restoration") from recovery_error
            raise ValueError("selected source unlink was not confirmed") from error
    elif stage == "restored":
        desired = previous.get("desired")
        if not isinstance(desired, dict) or desired.get("connection_ref", {}).get("id") != selection["source_connection_id"]:
            raise ValueError("selected source cannot be restored")
        created, revision = request("/bindings", method="POST", payload=desired,
                                    revision=previous["profile_revision"], key=selection["create_key"], status=(200, 201))
        restored_id = created.get("id")
        if (not isinstance(restored_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", restored_id) or
                restored_id == selection["binding_id"] or created.get("selection") != desired or
                revision != previous["profile_revision"] + 1):
            raise ValueError("selected source recreate was not acknowledged")
        for attempt in range(4):
            verification, verified_revision = request("/bindings/" + restored_id + "/verify", method="POST",
                                                     revision=revision, key=selection["verify_key"], status=202)
            operation_id = verification.get("operation_id")
            if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", operation_id) or verified_revision != revision:
                raise ValueError("selected source verification was not acknowledged")
            operation, operation_revision = request("/operations/" + operation_id)
            if operation_revision != revision or operation.get("id") != operation_id:
                raise ValueError("selected source verification revision changed")
            if (operation.get("state") == "succeeded" and operation.get("coverage") == "complete" and
                    verification.get("status") == "succeeded" and verification.get("coverage") == "complete"):
                break
            if (attempt == 3 or operation.get("state") not in ("pending", "running", "failed") or
                    operation.get("coverage") == "denied"):
                raise ValueError("selected source verification did not complete")
            time.sleep(5)
    target = restored_id if stage == "restored" else selection["binding_id"]
    try:
        listing, current_revision = request("/bindings?limit=100")
    except ValueError as error:
        if stage == "revoked":
            try:
                read_policy_transition(binding, selection, "restored",
                                       {"profile_revision": revision, "desired": desired})
            except ValueError as recovery_error:
                raise ValueError("selected source readback may require operator restoration") from recovery_error
        raise ValueError("selected source binding readback failed") from error
    items = listing.get("items")
    matches = [item for item in items if isinstance(item, dict) and
               item.get("id") == target] if isinstance(items, list) else []
    if len(matches) != 1 or listing.get("next_cursor") is not None or (stage != "authorized" and current_revision != revision):
        if stage == "revoked":
            try:
                read_policy_transition(binding, selection, "restored",
                                       {"profile_revision": revision, "desired": desired})
            except ValueError as recovery_error:
                raise ValueError("selected source readback may require operator restoration") from recovery_error
        raise ValueError("selected source binding readback is incomplete")
    observation = {"binding": matches[0], "profile_revision": current_revision}
    if stage == "authorized":
        profile, profile_revision = request("")
        home = profile.get("delivery_home_repository")
        selected = matches[0].get("selection")
        native_id = selected.get("native_id") if isinstance(selected, dict) else None
        if (profile_revision != current_revision or profile.get("tenant_id") != binding.get("tenant_id") or
                profile.get("project_id") != binding["project_id"] or
                profile.get("product_id") != binding["product_id"] or
                "delivery_home_repository" not in profile or
                (isinstance(home, dict) and
                 isinstance(native_id, str) and native_id.isascii() and native_id.isdecimal() and
                 int(native_id) == home.get("repository_id")) or
                home is not None and not isinstance(home, dict)):
            raise ValueError("selected source is delivery-home or profile scope changed")
    if stage == "revoked":
        observation["unlink"] = unlink
        observation["desired"] = previous["binding"]["selection"]
    if stage == "restored":
        observation["created"] = created
        observation["verification"] = verification
        observation["operation"] = operation
    return observation


def _pair(binding, api, cli, *, cursor=None, limit=100):
    api_status, api_body = api(binding, cursor=cursor, limit=limit)
    cli_status, cli_body = cli(binding, cursor=cursor)
    if (api_status == 200 and cli_status == 0 and isinstance(cli_body, dict) and
            cli_body.get("status") == "ok" and cli_body.get("detail") == api_body):
        return {"api": api_body, "cli": {"status": "ok", "detail": cli_body["detail"]}}
    if (api_status in (401, 404, 409) and cli_status in (4, 5) and
            isinstance(cli_body, dict) and cli_body.get("detail") == {}):
        return {"api_status": api_status, "api": api_body,
                "cli_status": cli_status, "cli": cli_body}
    raise ValueError("independent API and CLI result readbacks differ")


def read_publication(source, operation, selection, read=infrastructure_source.s3_document):
    version_fields = {"pointer_version", "snapshot_version", "policy_version", "quality_version"}
    if (operation != "publication" or not isinstance(source, dict) or not isinstance(selection, dict) or
            set(selection) != {"source_revision", "dataset_version"} or
            source.get("source_revision") != selection["source_revision"] or
            not isinstance(source.get("versions"), dict) or
            not isinstance(source["versions"].get(selection["dataset_version"]), dict) or
            set(source["versions"][selection["dataset_version"]]) != version_fields):
        raise ValueError("selected publication source and versions are incomplete")
    selected = {**source, **source["versions"][selection["dataset_version"]],
                "dataset_version": selection["dataset_version"]}
    documents = infrastructure_source.lineage(selected, read=read, include_documents=True)
    return {"selection": selection, **{key: documents[key] for key in ("snapshot", "quality", "pointer")}}


def observe_projection(manifest, row, config, source=read_publication,
                       api=api_read, cli=cli_read):
    pins = verify_campaign._pilot_pins(manifest)
    criterion_id = row.get("criterion_id") if isinstance(row, dict) else None
    if (criterion_id not in ("S06-AC-01", "S06-AC-02", "S06-AC-03") or
            not isinstance(config, dict) or config.get("source_revision") != pins["source_revision"] or
            not isinstance(config.get("tenant_id"), str) or not config["tenant_id"] or
            not isinstance(config.get("publication_source"), dict) or
            not isinstance(config.get("selected"), dict)):
        raise ValueError("protected result projection selection is incomplete")

    def selected(binding):
        if (config["publication_source"].get("tenant_id") != config["tenant_id"] or
                config["publication_source"].get("project_id") != binding.get("project_id")):
            raise ValueError("selected tenant, project or product differs from publication source")
        choice = {"source_revision": pins["source_revision"], "dataset_version": binding.get("dataset_version")}
        if not isinstance(choice["dataset_version"], str) or not choice["dataset_version"]:
            raise ValueError("selected publication version is missing")
        publication = source(config["publication_source"], "publication", choice)
        if not isinstance(publication, dict) or set(publication) != {"selection", "snapshot", "quality", "pointer"} or publication.get("selection") != choice:
            raise ValueError("independent publication readback is incomplete")
        reading = _pair(binding, api, cli)
        if "api_status" in reading or publication["pointer"].get("dataset_version") != choice["dataset_version"]:
            raise ValueError("selected result has no matching published readback")
        result = reading["api"]
        if (not isinstance(result, dict) or result.get("project_id") != binding.get("project_id") or
                result.get("product_id") != binding.get("product_id") or
                result.get("dataset_version") != binding.get("dataset_version") or
                result.get("as_of") != binding.get("as_of") or
                not isinstance(result.get("contexts"), list) or not result["contexts"] or
                any(not isinstance(context, dict) or
                    not isinstance(context.get("subject_ref"), dict) or
                    not isinstance(context.get("product_refs"), list) or
                    any(not isinstance(reference, dict) or
                        reference.get("tenant_id") != config["tenant_id"] or
                        reference.get("project_id") != binding["project_id"]
                        for reference in [context["subject_ref"], *context["product_refs"]])
                    for context in result["contexts"])):
            raise ValueError("published result differs from selected tenant, project or product")
        return {key: publication[key] for key in ("snapshot", "quality", "pointer")} | reading

    current = selected(config["selected"])
    proof = {"source_revision": pins["source_revision"], "selected": current}
    if criterion_id == "S06-AC-02":
        if not isinstance(config.get("historical"), dict):
            raise ValueError("historical publication selection is missing")
        proof["historical"] = selected(config["historical"])
    if criterion_id == "S06-AC-03":
        if not isinstance(config.get("denied"), dict):
            raise ValueError("denied result selection is missing")
        denial = _pair(config["denied"], api, cli)
        if "api_status" not in denial:
            raise ValueError("denied result was readable")
        proof["denial"] = {**denial, "pointer": current["pointer"]}
    return {**pins, "criterion_id": criterion_id, "scenario_id": row["scenario_id"],
            "evidence_ref": row["scenario_reference"], "observer": "independent-result-projection-source",
            "outcome": served_result_source.projection_outcome(proof, criterion_id, pins["source_revision"]),
            "observations": {"result_projection": proof}}


def observe_policy(manifest, row, config, api=api_read, cli=cli_read,
                   transition=read_policy_transition):
    pins = verify_campaign._pilot_pins(manifest)
    criterion_id = row.get("criterion_id") if isinstance(row, dict) else None
    if (criterion_id not in ("S13-AC-01", "S13-AC-02", "S13-AC-03") or
            not isinstance(config, dict) or config.get("source_revision") != pins["source_revision"] or
            not isinstance(config.get("authorized"), dict) or not isinstance(config.get("restored"), dict)):
        raise ValueError("protected current source policy selection is incomplete")
    original = config["authorized"]
    if (not isinstance(original.get("tenant_id"), str) or not original["tenant_id"] or
            not isinstance(original.get("cell_id"), str) or not original["cell_id"]):
        raise ValueError("protected policy reader has no tenant or cell scope")

    def qualified_result(result):
        return (isinstance(result, dict) and result.get("project_id") == original["project_id"] and
                result.get("product_id") == original["product_id"] and
                isinstance(result.get("contexts"), list) and bool(result["contexts"]) and
                all(isinstance(context, dict) and
                    isinstance(context.get("subject_ref"), dict) and
                    context["subject_ref"].get("tenant_id") == original["tenant_id"] and
                    context["subject_ref"].get("project_id") == original["project_id"]
                    for context in result["contexts"]))

    def observe(stage, *, cursor=None, limit=100):
        binding = config.get(stage)
        if not isinstance(binding, dict) or any(binding.get(key) != original[key]
                                                    for key in ("tenant_id", "cell_id", "product_id", "as_of") if key in original):
            raise ValueError("current source policy reader differs from selected scope")
        if stage != "foreign_project" and binding.get("project_id") != original.get("project_id"):
            raise ValueError("current source policy reader differs from selected project")
        if stage == "foreign_project" and binding.get("project_id") == original.get("project_id"):
            raise ValueError("foreign project source is not foreign")
        reading = _pair(binding, api, cli, cursor=cursor, limit=limit)
        if "api_status" not in reading and not qualified_result(reading["api"]):
            raise ValueError("current source policy result escapes selected scope")
        return reading

    authorized = observe("authorized")
    if "api_status" in authorized:
        raise ValueError("selected current source is not readable")
    proof = {"source_revision": pins["source_revision"], "authorized": authorized["api"]}
    if criterion_id == "S13-AC-01":
        proof["refused"] = {stage: observe(stage) for stage in ("source", "evidence", "private")}
        restored = observe("restored")
        if "api_status" in restored:
            raise ValueError("restored source remains unreadable")
        proof["restored"] = restored["api"]
    elif criterion_id == "S13-AC-02":
        selection = config.get("revocation")
        if (not isinstance(selection, dict) or
                any(not isinstance(selection.get(key), str) or not selection[key]
                    for key in ("binding_id", "source_connection_id", "unlink_key", "create_key", "verify_key")) or
                any(not isinstance(config.get(stage), dict) or
                    any(config[stage].get(field) != original.get(field) for field in
                        ("url", "authorization", "allowed_hosts", "cli_home", "tenant_id", "cell_id",
                         "project_id", "product_id", "as_of"))
                    for stage in ("revoked", "revoked_cursor", "restored"))):
            raise ValueError("revoked source reader or selected operation differs from original identity")
        sources = {context["subject_ref"].get("source_connection_id")
                   for context in authorized["api"]["contexts"]}
        if selection["source_connection_id"] not in sources:
            raise ValueError("revoked source does not match selected result dependency")
        first_status, first_page = api(original, limit=1)
        if (first_status != 200 or not qualified_result(first_page) or
                not isinstance(first_page.get("next_cursor"), str) or not first_page["next_cursor"]):
            raise ValueError("authorized first page has no selected cursor")
        cursor = first_page["next_cursor"]
        before = transition(original, selection, "authorized")
        initial = before.get("binding") if isinstance(before, dict) else None
        if (not isinstance(initial, dict) or initial.get("id") != selection["binding_id"] or
                initial.get("project_id") != original["project_id"] or
                initial.get("status") != "healthy" or
                not isinstance(initial.get("selection"), dict) or
                not isinstance(initial["selection"].get("connection_ref"), dict) or
                initial["selection"]["connection_ref"].get("id") != selection["source_connection_id"]):
            raise ValueError("selected source binding is not a healthy result dependency")
        denied_state = transition(original, selection, "revoked", before)
        try:
            revoked = observe("revoked")
            cursor_binding = config.get("revoked_cursor")
            if not isinstance(cursor_binding, dict) or any(cursor_binding.get(key) != original[key]
                                                           for key in ("tenant_id", "cell_id", "project_id", "product_id", "as_of")):
                raise ValueError("revoked cursor differs from selected scope")
            cursor_status, cursor_body = api(cursor_binding, cursor=cursor, limit=1)
        finally:
            restored_state = transition(original, selection, "restored", denied_state)
        restored_binding = config["restored"]
        if any(restored_binding.get(key) != original.get(key)
               for key in ("tenant_id", "cell_id", "project_id", "product_id", "as_of")):
            raise ValueError("restored cursor differs from selected scope")
        restored_status, restored_page = api(restored_binding, cursor=cursor, limit=1)
        if restored_status != 200 or not qualified_result(restored_page):
            raise ValueError("restored source cursor is unreadable")
        proof.update(cursor=cursor, first_page=first_page, revoked=revoked,
                     revoked_cursor={"api_status": cursor_status, "api": cursor_body},
                     restored=restored_page,
                     source_transition={"selection": {"tenant_id": original["tenant_id"],
                                                      "project_id": original["project_id"],
                                                      "product_id": original["product_id"],
                                                      "cell_id": original["cell_id"],
                                                      **selection},
                                        "before": before, "revoked": denied_state,
                                        "restored": restored_state})
    else:
        foreign_binding = config.get("foreign_tenant")
        if (not isinstance(foreign_binding, dict) or
                not isinstance(foreign_binding.get("tenant_id"), str) or
                not foreign_binding["tenant_id"] or
                foreign_binding["tenant_id"] == original["tenant_id"] or
                foreign_binding.get("authorization") == original.get("authorization") or
                any(foreign_binding.get(field) != original.get(field) for field in
                    ("url", "allowed_hosts", "cli_home", "cell_id", "project_id", "product_id", "as_of"))):
            raise ValueError("foreign tenant reader lacks a separate identity in the selected scope")
        foreign_status, foreign_body = api(foreign_binding)
        proof["refused"] = {"foreign_project": observe("foreign_project"),
                            "foreign_tenant": {"api_status": foreign_status, "api": foreign_body,
                                               "tenant_id": foreign_binding["tenant_id"]},
                            "stale_policy": observe("stale_policy"),
                            "revoked_cell": observe("revoked_cell")}
        restored = observe("restored")
        if "api_status" in restored:
            raise ValueError("restored cell remains unreadable")
        proof["restored"] = restored["api"]
    return {**pins, "criterion_id": criterion_id, "scenario_id": row["scenario_id"],
            "evidence_ref": row["scenario_reference"], "observer": "independent-current-policy-source",
            "outcome": served_result_source.policy_outcome(proof, criterion_id, pins["source_revision"]),
            "observations": {"current_policy": proof}}
