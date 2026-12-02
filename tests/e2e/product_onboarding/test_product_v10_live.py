"""Offline V10 factory contracts; no live evidence is claimed by these tests."""

from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.e2e.new_ui import product_release, test_product_guidance, test_product_resume
from tests.e2e.product_onboarding import product_v10_live as live, test_v10


@pytest.fixture
def setup(monkeypatch, tmp_path):
    source = "a" * 40
    for name, value in {"PRODUCT_V10_SOURCE_REVISION": source, "PRODUCT_V10_REQUIREMENTS_REVISION": "b" * 40,
                        "PRODUCT_EXPECTED_REVISION": source, "PRODUCT_V10_LIVE_ENABLED": "1",
                        "PRODUCT_SUITE_ID": "pass-1-journeys",
                        "E2E_SCREENSHOT_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(name, value)
    trace, active = [], set()
    scopes = {}

    def cleanup(case, request):
        active.discard(case)
        trace.append(("cleanup", case))
        return {**scopes[case], "fixture_removed": True, "owned_absent": True, "shared_unchanged": True}

    @contextmanager
    def owned(case, record):
        assert not active, "The preceding owned Product was not retired"
        trace.append(("create", case))
        active.add(case)
        scopes[case] = {"run_id": "product-42-1", "product_id": "product-" + case, "project_id": "project-" + case}
        try:
            yield {**scopes[case], "tenant_id": "tenant", "source_revision": source, "frontend_release": {"verified": True}}
        finally:
            cleanup(case, None)

    provider = SimpleNamespace(fixture=owned, cleanup=cleanup, request=object(), base_url="https://example.test", run_id="product-42-1")
    page = SimpleNamespace(screenshot=lambda *, path: Path(path).write_bytes(b"offline screenshot stand-in"), viewport_size={"width": 1440})
    request = SimpleNamespace(getfixturevalue=lambda name: {"product_onboarding_live_provider": provider, "product_onboarding_live_page": page}[name])
    monkeypatch.setattr(product_release, "private_capture_directory", lambda path: Path(path))
    monkeypatch.setattr(product_release, "check_served_assets", lambda *_args: None)
    monkeypatch.setattr(test_v10, "check_served_assets", lambda *_args: None)
    monkeypatch.setattr(test_product_resume, "checked_fixture", lambda *_args: None)
    monkeypatch.setattr(live, "installed_cli_release", lambda: ("/offline/adp", {"adp": "c" * 64, "adp-onboard.py": "d" * 64}))
    monkeypatch.setattr(test_product_guidance, "start_guidance_in_browser", lambda _page, _provider, _url, fixture:
        ({"id": "session-" + fixture["project_id"]}, "Actual helper result for " + fixture["project_id"]))
    monkeypatch.setattr(live, "source_inventory", lambda _provider, fixture, _record: {"project_id": fixture["project_id"]})
    return SimpleNamespace(request=request, trace=trace, active=active, page=page, directory=tmp_path)


def test_journey_factory_opens_one_real_scope_at_a_time_and_retains_observations(setup, monkeypatch):
    run = live.journeys_fixture(setup.request)
    assert setup.trace == []  # Factories do not pre-create three Products.

    def execute(journey, point, _source, _requirements):
        assert setup.active == {"cli_" + point}
        session, message = journey["create_ui_session"]()
        assert session["id"] == "session-" + journey["fixture"]["project_id"]
        assert message.endswith(journey["fixture"]["project_id"])
        assert journey["observe_provider"]() == {"project_id": journey["fixture"]["project_id"]}
        return {"starting_point": point}

    monkeypatch.setattr(test_v10, "run_full_journey", execute)
    results = test_v10.run_cli_full_journeys(run, "a" * 40, "b" * 40)
    assert len(results) == 3 and setup.active == set()
    for point, result in results.items():
        assert result["cleanup"]["project_id"] == "project-cli_" + point
        data = json.loads((setup.directory / ("product-42-1-cli_" + point + "-clients.json")).read_text())
        assert data["source_inventories"] == [{"project_id": result["cleanup"]["project_id"]}]
        assert data["cleanup"] == result["cleanup"] and len(data["viewports"]) == 1
        assert data["requirements_revision"] == "b" * 40 and data["suite_id"] == "pass-1-journeys"


def test_release_uses_existing_release_retirement_in_a_separate_owned_suite(setup):
    factories = live.journeys_fixture(setup.request, release=True)
    assert set(factories["journeys"]) == {"idea"}
    with factories["journeys"]["idea"]() as run:
        assert setup.active == {"v11_release"}
        assert run["fixture"]["product_id"] == "product-v11_release"
    assert not setup.active
    assert [case for action, case in setup.trace if action == "create"] == ["v11_release"]


@pytest.mark.parametrize("fault", ("journey", "screenshot", "release"))
def test_journey_factory_retains_cleanup_on_failure_without_starting_next_product(setup, monkeypatch, fault):
    def fail(*_args, **_kwargs):
        raise RuntimeError("planned " + fault + " failure")

    monkeypatch.setattr(test_v10, "run_full_journey", fail if fault == "journey" else lambda *_args: {})
    if fault == "screenshot":
        setup.page.screenshot = fail
    elif fault == "release":
        monkeypatch.setattr(product_release, "check_served_assets", fail)
    with pytest.raises(RuntimeError, match="planned " + fault):
        test_v10.run_cli_full_journeys(live.journeys_fixture(setup.request), "a" * 40, "b" * 40)
    assert setup.active == set()
    assert [point for action, point in setup.trace if action == "create"] == ["cli_idea"]
    data = json.loads((setup.directory / "product-42-1-cli_idea-clients.json").read_text())
    assert data["cleanup"]["owned_absent"] is True


def inventory_subject():
    provider = SimpleNamespace(request=object(), base_url="https://example.test")
    fixture = {"product_id": "product", "project_id": "project", "observer": {"access_token": "offline-observer"}}
    return provider, fixture, SimpleNamespace(request=lambda value: value)


def test_source_inventory_reads_all_pages_under_observer_scope(monkeypatch):
    provider, fixture, record = inventory_subject()
    calls = []

    def read(_request, owner, method, url):
        assert owner is fixture["observer"] and method == "get"
        parsed = urlsplit(url)
        assert parsed.path.startswith("/api/v1/products/product/projects/project/")
        calls.append(url)
        if parsed.path.endswith("/bindings"):
            return {"items": [], "next_cursor": None}
        page = 2 if "cursor" in parse_qs(parsed.query) else 1
        return {"items": [{"connection_ref": {"kind": "github_installation", "id": "connection-" + str(page)},
                           "provider": "github", "resources": [{"preview": "not a selection"}]}],
                "next_cursor": "second-page" if page == 1 else None}

    monkeypatch.setattr(live, "api_json", read)
    result = live.source_inventory(provider, fixture, record)
    assert len(calls) == 3 and len(result["sources"]) == 2 and result["bindings"] == []
    assert all("preview" not in value for value in result["sources"])


@pytest.mark.parametrize("fault", ("foreign_binding", "repeated_cursor", "repeated_item", "unidentified_source", "truncated"))
def test_source_inventory_refuses_incomplete_or_ambiguous_observation(monkeypatch, fault):
    provider, fixture, record = inventory_subject()
    count = 0

    def read(_request, _owner, _method, url):
        nonlocal count
        count += 1
        source = {"provider": "github", "connection_ref": {"kind": "github_installation", "id": "connection-" + str(count)}}
        if fault == "foreign_binding":
            return {"items": [] if "/sources?" in url else [{"id": "binding", "project_id": "other-project"}], "next_cursor": None}
        if fault == "unidentified_source":
            source["connection_ref"].pop("id")
        elif fault == "repeated_item":
            source["connection_ref"]["id"] = "same-connection"
        return {"items": [source], "next_cursor": "same" if fault == "repeated_cursor" else str(count)}

    monkeypatch.setattr(live, "api_json", read)
    with pytest.raises(ValueError, match="Journey source inventory"):
        live.source_inventory(provider, fixture, record)
    assert count <= 5
