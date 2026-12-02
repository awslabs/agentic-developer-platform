"""Dated setup uses the provider's recorded decisions and retains its original plan."""

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_catalog_history_provision import prepare_history


class State:
    binding = {"actor_id": "owner", "tenant_id": "tenant", "run_id": "product-123-1", "source_revision": "a" * 40}

    def __init__(self):
        self.document = {"binding": deepcopy(self.binding), "cases": {str(index): {"manifest": {
            **self.binding, "product_id": "p" + str(index), "project_id": "j" + str(index)}} for index in (0, 1)}}

    def save(self, value):
        self.document = deepcopy(value)


class Journal:
    def __init__(self, state):
        self.state, self.writes = state, {}

    def write(self, label, method, path, payload, **options):
        assert self.state.document["catalog_history_provision"]["cleanup_pending"]
        if label == "history_contribution_revised":
            assert self.state.document["catalog_history_provision"]["before_correction"] == "2026-11-14T12:00:02Z"
        self.writes[label] = {"method": method, "path": path, "payload": deepcopy(payload), "options": options}
        identity = "history_contribution_0" if label == "history_contribution_revised" else label
        return {"id": identity, "revision": "2" if method == "patch" else "1", "change_id": label + "-change"}

    def read(self, path):
        if "/products/" in path:
            return {"revision": 3}
        if "/memberships?" in path:
            return {"items": [{"relationship_id": "history_membership", "recorded_at": "2026-11-14T12:00:00Z"}]}
        identity = path.rsplit("/", 1)[-1]
        revised = identity == "history_contribution_0" and "history_contribution_revised" in self.writes
        return {"id": identity, "revision": "2" if revised else "1", "recorded_at": (
            "2026-11-14T12:00:03Z" if revised else "2026-11-14T12:00:02Z" if identity.endswith("1") else "2026-11-14T12:00:01Z")}


def inputs():
    state = State()
    provider = SimpleNamespace(state=state, run_id=state.binding["run_id"])
    products = [{"product_id": "p" + str(index), "project_id": "j" + str(index), "product_name": "Product " + str(index)} for index in (0, 1)]
    works = [{"project_id": product["project_id"], "connection_id": "connection", "node_id": "native-" + str(index), "updated_at": "native-version"}
             for index, product in enumerate(products)]
    actors = {role: {"actor_id": actor, "subject": actor + "-subject", "tenant_id": "tenant"}
              for role, actor in (("editor", "owner"), ("authorized", "authorized"), ("revoked", "revoked"))}
    options = {"valid_from": "2026-11-12T12:00:00Z", "switch": "2026-11-13T12:00:00Z", "requirements_revision": "b" * 40,
               "now": lambda: datetime(2026, 11, 14, 12, 0, 4, tzinfo=timezone.utc), "journal": Journal(state)}
    return provider, products, works, actors, options


def test_server_decision_times_and_original_native_identity_survive_correction():
    provider, products, works, actors, options = inputs()
    result = prepare_history(provider, products, works, actors, **options)
    assert result["plan"]["timeline"] == {
        "valid_from": options["valid_from"], "switch": options["switch"], "before_correction": "2026-11-14T12:00:02Z",
        "after_correction": "2026-11-14T12:00:03Z", "clock": "2026-11-14T12:00:04Z"}
    first = result["expected"]["contributions"]["j0"]
    assert first["before"]["work_ids"] == first["after"]["work_ids"] == ["native-0"]
    assert first["before"]["revision"] == "1" and first["after"]["revision"] == "2"
    journal = options["journal"]
    corrected = journal.writes["history_contribution_revised"]["payload"]["work_links"]
    assert corrected[0]["valid_to"] == corrected[1]["valid_from"] == options["switch"]
    writes = deepcopy(journal.writes)
    options["now"] = lambda: datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert prepare_history(provider, products, works, actors, **options) == result
    assert journal.writes == writes


def test_unowned_product_is_refused_before_any_catalog_write():
    provider, products, works, actors, options = inputs()
    provider.state.document["cases"]["1"]["manifest"]["actor_id"] = "someone-else"
    with pytest.raises(ValueError, match="ownership"):
        prepare_history(provider, products, works, actors, **options)
    assert options["journal"].writes == {}


def test_pending_unrelated_creation_does_not_replace_owned_product_selection():
    provider, products, works, actors, options = inputs()
    provider.state.document["cases"]["pending"] = {"document": None, "manifest": None}
    result = prepare_history(provider, products, works, actors, **options)
    assert set(result["expected"]["contributions"]) == {"j0", "j1"}
