"""Own the catalog API/browser scenarios and compensate their exact fixture writes."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import uuid4

from tests.e2e.product_onboarding.product_catalog_actor import add_private_team, grant_catalog_role, load_actor, restore_catalog_role
from tests.e2e.product_onboarding.product_catalog_history_provision import prepare_history
from tests.e2e.product_onboarding.product_catalog_journal import CatalogJournal, product_path
from tests.e2e.product_onboarding.product_catalog_native import NativeWorkReader
from tests.e2e.product_onboarding.product_catalog_provision import native_ref, prepare_membership
from tests.e2e.product_onboarding.product_catalog_recovery_scenario import (
    begin_recovery_fixture, pin_recovery_cleanup, pinned_recovery_scenario,
)
from tests.e2e.product_onboarding.product_catalog_runtime import CatalogRuntime


def wire(value):
    return value.isoformat().replace("+00:00", "Z")


@contextmanager
def catalog_editor(provider):
    try:
        grant_catalog_role(provider)
        yield
    finally:
        restore_catalog_role(provider)


class CatalogSuite:
    def __init__(self, provider, environment, configuration, *, runtime=None, native_http=None):
        self.provider, self.state = provider, provider.state
        self.environment, self.configuration = environment, configuration
        self.journal = CatalogJournal(provider)
        self.runtime = runtime
        if native_http is None:
            import requests
            native_http = requests
        self.native_http = native_http

    def create_product(self, case):
        provider, state = self.provider, self.state
        saved = state.document["cases"].get(case)
        if saved is None:
            value = deepcopy(state.document)
            value["cases"][case] = {"before": provider.snapshot(), "document": None, "manifest": None}
            state.save(value)
            body = {"name": f"eval-product-{provider.run_id}-{case}", "purpose": "Verify saved Product workspace information",
                    "intended_users": ["Maintainers"], "starting_point": "idea", "project": {"mode": "create"}}
            run = provider.run(case, {"request": body})
            run.record_intent(body, uuid4().hex)
        else:
            if saved.get("document") is None:
                raise ValueError("Catalog Product has no durable original creation intent")
            run = provider.run(case, saved["document"])
        receipt = run.reconcile(provider.request, provider.base_url)
        return {**receipt, "product_name": state.document["cases"][case]["document"]["request"]["name"]}

    def source(self, product, index):
        configuration = self.configuration.get("catalog_work")
        if not isinstance(configuration, dict) or set(configuration) != {"selection", "issues"}:
            raise ValueError("Catalog needs a protected source selection and two native issue numbers")
        selection, issues = configuration["selection"], configuration["issues"]
        if (not isinstance(selection, dict) or set(selection) != {"kind", "provider", "connection_ref", "namespace", "native_id"}
                or selection["kind"] != "repository" or selection["provider"] != "github"
                or selection["native_id"] != self.environment["GITHUB_REPOSITORY_ID"]
                or selection.get("connection_ref", {}).get("kind") != "github_installation"
                or not isinstance(issues, list) or len(issues) != 2 or len(set(issues)) != 2
                or any(type(number) is not int or number < 1 for number in issues)):
            raise ValueError("Catalog work must select two issues in this workflow repository")
        path = product_path(product)
        source = self.journal.write(f"source_{index}", "post", path + "/bindings", selection, profile=product)
        if (source.get("project_id") != product["project_id"] or source.get("selection") != selection
                or source.get("status") == "restricted" or not source.get("id")):
            raise ValueError("Catalog source receipt differs from its owned selection")
        self.journal.write(f"source_verify_{index}", "post", path + "/bindings/" + quote(source["id"], safe="") + "/verify",
                           None, profile=product, statuses=(200, 202))
        import time
        deadline = time.monotonic() + 45
        for _ in range(23):
            bindings = self.journal.read(path + "/bindings")
            selected = [item for item in bindings["items"] if item.get("id") == source["id"]]
            if len(selected) != 1:
                raise ValueError("Catalog source lost its unique owned binding")
            if selected[0].get("status") in ("healthy", "degraded"):
                break
            if selected[0].get("status") in ("restricted", "unlinked") or time.monotonic() >= deadline:
                raise ValueError("Catalog source has not completed native provider verification")
            time.sleep(min(2, max(0, deadline - time.monotonic())))
        else:
            raise ValueError("Catalog source verification exceeded its polling bound")
        connection_id = selection["connection_ref"]["id"]
        tracker = native_ref(self.state.binding, product, "adp.profile", "tracker", connection_id, "1")
        self.journal.write(f"tracker_{index}", "patch", path + "/configuration",
                           {"configuration": {"basic": {"trackers": [tracker]}}}, profile=product)
        # This separate workflow token reads the native provider, not the catalog projection.
        from tests.e2e.product_onboarding.product_catalog_native import read_native_issue
        record = read_native_issue(self.environment, issues[index], http=self.native_http)
        return {"project_id": product["project_id"], "repository_id": selection["native_id"],
                "number": issues[index], "node_id": record["node_id"], "updated_at": record["updated_at"],
                "connection_id": connection_id}

    def setup(self, fixture_path):
        provider, state = self.provider, self.state
        if "catalog_suite" not in state.document:
            clock = datetime.now(timezone.utc)
            state.save({**state.document, "catalog_suite": {"cleanup_pending": True, "before": provider.snapshot(),
                "valid_from": wire(clock - timedelta(days=2)), "switch": wire(clock - timedelta(days=1)),
                "membership_clock": wire(clock - timedelta(minutes=1))}})
        self.peer_session = load_actor(provider, self.configuration)
        self.runtime = self.runtime or CatalogRuntime(provider, self.environment)
        add_private_team(provider, self.configuration)
        first = self.create_product("catalog_primary")
        first_work = self.source(first, 0)
        second = self.create_product("catalog_secondary")
        saved = deepcopy(state.document["catalog_suite"])
        if "secondary_team" not in saved:
            saved["secondary_team"] = self.journal.read(product_path(second))["product"].get("team_id")
            state.save({**state.document, "catalog_suite": saved})
        with catalog_editor(provider):
            self.journal.write("secondary_unshare", "patch", product_path(second), {"team_id": state.document["catalog_owner_team"]["team_id"]}, profile=second)
        second_work = self.source(second, 1)
        works = [first_work, second_work]
        prior = state.document.get("catalog_native_work")
        if prior is not None and prior != works:
            raise ValueError("Catalog source changed since its original provider observation")
        state.save({**state.document, "catalog_native_work": works})
        provider.native_work_reader = NativeWorkReader(self.environment, state.binding, works, http=self.native_http)
        provider.catalog_release_reader = self.runtime
        peer = self.create_product("recovery")
        b = state.binding
        actors = {"editor": {"actor_id": b["actor_id"], "subject": b["owner_subject"], "tenant_id": b["tenant_id"]},
                  "authorized": {"actor_id": b["editor_id"], "subject": b["editor_subject"], "tenant_id": b["tenant_id"]},
                  "revoked": {"actor_id": state.document["catalog_peer"]["identity"]["actor_id"],
                              "subject": state.document["catalog_peer"]["identity"]["subject"], "tenant_id": b["tenant_id"]}}
        saved = state.document["catalog_suite"]
        with catalog_editor(provider):
            prepare_history(provider, [first, second], works, actors, valid_from=saved["valid_from"], switch=saved["switch"],
                            requirements_revision=b["source_revision"], journal=self.journal)
            prepare_membership(provider, first, clock=saved["membership_clock"], requirements_revision=b["source_revision"], fixture_path=fixture_path)
            self.journal.write("browser_portfolio", "post", "/api/v1/catalog/portfolios",
                {"name": "Browser managed " + provider.run_id, "lifecycle_status": "active",
                 "owner_ref": {"kind": "user", "id": b["actor_id"]}})
            portfolio = self.journal.write("peer_portfolio", "post", "/api/v1/catalog/portfolios",
                {"name": "Recovery peer " + provider.run_id, "lifecycle_status": "active", "owner_ref": {"kind": "user", "id": b["actor_id"]}})
            profile = self.journal.read(product_path(peer))
            reference = native_ref(b, peer, "adp.profile", "product", peer["product_id"], profile["revision"])
            self.journal.write("peer_membership", "post", "/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe="") + "/memberships",
                {"portfolio_ref": native_ref(b, peer, "adp.catalog", "portfolio", portfolio["id"], portfolio["revision"]),
                 "product_ref": reference, "source_refs": [reference], "valid_from": saved["membership_clock"]})
        # The signed runtime pin validates the durable membership plan. That
        # plan must exist before pinning, and the pin must precede acceptance.
        self.runtime.pin()
        begin_recovery_fixture(state, pinned_recovery_scenario(state))
        cleanup_at = state.document.get("catalog_recovery", {}).get("cleanup_at") or wire(datetime.now(timezone.utc))
        pin_recovery_cleanup(state, cleanup_at, {"portfolio_id": portfolio["id"], "product_id": peer["product_id"],
                                              "project_id": peer["project_id"], "tenant_id": b["tenant_id"]})
        return provider

    def cleanup(self):
        from tests.e2e.product_onboarding.product_catalog_suite_cleanup import cleanup
        return cleanup(self)
