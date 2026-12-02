"""Compensate only this catalog suite's persisted API operations, in reverse order."""

from copy import deepcopy
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from tests.e2e.new_ui.product_fixture_ports import Membership
from tests.e2e.new_ui.product_scope_actors import restore_scope_owner_role
from tests.e2e.product_onboarding.product_catalog_actor import _membership, restore_catalog_role, restore_private_team, restore_team
from tests.e2e.product_onboarding.product_catalog_fixture import record_membership_cleanup, record_membership_receipts
from tests.e2e.product_onboarding.product_catalog_journal import product_path


def cleanup(suite):
    from tests.e2e.product_onboarding.product_catalog_suite import catalog_editor, wire

    provider, state, journal = suite.provider, suite.state, suite.journal
    if "catalog_suite" not in state.document:
        # The recovery marker precedes setup. No catalog mutation can precede
        # this journal, but the provider may already hold its ownership lock.
        receipt = provider.recover()
        if state.document.get("cases") == {} and not state.document.get("catalog_writes"):
            return {**receipt, "setup_aborted": True, "no_work_created": True}
        return receipt
    restore_scope_owner_role(provider)
    restore_catalog_role(provider)
    restore_team(provider)
    saved = deepcopy(state.document["catalog_suite"])
    if not state.document["cases"] and not state.document.get("catalog_writes"):
        # Every Product/relationship write has a durable case or intent first.
        # Preserve the original setup error while proving the empty attempt was
        # restored. Never manufacture a case to satisfy acceptance validation.
        restore_private_team(provider)
        if provider.snapshot() != saved["before"]:
            raise ValueError("Aborted catalog setup changed pre-existing Product discovery")
        state.save({**state.document, "catalog_suite": {**saved, "cleanup_pending": False}})
        return {**provider.recover(), "setup_aborted": True, "no_work_created": True}
    if "cleanup_at" not in saved:
        saved["cleanup_at"] = state.document.get("catalog_recovery", {}).get("cleanup_at") or wire(datetime.now(timezone.utc))
        state.save({**state.document, "catalog_suite": saved})
    at = saved["cleanup_at"]
    with catalog_editor(provider):
        from tests.e2e.product_onboarding.product_catalog_collision_cleanup import reconcile_primary_collision
        rejected_labels = reconcile_primary_collision(suite)
        # A response might have been lost after a remote commit. Reconcile only
        # original persisted requests, never discover-and-delete matching names.
        for label, intent in list(state.document.get("catalog_writes", {}).items()):
            if label in rejected_labels:
                continue
            if "receipt" not in intent:
                profile = None
                if intent["profile"]:
                    matching = [case["manifest"] for case in state.document["cases"].values()
                                if (case.get("manifest") or {}).get("product_id")
                                and product_path(case["manifest"]) == intent["profile"]]
                    if len(matching) != 1:
                        raise ValueError("Catalog cleanup cannot identify original Product ownership")
                    profile = matching[0]
                journal.write(label, intent["method"], intent["path"], intent["payload"], profile=profile,
                              revision=intent["headers"].get("If-Match"), statuses=(200, 201, 202))
        writes = state.document.get("catalog_writes", {})
        for index in (0, 1):
            label = "history_contribution_revised" if index == 0 and "history_contribution_revised" in writes else f"history_contribution_{index}"
            if label not in writes:
                continue
            intent = writes[label]
            receipt = intent["receipt"]
            path = intent["path"] if intent["method"] == "patch" else intent["path"] + "/" + quote(receipt["id"], safe="")
            body = deepcopy(intent["payload"])
            body["valid_to"] = at
            for link in body["work_links"]:
                if "valid_to" not in link:
                    link["valid_to"] = at
            closed = journal.write(f"cleanup_contribution_{index}", "patch", path, body, revision=receipt["revision"])
            observed = journal.read(path)
            if (observed["id"], observed["revision"], observed["data"].get("valid_to")) != (closed["id"], closed["revision"], at):
                raise ValueError("Catalog contribution cleanup was not independently observed")
        # The historical membership was closed during setup, the peer remains
        # untouched until recovery's own preservation check has finished.
        for prefix in ("history", "peer", "browser"):
            membership = writes.get(prefix + "_membership")
            portfolio = writes.get(prefix + "_portfolio")
            if membership and prefix + "_membership_close" not in writes:
                receipt = membership["receipt"]
                journal.write(prefix + "_cleanup_close", "patch", membership["path"] + "/" + quote(receipt["id"], safe=""),
                              {"valid_to": at}, revision=receipt["revision"])
            if portfolio:
                receipt = portfolio["receipt"]
                path = portfolio["path"] + "/" + quote(receipt["id"], safe="")
                retired = journal.write(prefix + "_cleanup_retire", "patch", path,
                    {**portfolio["payload"], "lifecycle_status": "retired"}, revision=receipt["revision"])
                observed = journal.read(path)
                rows = journal.read(path + "/memberships?" + urlencode({"effective_at": at}))
                if observed["revision"] != retired["revision"] or observed["data"]["lifecycle_status"] != "retired" or rows["items"]:
                    raise ValueError("Catalog Portfolio cleanup was not independently observed")
        initiative = writes.get("history_initiative")
        if initiative:
            receipt = initiative["receipt"]
            path = initiative["path"] + "/" + quote(receipt["id"], safe="")
            closed = journal.write("cleanup_initiative", "patch", path,
                                   {**initiative["payload"], "status": "canceled"}, revision=receipt["revision"])
            observed = journal.read(path)
            if observed["revision"] != closed["revision"] or observed["data"]["status"] != "canceled":
                raise ValueError("Owned Initiative cleanup was not independently observed")
        catalog = state.document.get("catalog")
        if catalog and catalog.get("cleanup_pending"):
            observations = {}
            for entry in catalog["portfolios"]:
                if "provision" not in entry:
                    continue
                original = entry["provision"]
                portfolio = journal.write("primary_create_" + entry["name"], "post", "/api/v1/catalog/portfolios",
                                          original["portfolio"], key=entry["keys"]["create"])
                from tests.e2e.product_onboarding.product_catalog_provision import native_ref
                path = "/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe="")
                relationship = journal.write("primary_link_" + entry["name"], "post", path + "/memberships",
                    {"portfolio_ref": native_ref(state.binding, catalog["product"], "adp.catalog", "portfolio", portfolio["id"], portfolio["revision"]),
                     "product_ref": original["product_ref"], "source_refs": [original["product_ref"]], "valid_from": catalog["plan"]["clock"]},
                    key=entry["keys"]["membership"])
                record_membership_receipts(state, entry["name"], portfolio, relationship)
                closed = journal.write("primary_close_" + entry["name"], "patch", path + "/memberships/" + quote(relationship["id"], safe=""),
                    {"valid_to": at}, revision=relationship["revision"], key=entry["keys"]["close"])
                retired = journal.write("primary_retire_" + entry["name"], "patch", path,
                    {"name": entry["name"], "lifecycle_status": "retired", "owner_ref": {"kind": "user", "id": state.binding["actor_id"]}},
                    revision=portfolio["revision"], key=entry["keys"]["retire"])
                current = journal.read(path + "/memberships?" + urlencode({"effective_at": at}))
                historical = journal.read(path + "/memberships?" + urlencode({"effective_at": catalog["plan"]["clock"]}))
                observed = journal.read(path)
                if (current["items"] or len(historical["items"]) != 1
                        or historical["items"][0]["relationship_revision"] != closed["revision"]
                        or historical["items"][0]["valid_to"] != at
                        or observed["revision"] != retired["revision"] or observed["data"]["lifecycle_status"] != "retired"):
                    raise ValueError("Owned membership cleanup lost its independent history")
                observations[entry["name"]] = {"closed_revision": closed["revision"], "retired_revision": retired["revision"],
                                              "current_memberships": [], "portfolio_status": "retired"}
            if len(observations) == 2:
                record_membership_cleanup(state, observations)
            else:
                # Partial setup has no acceptance result. Retain exactly which
                # recorded entries were compensated and never claim SCN-01 ran.
                state.save({**state.document, "catalog": {**state.document["catalog"], "cleanup_pending": False,
                                                          "partial_setup_cleanup": observations}})
    value = deepcopy(state.document)
    for key in ("catalog_history", "catalog_history_provision", "catalog_recovery"):
        if key in value and value[key].get("cleanup_pending"):
            value[key].update(cleanup_pending=False, cleanup_only=True)
    state.save(value)
    receipts = {}
    for case in reversed(tuple(state.document["cases"])):
        previous_cleanup = state.document["cases"][case].get("cleanup")
        if previous_cleanup:
            manifest = state.document["cases"][case]["manifest"]
            response = provider.request.get(provider.base_url + product_path(manifest),
                                            headers=provider.headers(provider.observer), timeout=30_000)
            if response.status != 404:
                raise ValueError("Previously retired catalog Product became visible")
            receipts[case] = previous_cleanup
            continue
        if case == "catalog_secondary" and "secondary_unshare" in state.document.get("catalog_writes", {}):
            product = state.document["cases"][case]["manifest"]
            with catalog_editor(provider):
                journal.write("secondary_restore", "patch", product_path(product),
                              {"team_id": state.document["catalog_suite"]["secondary_team"]}, profile=product)
            # Record a current configuration snapshot after the Product-wide
            # team change, using the exact source unlink operation.
            source = state.document["catalog_writes"].get("source_1", {}).get("receipt")
            if source:
                journal.write("secondary_unlink", "delete", product_path(product) + "/bindings/" + quote(source["id"], safe=""),
                              None, profile=product)
        receipts[case] = provider.cleanup(case, provider.request)
    restore_private_team(provider)
    memberships = {}
    members = [("owner", provider.membership, state.document["membership"]),
               ("editor", provider.editor_membership, state.document.get("scope_editor_membership"))]
    if "catalog_peer" in state.document:
        members.append(("catalog_peer", _membership(provider), state.document["catalog_peer"]["baseline"]))
    for label, member, baseline in members:
        if member is None:
            continue
        observed = member.baseline()
        if Membership.shape(observed) != Membership.shape(baseline):
            raise ValueError("Catalog fixture identity was not restored")
        memberships[label] = {"baseline": baseline, "observed": observed}
    if provider.snapshot() != saved["before"]:
        raise ValueError("Catalog cleanup changed pre-existing Product discovery")
    state.save({**state.document, "catalog_suite": {**state.document["catalog_suite"], "cleanup_pending": False}})
    return {"run_id": provider.run_id, "suite_id": state.namespace, "source_revision": state.binding["source_revision"],
            "cases": receipts, "memberships": memberships, "ownership_lock": state.release()}
