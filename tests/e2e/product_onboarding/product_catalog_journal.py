"""Replay catalog fixture API writes from their original encrypted intent."""

from copy import deepcopy
from urllib.parse import quote
from uuid import uuid4

from tests.e2e.new_ui.product_fixture_ports import checked_json


def product_path(product):
    return ("/api/v1/products/" + quote(product["product_id"], safe="")
            + "/projects/" + quote(product["project_id"], safe=""))


class CatalogJournal:
    def __init__(self, provider):
        self.provider, self.state = provider, provider.state

    def read(self, path, *, session=None):
        return checked_json(self.provider.request.get(
            self.provider.base_url + path,
            headers=self.provider.headers(session or self.provider.owner), timeout=30_000))

    def prepare(self, label, method, path, payload, *, profile=None, revision=None, key=None, expected_profile_revision=None):
        """Persist original intent before an API helper or real browser sends it."""
        if method not in ("post", "patch", "delete") or not path.startswith("/api/v1/"):
            raise ValueError("Catalog fixture write is outside its public API contract")
        if expected_profile_revision is not None and profile is None:
            raise ValueError("Browser Product revision requires its owned Product")
        journal = deepcopy(self.state.document.get("catalog_writes", {}))
        intent = journal.get(label)
        selection = {"method": method, "path": path, "payload": deepcopy(payload),
                     "profile": product_path(profile) if profile is not None else None}
        if intent is None:
            if profile is not None and revision is not None:
                raise ValueError("Catalog write cannot mix Product and catalog revisions")
            headers = {}
            if profile is not None:
                current = self.read(selection["profile"])
                if any(current.get(key) != profile[key] for key in ("product_id", "project_id")):
                    raise ValueError("Catalog Product revision belongs to another scope")
                if expected_profile_revision is not None and str(current["revision"]) != expected_profile_revision:
                    raise ValueError("Browser Product revision changed before intent was recorded")
                headers["If-Profile-Revision"] = str(current["revision"])
            elif revision is not None:
                headers["If-Match"] = str(revision)
            intent = {**selection, "key": key or uuid4().hex, "headers": headers}
            journal[label] = intent
            self.state.save({**self.state.document, "catalog_writes": journal})
        elif (any(intent.get(key) != value for key, value in selection.items())
              or revision is not None and intent["headers"].get("If-Match") != str(revision)
              or key is not None and intent["key"] != key):
            raise ValueError("Catalog retry changed its original write intent")
        if expected_profile_revision is not None and intent["headers"].get("If-Profile-Revision") != expected_profile_revision:
            raise ValueError("Browser Product revision differs from its original intent")
        return deepcopy(intent)

    def write(self, label, method, path, payload, *, profile=None, revision=None, statuses=(200, 201), key=None):
        """A lost reply never changes the request, expected revision or key."""
        intent = self.prepare(label, method, path, payload, profile=profile, revision=revision, key=key)
        if "receipt" in intent:
            return deepcopy(intent["receipt"])
        receipt = checked_json(getattr(self.provider.request, method)(
            self.provider.base_url + path, data=payload,
            headers={**self.provider.headers(self.provider.owner), **intent["headers"],
                     "Idempotency-Key": intent["key"]}, timeout=30_000), statuses)
        journal = deepcopy(self.state.document["catalog_writes"])
        journal[label]["receipt"] = deepcopy(receipt)
        self.state.save({**self.state.document, "catalog_writes": journal})
        return receipt
