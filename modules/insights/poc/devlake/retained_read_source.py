"""Observe retained results against authenticated, current native Profile access."""

import base64
import hashlib
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, build_opener

import native_source
import served_result_source
import workload_cleanup
from provider_profile_source import NoRedirect

KEY = "retained_reads"
STAGE = "retained-reads-before-cleanup"
FIELD = "retained_reads_baseline_sha256"
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,255}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SCOPE = "retained-result-project-policy"


def digest(value):
    return hashlib.sha256(workload_cleanup._bytes(value)).hexdigest()


def selection(config):
    if (not isinstance(config, dict) or set(config) not in (
            {"served", "control", "probe"}, {"served", "control", "probe", "preserve_bindings"}) or
            "preserve_bindings" in config and config["preserve_bindings"] is not True or
            not isinstance(config["served"], dict) or
            set(config["served"]) != {"source_revision", "gateway", "bindings"}):
        raise ValueError("retained reads require pinned results and two authenticated users")
    gateway = config["served"]["gateway"]
    fields = {"url", "allowed_hosts", "tenant_id", "project_id", "product_id", "dataset_version", "as_of"}
    if (not isinstance(gateway, dict) or set(gateway) != fields or
            any(not isinstance(gateway[field], str) or not gateway[field] for field in fields - {"allowed_hosts"}) or
            any(not IDENTIFIER.fullmatch(gateway[field]) for field in ("tenant_id", "project_id", "product_id")) or
            not isinstance(gateway["allowed_hosts"], list) or not 1 <= len(gateway["allowed_hosts"]) <= 10 or
            any(not isinstance(host, str) or not host for host in gateway["allowed_hosts"])):
        raise ValueError("retained reads require a pinned native result scope")
    parsed = urlsplit(gateway["url"])
    route = f"/engineering-insights/v1/projects/{gateway['project_id']}/results"
    if (parsed.scheme != "https" or parsed.hostname not in gateway["allowed_hosts"] or
            parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment or
            parsed.path not in (route, "/api" + route) or
            parse_qs(parsed.query, keep_blank_values=True) != {
                "view": ["business_context"], "product_id": [gateway["product_id"]],
                "as_of": [gateway["as_of"]], "limit": ["100"]}):
        raise ValueError("retained reads require the exact native results URL")
    for name in ("control", "probe"):
        actor = config[name]
        if (not isinstance(actor, dict) or set(actor) != {"user_id", "authorization"} or
                not isinstance(actor["user_id"], str) or not IDENTIFIER.fullmatch(actor["user_id"]) or
                not isinstance(actor["authorization"], str) or not actor["authorization"].startswith("Bearer ") or
                not actor["authorization"][7:]):
            raise ValueError("retained reads require exact native user identities")
    if config["control"]["user_id"] == config["probe"]["user_id"]:
        raise ValueError("retained control and policy probe must be distinct users")
    prefix = "/api" if parsed.path.startswith("/api/") else ""
    base = "https://" + parsed.netloc + prefix
    return base + "/auth/me", base + f"/v1/products/{gateway['product_id']}/projects/{gateway['project_id']}"


def request(url, authorization, hosts):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.port not in (None, 443) or
            parsed.username or parsed.password or parsed.fragment or not authorization.startswith("Bearer ")):
        raise ValueError("retained read requires approved HTTPS and bearer access")
    try:
        try:
            response = build_opener(NoRedirect()).open(
                Request(url, headers={"Authorization": authorization, "Accept": "application/json"}), timeout=30)
        except HTTPError as error:
            response = error
        with response:
            if response.status not in (200, 404):
                raise ValueError("retained read source is unavailable")
            raw = response.read(native_source.MAX_RESPONSE + 1)
            status = response.status
    except (URLError, TimeoutError, OSError) as error:
        raise ValueError("retained read source is unavailable") from error
    if len(raw) > native_source.MAX_RESPONSE:
        raise ValueError("retained read source exceeds the response bound")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("retained read source returned invalid JSON") from error
    if not isinstance(document, dict):
        raise ValueError("retained read source must return an object")
    return status, document


