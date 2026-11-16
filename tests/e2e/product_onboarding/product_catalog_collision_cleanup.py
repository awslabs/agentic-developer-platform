"""Prove a legacy second-pass key collision was rejected before compensating it."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from uuid import uuid4
from urllib.parse import quote, urlencode

from tests.e2e.new_ui.product_fixture_ports import checked_json
from tests.e2e.product_onboarding.product_catalog_provision import native_ref
from tests.e2e.product_onboarding.product_v02_record import private_json


def require(value):
    if not value:
        raise ValueError("Catalog collision cleanup requires original retired sibling proof")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def reconcile_primary_collision(suite):
    """Never replace a key, infer ownership from names, or turn rejection into success."""
    provider, state = suite.provider, suite.state
    catalog = state.document.get("catalog")
    if getattr(state, "namespace", None) != "pass-2-issue-8273" or not catalog:
        return set()
    entries = catalog["portfolios"]
    if len(entries) != 2 or "provision" not in entries[0] or "receipts" in entries[0]:
        return set()
    prior_key = state.key.removesuffix("-pass-2-issue-8273.json") + "-pass-1-issue-8273.json"
    prior, version = state.read(prior_key)
    if not prior:
        return set()
    previous = prior.get("catalog", {})
    siblings = previous.get("portfolios", [])
    if len(siblings) != 2 or entries[0]["keys"] != siblings[0].get("keys"):
        return set()
    require(prior.get("binding") == state.binding and version)
    require(previous.get("cleanup_pending") is False and prior.get("catalog_suite", {}).get("cleanup_pending") is False)
    require(prior.get("cases") and all(case.get("cleanup", {}).get("owned_absent") is True for case in prior["cases"].values()))
    for document, product in ((prior, previous["product"]), (state.document, catalog["product"])):
        require(any(all(case.get("manifest", {}).get(k) == product[k] for k in ("product_id", "project_id"))
                    for case in document.get("cases", {}).values()))
    require(previous["product"]["product_id"] != catalog["product"]["product_id"])
    require(previous["product"]["project_id"] != catalog["product"]["project_id"])
    require("provision" not in entries[1] and "receipts" not in entries[1])
    entry, sibling = entries[0], siblings[0]
    require(entry["provision"]["portfolio"] == sibling.get("provision", {}).get("portfolio"))
    portfolio = sibling.get("receipts", {}).get("portfolio")
    require(isinstance(portfolio, dict) and all(portfolio.get(key) for key in ("id", "revision", "change_id")))
    relationship = sibling.get("receipts", {}).get("relationship")
    require(isinstance(relationship, dict) and all(relationship.get(key) for key in ("id", "revision", "change_id")))
    prior_cleanup = previous.get("cleanup_observations", {}).get(sibling["name"], {})
    require(prior_cleanup.get("closed_revision") and prior_cleanup.get("current_memberships") == []
            and prior_cleanup.get("portfolio_status") == "retired")
    original = entry["provision"]
    require(original["product_ref"]["record_id"] == catalog["product"]["product_id"])
    require(original["product_ref"]["project_id"] == catalog["product"]["project_id"])
    path = "/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe="")
    payload = {"portfolio_ref": native_ref(state.binding, catalog["product"], "adp.catalog", "portfolio", portfolio["id"], portfolio["revision"]),
               "product_ref": original["product_ref"], "source_refs": [original["product_ref"]], "valid_from": catalog["plan"]["clock"]}
    labels = {"primary_create_" + entry["name"], "primary_link_" + entry["name"]}
    for label in labels:
        intent = state.document.get("catalog_writes", {}).get(label)
        if intent is None:
            continue
        create = label.startswith("primary_create_")
        require(intent["method"] == "post" and intent["headers"] == {} and intent["profile"] is None)
        require(intent["key"] == entry["keys"]["create" if create else "membership"])
        require(intent["path"] == ("/api/v1/catalog/portfolios" if create else path + "/memberships"))
        require(intent["payload"] == (original["portfolio"] if create else payload))
        require("receipt" not in intent or create and intent["receipt"] == portfolio)
    at = state.document["catalog_suite"]["cleanup_at"]
    observed = suite.journal.read(path)
    memberships = suite.journal.read(path + "/memberships?" + urlencode({"effective_at": at}))
    require(observed.get("id") == portfolio["id"] and observed.get("data", {}).get("lifecycle_status") == "retired")
    require(observed.get("revision") == previous["cleanup_observations"][sibling["name"]]["retired_revision"])
    require(memberships.get("items") == [] and not memberships.get("next_cursor"))
    proof = {"contract": "catalog-rejected-sibling-collision/v1", "sibling_key": prior_key, "sibling_version": version,
             "sibling_sha256": digest(prior), "original_intent_sha256": digest(catalog["portfolios"]),
             "request_sha256": digest(payload), "portfolio": portfolio, "observed_portfolio": observed,
             "observed_memberships": memberships, "rejected_labels": sorted(labels), "acceptance_complete": False}
    existing = state.document.get("catalog_rejected_setup")
    if existing is not None:
        require(existing == {**proof, "rejection": {"status": 409, "body": {"code": "conflict", "message": "conflict"}}})
        return labels
    headers = provider.headers(provider.owner)
    # Replays use original keys and payloads. Only the existing receipt is read;
    # an unexpected response stops recovery before any ownership claim is made.
    receipt = checked_json(provider.request.post(provider.base_url + "/api/v1/catalog/portfolios", data=original["portfolio"],
        headers={**headers, "Idempotency-Key": entry["keys"]["create"]}, timeout=30_000), statuses=(201,))
    require(receipt == portfolio)
    response = provider.request.post(provider.base_url + path + "/memberships", data=payload,
        headers={**headers, "Idempotency-Key": entry["keys"]["membership"]}, timeout=30_000)
    try:
        body = response.json()
    except ValueError:
        body = None
    rejection = {"status": response.status, "body": body}
    # Keep the actual wire response even when recovery stops. This is diagnostic
    # evidence, never a cleanup or acceptance receipt.
    directory = Path("test-results")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    private_json(directory / ("product-catalog-collision-" + uuid4().hex + ".json"), {
        "contract": "catalog-collision-response/v1", "run_id": state.binding["run_id"],
        "suite_id": state.namespace, "source_revision": state.binding["source_revision"],
        "request_sha256": digest(payload), "response": rejection, "acceptance_complete": False,
    })
    require(rejection == {"status": 409, "body": {"code": "conflict", "message": "conflict"}})
    proof["rejection"] = rejection
    value = deepcopy(state.document)
    value["catalog_rejected_setup"] = proof
    value["catalog"].update(cleanup_pending=False, partial_setup_rejected=True)
    state.save(value)
    return labels
