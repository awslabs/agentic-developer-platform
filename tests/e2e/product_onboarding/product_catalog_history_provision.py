"""Produce dated catalog history from real API receipts and server timestamps."""

from copy import deepcopy
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from tests.e2e.product_onboarding.product_catalog_history import (
    begin_history_fixture, pinned_history_scenario, record_history_expectations, utc_instant,
)
from tests.e2e.product_onboarding.product_catalog_journal import CatalogJournal, product_path
from tests.e2e.product_onboarding.product_catalog_provision import native_ref


def prepare_history(provider, products, works, actors, *, valid_from, switch, requirements_revision,
                    journal=None, now=lambda: datetime.now(timezone.utc)):
    """The caller owns both Products and holds catalog edit permission during setup."""
    state = provider.state
    journal = journal or CatalogJournal(provider)
    if len(products) != 2 or len(works) != 2:
        raise ValueError("Catalog history needs two owned Product/native work pairs")
    for product, work in zip(products, works):
        matches = [case.get("manifest", {}) for case in state.document["cases"].values()
                   if (case.get("manifest") or {}).get("product_id") == product["product_id"]]
        if (len(matches) != 1 or any(matches[0].get(key) != value for key, value in
                (("project_id", product["project_id"]), ("actor_id", state.binding["actor_id"]),
                 ("tenant_id", state.binding["tenant_id"]), ("run_id", provider.run_id)))
                or work["project_id"] != product["project_id"]):
            raise ValueError("Catalog history differs from durable Product ownership")
    intent = {"products": deepcopy(products), "works": deepcopy(works), "actors": deepcopy(actors),
              "valid_from": valid_from, "switch": switch, "requirements_revision": requirements_revision}
    previous = state.document.get("catalog_history_provision")
    if previous is not None and previous["intent"] != intent:
        raise ValueError("Catalog history cannot change its original input")
    if previous is None:
        state.save({**state.document, "catalog_history_provision": {"intent": intent, "cleanup_pending": True}})
    elif state.document.get("catalog_history", {}).get("expected"):
        return deepcopy(state.document["catalog_history"])
    principal = {"kind": "user", "id": state.binding["actor_id"]}
    initiative = journal.write("history_initiative", "post", "/api/v1/catalog/initiatives",
                               {"name": "Shared outcome " + provider.run_id, "status": "planned", "owner_ref": principal})
    portfolio = journal.write("history_portfolio", "post", "/api/v1/catalog/portfolios",
                              {"name": "Dated membership " + provider.run_id, "lifecycle_status": "active", "owner_ref": principal})
    membership_path = "/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe="") + "/memberships"
    profiles = [journal.read(product_path(product)) for product in products]
    first_ref = native_ref(state.binding, products[0], "adp.profile", "product", products[0]["product_id"], profiles[0]["revision"])
    membership = journal.write("history_membership", "post", membership_path,
        {"portfolio_ref": native_ref(state.binding, products[0], "adp.catalog", "portfolio", portfolio["id"], portfolio["revision"]),
         "product_ref": first_ref, "source_refs": [first_ref], "valid_from": valid_from})
    initial = []
    for index, (product, profile, work) in enumerate(zip(products, profiles, works)):
        payload = {"initiative_ref": native_ref(state.binding, product, "adp.catalog", "initiative", initiative["id"], initiative["revision"]),
                   "product_ref": native_ref(state.binding, product, "adp.profile", "product", product["product_id"], profile["revision"]),
                   "objective": f"Scope {index} outcome", "owner_ref": principal, "valid_from": valid_from,
                   "work_links": [{"work_ref": native_ref(state.binding, product, work["connection_id"], "story", work["node_id"], work["updated_at"]),
                                   "valid_from": valid_from}]}
        path = "/api/v1/catalog/projects/" + quote(product["project_id"], safe="") + "/contributions"
        receipt = journal.write(f"history_contribution_{index}", "post", path, payload)
        initial.append((receipt, payload, path))
    # Snapshot the server's latest initial decision time before issuing corrections.
    saved = deepcopy(state.document["catalog_history_provision"])
    if "before_correction" not in saved:
        recorded = [journal.read(path + "/" + quote(receipt["id"], safe=""))["recorded_at"]
                    for receipt, _, path in initial]
        rows = journal.read(membership_path + "?" + urlencode({"effective_at": valid_from}))["items"]
        if len(rows) != 1 or rows[0]["relationship_id"] != membership["id"]:
            raise ValueError("Initial dated membership has no unique independent readback")
        recorded.append(rows[0]["recorded_at"])
        saved["before_correction"] = max(recorded, key=utc_instant)
        state.save({**state.document, "catalog_history_provision": saved})
    before = saved["before_correction"]
    if not utc_instant(valid_from) < utc_instant(switch) < utc_instant(before):
        raise ValueError("Effective catalog dates must precede actual recorded decisions")
    journal.write("history_membership_close", "patch", membership_path + "/" + quote(membership["id"], safe=""),
                  {"valid_to": switch}, revision=membership["revision"])
    first, payload, path = initial[0]
    revised = {**payload, "objective": "Revised scope 0 outcome", "work_links": [
        {**payload["work_links"][0], "valid_to": switch},
        {**payload["work_links"][0], "valid_from": switch},
    ]}
    changed = journal.write("history_contribution_revised", "patch", path + "/" + quote(first["id"], safe=""),
                            revised, revision=first["revision"])
    observed = journal.read(path + "/" + quote(first["id"], safe=""))
    if (observed["id"], observed["revision"]) != (changed["id"], changed["revision"]):
        raise ValueError("Correction readback differs from original owned receipt")
    saved = deepcopy(state.document["catalog_history_provision"])
    if "timeline" not in saved:
        saved["timeline"] = {"valid_from": valid_from, "switch": switch, "before_correction": before,
                             "after_correction": observed["recorded_at"], "clock": now().isoformat().replace("+00:00", "Z")}
        state.save({**state.document, "catalog_history_provision": saved})
    timeline = saved["timeline"]
    selected = [{**{key: product[key] for key in ("product_id", "project_id")}, "work_id": work["node_id"]}
                for product, work in zip(products, works)]
    plan = pinned_history_scenario(state.binding["source_revision"], requirements_revision, provider.run_id, actors, selected, timeline)
    begin_history_fixture(state, plan)
    contributions = {}
    for index, (product, work, (receipt, body, _)) in enumerate(zip(products, works, initial)):
        original = {"revision": receipt["revision"], "objective": body["objective"], "work_ids": [work["node_id"]]}
        after = ({**original, "revision": changed["revision"], "objective": revised["objective"]} if index == 0 else dict(original))
        contributions[product["project_id"]] = {"id": receipt["id"], "product_id": product["product_id"], "before": original, "after": after}
    record_history_expectations(state, {"initiative_id": initiative["id"], "contributions": contributions,
        "membership": {"portfolio_id": portfolio["id"], "relationship_id": membership["id"],
                       "revision": membership["revision"], "valid_from": valid_from}})
    return deepcopy(state.document["catalog_history"])