def authenticated(config, name, read):
    identity_url, _ = selection(config)
    actor, gateway = config[name], config["served"]["gateway"]
    status, identity = read(identity_url, actor["authorization"], gateway["allowed_hosts"])
    if status != 200 or identity.get("user_id") != actor["user_id"] or identity.get("org_id") != gateway["tenant_id"]:
        raise ValueError("retained read native identity differs from the selected user or tenant")


def profile(config, name, read):
    _, profile_url = selection(config)
    gateway = config["served"]["gateway"]
    status, document = read(profile_url, config[name]["authorization"], gateway["allowed_hosts"])
    if status == 404 and document == {"detail": {"code": "not_found"}}:
        return status, digest(document)
    if (status != 200 or any(document.get(field) != gateway[field] for field in ("tenant_id", "product_id", "project_id")) or
            type(document.get("revision")) is not int or document["revision"] < 1 or
            not isinstance(document.get("configuration"), dict) or not isinstance(document.get("provenance"), list)):
        raise ValueError("retained native Profile access readback is unavailable or foreign")
    return status, digest({field: document[field] for field in ("configuration", "provenance", "revision")})


def served(config, name, frozen, read):
    def successful(url, authorization, hosts):
        status, document = read(url, authorization, hosts)
        if status != 200:
            raise ValueError("retained result is unavailable")
        return document, digest(document)

    selected = config["served"]
    measured = served_result_source.collect(
        {**selected, "gateway": {**selected["gateway"], "authorization": config[name]["authorization"]}},
        frozen, selected["source_revision"], read=successful)
    if {entry["update_id"] for entry in measured["reads"]} != set(selected["bindings"]):
        raise ValueError("retained result lacks the selected frozen references")
    return measured["response_sha256"]


