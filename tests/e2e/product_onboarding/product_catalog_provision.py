"""Create catalog membership fixtures through owned, replayable API requests."""

from copy import deepcopy
from urllib.parse import quote

from tests.e2e.new_ui.product_fixture_ports import checked_json
from tests.e2e.product_onboarding.product_catalog_fixture import (
    begin_membership_fixture, pinned_membership_scenario, publish_membership_fixture,
    record_membership_baseline, record_membership_receipts,
)


def native_ref(binding, product, source, kind, record_id, revision):
    return {"tenant_id": binding["tenant_id"], "project_id": product["project_id"],
            "source_connection_id": source, "record_type": kind,
            "record_id": record_id, "record_revision": str(revision)}


def prepare_membership(provider, product, *, clock, requirements_revision, fixture_path):
    """Retain write intents before dispatch; retries reuse the original keys."""
    state = provider.state
    owned = [case.get("manifest") for case in state.document.get("cases", {}).values()
             if isinstance(case.get("manifest"), dict)
             and all(case["manifest"].get(key) == product.get(key) for key in ("product_id", "project_id"))]
    if len(owned) != 1 or any(owned[0].get(key) != state.binding[key] for key in ("run_id", "tenant_id", "actor_id")):
        raise ValueError("Catalog provisioning requires an existing durably owned Product")
    plan = pinned_membership_scenario(state.binding["source_revision"], requirements_revision, provider.run_id, clock)
    begin_membership_fixture(state, plan, product)
    headers = provider.headers(provider.owner)
    path = ("/api/v1/products/" + quote(product["product_id"], safe="")
            + "/projects/" + quote(product["project_id"], safe=""))
    profile = checked_json(provider.request.get(provider.base_url + path, headers=headers, timeout=30_000))
    baseline = {"product_id": profile["product_id"], "project_id": profile["project_id"],
                **{key: profile["product"][key] for key in ("name", "purpose", "intended_users")}}
    record_membership_baseline(state, baseline)
    for index in range(2):
        entry = state.document["catalog"]["portfolios"][index]
        if "receipts" in entry:
            continue
        catalog = deepcopy(state.document["catalog"])
        entry = catalog["portfolios"][index]
        if "provision" not in entry:
            entry["provision"] = {
                "portfolio": {"name": entry["name"], "lifecycle_status": "active",
                              "owner_ref": {"kind": "user", "id": state.binding["actor_id"]}},
                "product_ref": native_ref(state.binding, product, "adp.profile", "product", product["product_id"], profile["revision"]),
            }
            state.save({**state.document, "catalog": catalog})
        intent = entry["provision"]
        portfolio = checked_json(provider.request.post(
            provider.base_url + "/api/v1/catalog/portfolios", data=intent["portfolio"],
            headers={**headers, "Idempotency-Key": entry["keys"]["create"]}, timeout=30_000), statuses=(201,))
        relationship = checked_json(provider.request.post(
            provider.base_url + "/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe="") + "/memberships",
            data={"portfolio_ref": native_ref(state.binding, product, "adp.catalog", "portfolio", portfolio["id"], portfolio["revision"]),
                  "product_ref": intent["product_ref"], "source_refs": [intent["product_ref"]], "valid_from": clock},
            headers={**headers, "Idempotency-Key": entry["keys"]["membership"]}, timeout=30_000), statuses=(201,))
        record_membership_receipts(state, entry["name"], portfolio, relationship)
    return publish_membership_fixture(state, fixture_path)
