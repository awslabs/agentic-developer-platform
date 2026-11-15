"""Exercise served catalog controls while retaining real browser write intent."""

import json
from contextlib import contextmanager
from urllib.parse import quote, urlsplit

from tests.e2e.chat.helpers import inject_tokens_and_navigate
from tests.e2e.new_ui.product_navigation import open_product_section
from tests.e2e.product_onboarding.product_catalog_journal import CatalogJournal, product_path
from tests.e2e.product_onboarding.product_catalog_provision import native_ref
from tests.e2e.product_onboarding.product_catalog_suite import catalog_editor


@contextmanager
def prepared_browser_write(page, journal, *, label, path, payload, profile=None):
    """Observe and journal the actual request; never replace its body or reply."""
    observed = []

    def before_send(route):
        request = route.request
        if request.method != "POST":
            route.continue_()
            return
        try:
            if request.post_data_json != payload:
                raise ValueError("Browser write differs from the independent owned fixture")
            key = request.headers.get("idempotency-key")
            if not key or len(key) > 128 or observed:
                raise ValueError("Browser write lacks one original idempotency key")
            profile_revision = request.headers.get("if-profile-revision") if profile is not None else None
            if profile is not None and not profile_revision:
                raise ValueError("Browser write has no Product revision")
            intent = journal.prepare(label, "post", path, payload, profile=profile, key=key,
                                     expected_profile_revision=profile_revision)
            if any(request.headers.get(name.lower()) != value for name, value in intent["headers"].items()):
                raise ValueError("Browser write changed its current Product revision")
            observed.append(intent)
        except Exception:
            route.abort()
            raise
        route.continue_()

    url = journal.provider.base_url + path
    page.route(url, before_send)
    try:
        yield observed
    finally:
        page.unroute(url, before_send)


def collection(journal, path):
    rows, cursor = [], None
    for _ in range(10):
        data = journal.read(path + ("?cursor=" + quote(cursor, safe="") if cursor else ""))
        rows.extend(data["items"])
        cursor = data.get("next_cursor")
        if not cursor:
            return rows
    raise AssertionError("Catalog readback exceeded its pagination bound")


def manage_membership_and_view_contribution(page, provider, fixture):
    from playwright.sync_api import expect

    journal = CatalogJournal(provider)
    writes = provider.state.document["catalog_writes"]
    portfolio = writes["browser_portfolio"]["receipt"]
    name = writes["browser_portfolio"]["payload"]["name"]
    path = "/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe="") + "/memberships"
    starts = provider.state.document["catalog_suite"]["membership_clock"][:10] + "T00:00:00Z"
    before = journal.read(product_path(fixture))
    portfolio_ref = native_ref(provider.state.binding, fixture, "adp.catalog", "portfolio", portfolio["id"], portfolio["revision"])
    product_ref = native_ref(provider.state.binding, fixture, "adp.profile", "product", fixture["product_id"], before["revision"])
    payload = {"portfolio_ref": portfolio_ref, "product_ref": product_ref,
               "source_refs": [portfolio_ref, product_ref], "valid_from": starts}
    with catalog_editor(provider):
        current_portfolio = journal.read("/api/v1/catalog/portfolios/" + quote(portfolio["id"], safe=""))
        assert (current_portfolio["id"], current_portfolio["revision"], current_portfolio["data"]["name"]) == (
            portfolio["id"], portfolio["revision"], name)
        assert collection(journal, path) == [], "Browser must add the first owned membership"
        inject_tokens_and_navigate(page, provider.owner, path=product_path(fixture).removeprefix("/api/v1"))
        open_product_section(page)
        page.get_by_text("Organization and Portfolios").click()
        page.get_by_role("combobox", name="Add to Portfolio").select_option(portfolio["id"])
        page.get_by_label("Membership starts on").fill(starts[:10])
        with prepared_browser_write(page, journal, label="browser_membership", path=path, payload=payload) as sent:
            with page.expect_response(lambda response: urlsplit(response.url).path == path and response.request.method == "POST") as response:
                page.get_by_role("button", name="Add membership", exact=True).click()
            assert response.value.status == 201 and len(sent) == 1
            receipt = journal.write("browser_membership", "post", path, payload, key=sent[0]["key"])
            assert receipt == response.value.json(), "Idempotent replay must return the actual browser receipt"
        expect(page.get_by_text(f"{name}: {starts[:10]} to ongoing", exact=True)).to_be_visible()
        rows = collection(journal, path)
        assert len(rows) == 1
        assert (rows[0]["relationship_id"], rows[0]["relationship_revision"], rows[0]["product_ref"], rows[0]["valid_from"]) == (
            receipt["id"], receipt["revision"], product_ref, starts)
        assert journal.read(product_path(fixture)) == before, "Membership must not rewrite Product configuration"

        view_existing_contribution(page, provider, fixture, before)


def view_existing_contribution(page, provider, fixture, before):
    from playwright.sync_api import expect

    journal = CatalogJournal(provider)
    writes = provider.state.document["catalog_writes"]
    forbidden = []

    def read_only(route):
        if route.request.method not in ("GET", "HEAD"):
            forbidden.append(urlsplit(route.request.url).path)
            route.abort()
        else:
            route.continue_()

    pattern = "**/api/v1/catalog/**"
    page.route(pattern, read_only)
    try:
        initiative_id = writes["history_initiative"]["receipt"]["id"]
        initiative_path = "/api/v1/catalog/initiatives/" + quote(initiative_id, safe="")
        initiative = journal.read(initiative_path)
        contributions_path = "/api/v1/catalog/projects/" + quote(fixture["project_id"], safe="") + "/contributions"
        contributions = collection(journal, contributions_path)
        selected = [item for item in contributions if item["data"]["initiative_ref"]["record_id"] == initiative_id
                    and item["data"]["product_ref"]["record_id"] == fixture["product_id"]]
        assert len(selected) == 1
        open_product_section(page, "Financials")
        session_path = product_path(fixture) + "/onboarding-sessions"
        with prepared_browser_write(page, journal, label="browser_session", path=session_path, payload={}, profile=fixture) as sent:
            with page.expect_response(lambda response: urlsplit(response.url).path == session_path and response.request.method == "POST") as response:
                page.get_by_role("button", name="Start or resume onboarding", exact=True).click()
            assert response.value.status in (200, 201) and len(sent) == 1
            session = journal.write("browser_session", "post", session_path, {}, profile=fixture, key=sent[0]["key"])
            assert session == response.value.json()
        choices = page.get_by_role("combobox", name="Existing Initiative")
        expect(choices).to_be_enabled()
        choices.select_option(label=initiative["data"]["name"])
        assert json.loads(choices.input_value()) == native_ref(
            provider.state.binding, fixture, "adp.catalog", "initiative", initiative_id, initiative["revision"])
        current = selected[0]
        expect(page.get_by_text(f"Contribution: {current['data']['objective']} · Revision {current['revision']}", exact=True)).to_be_visible()
        assert collection(journal, contributions_path) == contributions, "Viewing an Initiative must not create a Contribution"
        assert journal.read(initiative_path) == initiative
        assert journal.read(product_path(fixture)) == before, "Selecting an Initiative must not save financial configuration"
        assert not forbidden, "Viewing an Initiative attempted a catalog mutation"
    finally:
        page.unroute(pattern, read_only)
