"""Offline lifecycle tests: real fixture adapters always invoke protected retirement."""

from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.e2e.new_ui import product_release, test_product_resume
from tests.e2e.product_onboarding import product_v09_live as live, product_v09_observe as observers


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    source, requirements = "a" * 40, "b" * 40
    for name, value in {"PRODUCT_V09_SOURCE_REVISION": source, "PRODUCT_V09_REQUIREMENTS_REVISION": requirements,
                        "PRODUCT_EXPECTED_REVISION": source, "PRODUCT_V09_LIVE_ENABLED": "1",
                        "E2E_SCREENSHOT_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(name, value)
    fixture = {"run_id": "product-42-1", "product_id": "product", "project_id": "project", "frontend_release": {}}
    calls, fault = [], {"phase": None}

    @contextmanager
    def owned(case, record):
        calls.append(("fixture", case))
        yield fixture

    def prepare(*_args):
        if fault["phase"] == "import":
            raise RuntimeError("import failure")
        return {"session_id": "session", "proposal_id": "proposal",
                "source_ref": {"record_revision": "a" * 40, "source_connection_id": "source-connection"}}

    def source_observer(*_args):
        if fault["phase"] == "observer":
            raise RuntimeError("observer failure")
        return lambda: {"git_blob_sha": "a" * 40}

    def screenshot(*, path):
        if fault["phase"] == "screenshot":
            raise RuntimeError("screenshot failure")
        Path(path).write_bytes(b"offline screenshot stand-in")

    def cleanup(case, request):
        calls.append(("cleanup", case))
        return {**{key: fixture[key] for key in ("run_id", "product_id", "project_id")},
                "owned_absent": True, "shared_unchanged": True, "fixture_removed": True}

    provider = SimpleNamespace(fixture=owned, cleanup=cleanup, request=object(), base_url="https://example.test")
    page = SimpleNamespace(screenshot=screenshot, viewport_size={"width": 1440, "height": 1000})
    values = {
        "mode": "cli", "product_onboarding_live_provider": provider, "product_onboarding_live_page": page,
    }
    request = SimpleNamespace(getfixturevalue=values.__getitem__)
    monkeypatch.setattr(test_product_resume, "checked_fixture", lambda *_args: None)
    monkeypatch.setattr(product_release, "private_capture_directory", lambda path: path)
    monkeypatch.setattr(product_release, "check_served_assets", lambda *_args: calls.append(("release", None)))
    monkeypatch.setattr(live, "installed_cli_release", lambda: ("/offline/adp", {}))
    monkeypatch.setattr(live, "document_binding", lambda *_a, **_kw: {"native_id": "123:plans/financials.json"})
    monkeypatch.setattr(live, "prepare_financial_import", prepare)
    monkeypatch.setattr(observers, "document_observer", source_observer)
    monkeypatch.setattr(observers, "confirmation_receipts", lambda *_args: [{"id": "observed-operation"}])
    return SimpleNamespace(request=request, values=values, calls=calls, fault=fault, directory=tmp_path)


def test_resume_fixture_wires_independent_observers_and_retains_cleanup(lifecycle):
    fixture = live.resume_fixture(lifecycle.request)
    run = next(fixture)
    assert run["fixture"]["exclusion_key"] and run["mode"] == "browser"
    assert run["observe_receipts"]() == [{"id": "observed-operation"}]
    assert run["observe_source"]() == {"git_blob_sha": "a" * 40}
    receipt = run["cleanup"]()
    assert receipt["status"] == "verified" and receipt["owned_absent"]
    assert run["cleanup"]() == receipt
    fixture.close()
    assert lifecycle.calls.count(("cleanup", "financial_resume")) == 1
    retained = json.loads((lifecycle.directory / "product-42-1-financial_resume-clients.json").read_text())
    assert retained["source_observations"] == [{"git_blob_sha": "a" * 40}]
    assert retained["cleanup"] == receipt and len(retained["viewports"]) == 1


@pytest.mark.parametrize("phase", ("import", "observer", "screenshot", "client"))
def test_resume_fixture_retires_owned_data_after_failures(lifecycle, phase):
    lifecycle.fault["phase"] = phase
    fixture = live.resume_fixture(lifecycle.request)
    with pytest.raises(RuntimeError, match=phase + " failure"):
        run = next(fixture)
        if phase == "screenshot":
            run["cleanup"]()
        elif phase == "client":
            fixture.throw(RuntimeError("client failure"))
    fixture.close()
    assert lifecycle.calls.count(("cleanup", "financial_resume")) == 1
    retained = json.loads((lifecycle.directory / "product-42-1-financial_resume-clients.json").read_text())
    assert retained["cleanup"]["status"] == "verified"


def test_selective_cli_keeps_its_distinct_owned_case(lifecycle):
    fixture = live.selective_fixture(lifecycle.request)
    run = next(fixture)
    assert run["mode"] == "cli" and "observe_source" not in run
    fixture.close()
    assert ("fixture", "financial_cli") in lifecycle.calls
    assert lifecycle.calls.count(("cleanup", "financial_cli")) == 1
    retained = json.loads((lifecycle.directory / "product-42-1-financial_cli-clients.json").read_text())
    assert retained["viewports"] == []


@pytest.mark.parametrize(("case", "mode"), [("stale", "browser"), ("expired", "cli"), ("revoked", "api"), ("invalid_period", "browser")])
def test_denial_fixture_uses_real_setup_observers_and_owned_cleanup(lifecycle, monkeypatch, case, mode):
    from tests.e2e.product_onboarding import product_operation_observer, product_v09_denial

    lifecycle.values.update(case=case, mode=mode)
    operations = [{"id": "stored-operation", "state": "succeeded", "has_provider_operation": False, "callback_sequence": 0}]

    def prepare(provider, fixture, prepared, binary, checksums, record, selected):
        assert selected == case and prepared["session_id"] == "session"
        fixture["denial_key"] = "owned-denial-key-12345"
        lifecycle.calls.append(("denial", selected))
        return {"case": selected, "observed_revision": 2}

    monkeypatch.setattr(product_v09_denial, "prepare_denial_input", prepare)
    monkeypatch.setattr(product_operation_observer, "operation_inventory", lambda *_args: operations)
    owner = live.denial_fixture(lifecycle.request)
    run = next(owner)
    assert (run["case"], run["mode"]) == (case, mode)
    assert run["fixture"]["denial_key"]
    assert run["source_markers"] == ["123:plans/financials.json", "source-connection"]
    assert run["observe_effects"]() == {"operations": operations, "source_document": {"git_blob_sha": "a" * 40}}
    receipt = run["cleanup"]()
    owner.close()
    assert lifecycle.calls.count(("cleanup", "financial_" + case)) == 1
    retained = json.loads((lifecycle.directory / ("product-42-1-financial_" + case + "-clients.json")).read_text())
    assert retained["denial_setup"] == {"case": case, "observed_revision": 2}
    assert retained["operation_observations"] == [operations]
    assert retained["source_observations"] == [{"git_blob_sha": "a" * 40}]
    assert retained["cleanup"] == receipt


def test_denial_setup_failure_still_retires_and_retains_evidence(lifecycle, monkeypatch):
    from tests.e2e.product_onboarding import product_v09_denial

    lifecycle.values.update(case="expired", mode="cli")

    def fail(*_args):
        raise RuntimeError("protected expiry unavailable")

    monkeypatch.setattr(product_v09_denial, "prepare_denial_input", fail)
    owner = live.denial_fixture(lifecycle.request)
    with pytest.raises(RuntimeError, match="expiry unavailable"):
        next(owner)
    assert lifecycle.calls.count(("cleanup", "financial_expired")) == 1
    retained = json.loads((lifecycle.directory / "product-42-1-financial_expired-clients.json").read_text())
    assert retained["cleanup"]["status"] == "verified" and retained["denial_setup"] is None


def test_denial_fixture_rejects_wrong_client_before_creating_product(lifecycle):
    lifecycle.values.update(case="expired", mode="browser")
    with pytest.raises(ValueError, match="real client"):
        next(live.denial_fixture(lifecycle.request))
    assert lifecycle.calls == []