def bindings(config, read, *, baseline=False):
    _, profile_url = selection(config)
    gateway, actor = config["served"]["gateway"], config["control"]

    def inventory():
        entries, cursor = [], None
        while True:
            url = profile_url + "/bindings" + ("?cursor=" + quote(cursor, safe="") if cursor else "")
            status, document = read(url, actor["authorization"], gateway["allowed_hosts"])
            if status != 200 or not isinstance(document, dict) or set(document) != {"items", "next_cursor"}:
                raise ValueError("retained binding inventory is unavailable")
            page, following = document["items"], document["next_cursor"]
            if not isinstance(page, list) or len(page) > 50 or len(entries) + len(page) > 500:
                raise ValueError("retained binding inventory exceeds its bounded population")
            identifiers = []
            for entry in page:
                if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or
                        not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", entry["id"]) or
                        entry.get("project_id") != gateway["project_id"] or
                        any(type(entry.get(field)) is not int or entry[field] < 1 for field in ("generation", "revision")) or
                        entry.get("status") not in ("unverified", "healthy", "degraded", "restricted", "unlinked")):
                    raise ValueError("retained binding identity or state differs from the native Project")
                accessible = entry["status"] not in ("restricted", "unlinked")
                desired = entry.get("selection")
                if accessible:
                    connection = desired.get("connection_ref") if isinstance(desired, dict) else None
                    if (not isinstance(desired, dict) or
                            any(not isinstance(desired.get(field), str) or not desired[field]
                                for field in ("kind", "provider", "namespace", "native_id")) or
                            not isinstance(connection, dict) or set(connection) != {"kind", "id"} or
                            connection["kind"] not in ("github_installation", "credential") or
                            not isinstance(connection["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", connection["id"])):
                        raise ValueError("retained binding lacks a native source and connection selection")
                elif desired is not None:
                    raise ValueError("retained restricted binding exposes a source selection")
                identifiers.append(entry["id"])
                entries.append({"id_sha256": digest(entry["id"]), "generation": entry["generation"],
                                "revision": entry["revision"], "status": "accessible" if accessible else entry["status"],
                                "selection_sha256": digest(desired)})
            if (identifiers != sorted(set(identifiers)) or cursor is not None and identifiers and identifiers[0] <= cursor or
                    following is not None and (not isinstance(following, str) or len(page) != 50 or
                                               following != identifiers[-1] or len(entries) == 500)):
                raise ValueError("retained binding cursor or ordered population is incomplete")
            if following is None:
                break
            cursor = following
        return entries

    observed = inventory()
    if inventory() != observed:
        raise ValueError("retained binding inventory changed during independent readback")
    if baseline and not any(entry["status"] == "accessible" for entry in observed):
        raise ValueError("retained binding baseline has no accessible shared source")
    return digest(observed)


def context(config, store, record):
    import operating_batch_source

    selected = config[KEY]
    selection(selected)
    campaign_id, revision = config["campaign_id"], config["source_revision"]
    binding, terminal = record.get("campaign"), record.get("finalization_requested")
    if (not isinstance(binding, dict) or binding.get("campaign_id") != campaign_id or
            binding.get("source_revision") != revision or not isinstance(terminal, dict) or
            selected["served"]["source_revision"] != revision):
        raise ValueError("retained reads require the sealed terminal campaign")
    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    initial = store.verify_chain(campaign_id, revision, -1)
    raw = store._read(campaign_id, revision, "initial")
    if hashlib.sha256(raw).hexdigest() != initial:
        raise ValueError("retained read campaign snapshot differs")
    try:
        snapshot = json.loads(raw)
        frozen = json.loads(base64.b64decode(snapshot["files"]["frozen.json"], validate=True))
        if snapshot["campaign_id"] != campaign_id or snapshot["revision"] != revision:
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("retained reads require the sealed frozen result references") from error
    expected = {"campaign": binding, "initial_sha256": initial,
                "request_sha256": digest({field: terminal[field] for field in ("at", "reason")}),
                "selection_sha256": operating_batch_source._selection_digest(selected)}
    if selected.get("preserve_bindings"):
        expected["preserve_bindings"] = True
    return expected, frozen


def baseline_read(selected, frozen, read):
    observations = []
    for name in ("control", "probe"):
        authenticated(selected, name, read)
        status, profile_digest = profile(selected, name, read)
        if status != 200:
            raise ValueError("retained read baseline requires prior native access")
        observations.append({"profile_sha256": profile_digest, "result_sha256": served(selected, name, frozen, read)})
    if observations[0] != observations[1]:
        raise ValueError("retained read baseline users did not observe the same data")
    if selected.get("preserve_bindings"):
        observations[0]["bindings_sha256"] = bindings(selected, read, baseline=True)
        authenticated(selected, "control", read)
    return observations[0]


def validate_baseline(baseline, expected):
    if (not isinstance(baseline, dict) or set(baseline) != {"identity", "status", "measurement"} or
            baseline["identity"] != expected or baseline["status"] not in ("observed", "unavailable") or
            (baseline["status"] == "unavailable" and baseline["measurement"] is not None)):
        raise ValueError("retained read baseline differs from the sealed cleanup")
    measured = baseline["measurement"]
    fields = {"profile_sha256", "result_sha256"}
    if expected.get("preserve_bindings"):
        fields.add("bindings_sha256")
    if baseline["status"] == "observed" and (
            not isinstance(measured, dict) or set(measured) != fields or
            any(not isinstance(value, str) or not DIGEST.fullmatch(value) for value in measured.values())):
        raise ValueError("retained read baseline lacks native observations")


def before_cleanup(config, store, record, read=None):
    if KEY not in config:
        return
    expected, frozen = context(config, store, record)
    campaign_id, revision = config["campaign_id"], config["source_revision"]
    baseline = workload_cleanup._read(store, campaign_id, revision, STAGE)
    if baseline is not None:
        validate_baseline(baseline, expected)
        return digest(baseline)
    started = workload_cleanup._read(store, campaign_id, revision, STAGE + "-started")
    measured = None
    if started is None:
        workload_cleanup._save(store, campaign_id, revision, STAGE + "-started", expected)
        if not record.get("finalization_complete") and not record.get("optional_cleanup") and not any(
                artifact.get("cleanup") or artifact.get("receipt") for artifact in record["artifacts"].values()):
            try:
                measured = baseline_read(config[KEY], frozen, read or request)
            except (ValueError, OSError):
                measured = None
    elif started != expected:
        raise ValueError("retained read observation started for a different cleanup")
    baseline = {"identity": expected, "status": "observed" if measured else "unavailable", "measurement": measured}
    workload_cleanup._save(store, campaign_id, revision, STAGE, baseline)
    return digest(baseline)


def after_cleanup(selected, frozen, baseline, read):
    for name in ("control", "probe"):
        authenticated(selected, name, read)
    control_status, control_profile = profile(selected, "control", read)
    if control_status != 200:
        raise ValueError("retained read control no longer has native access")
    control = {"profile_sha256": control_profile}
    if selected.get("preserve_bindings"):
        control["bindings_sha256"] = bindings(selected, read)
        authenticated(selected, "control", read)
        if control["bindings_sha256"] != baseline["bindings_sha256"]:
            return "changed", digest(control)
    control["result_sha256"] = served(selected, "control", frozen, read)
    if control != baseline:
        return "changed", digest(control)
    before = profile(selected, "probe", read)
    gateway = selected["served"]["gateway"]
    result_status, result = read(gateway["url"], selected["probe"]["authorization"], gateway["allowed_hosts"])
    if result_status == 200:
        if served(selected, "probe", frozen, read) != digest(result):
            raise ValueError("retained result changed during policy readback")
    elif result_status != 404 or result != {"error": {"code": "not_found", "message": "Result unavailable"}}:
        raise ValueError("retained result denial is not the native policy response")
    if profile(selected, "probe", read) != before or profile(selected, "control", read) != (200, control_profile) or (
            served(selected, "control", frozen, read) != control["result_sha256"]):
        raise ValueError("retained native scope or data changed during observation")
    if selected.get("preserve_bindings"):
        current_bindings = bindings(selected, read)
        authenticated(selected, "control", read)
        if current_bindings != control["bindings_sha256"]:
            return "changed", digest({**control, "bindings_sha256": current_bindings})
    authenticated(selected, "probe", read)
    status = ("verified" if result_status == 404 else "violation") if before[0] == 404 else (
        "not-exercised" if result_status == 200 else "unavailable")
    return status, digest({"control": control, "profile": before, "result_status": result_status, "result_sha256": digest(result)})


def observe(config, store, record, read=None):
    expected, frozen = context(config, store, record)
    if not record.get("finalization_complete"):
        raise ValueError("retained reads require completed cleanup")
    baseline = workload_cleanup._read(store, config["campaign_id"], config["source_revision"], STAGE)
    if baseline is None or record.get(FIELD) != digest(baseline):
        raise ValueError("retained read baseline differs from protected ledger readback")
    validate_baseline(baseline, expected)
    result = {"scope": SCOPE, "selection_sha256": expected["selection_sha256"], "baseline_sha256": digest(baseline),
              "status": "unavailable", "readback_sha256": None}
    if baseline["status"] == "observed":
        try:
            result["status"], result["readback_sha256"] = after_cleanup(config[KEY], frozen, baseline["measurement"], read or request)
        except (ValueError, OSError):
            pass
    return result


def cleanup_outcome(cleanup):
    proof = cleanup.get(KEY)
    if proof is None:
        return "not-run"
    if (not isinstance(proof, dict) or set(proof) != {"scope", "selection_sha256", "baseline_sha256", "status", "readback_sha256"} or
            proof["scope"] != SCOPE or proof["status"] not in ("verified", "violation", "changed", "not-exercised", "unavailable") or
            any(not isinstance(proof[key], str) or not DIGEST.fullmatch(proof[key]) for key in ("selection_sha256", "baseline_sha256")) or
            not (proof["readback_sha256"] is None and proof["status"] == "unavailable" or
                 isinstance(proof["readback_sha256"], str) and DIGEST.fullmatch(proof["readback_sha256"]))):
        raise ValueError("retained read measurement is invalid")
    return "fail" if proof["status"] in ("violation", "changed") else "not-run"
