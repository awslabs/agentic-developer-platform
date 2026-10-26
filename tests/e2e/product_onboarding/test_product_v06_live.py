"""Deployed issue-8256 AC-01 producer, with offline checks of its orchestration.

``live_sources_reuse`` is the deployed test producer selected by the completion
inventory for 8256/AC-01. It executes real discovery, binding, verification,
independent readback and cleanup against the run-owned Project and applies the
reviewed SCN-01 validator to the report it produces, so an incomplete, shared
or uncleaned observation fails the producer instead of being published.

The ``test_*`` functions keep that orchestration honest in ordinary repository
runs: they prove the producer retires what it created even when it refuses the
observation, that provider mutation and leaked bindings are rejected, and that
an unauthorized capability is reported as a named missing endpoint or fixture
rather than skipped quietly. SCN-02 and SCN-03 remain without producers and
keep failing the inventory guard until their producers land.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.e2e.product_onboarding.product_v06_live import (
    PREREQUISITES,
    SourcePrerequisite,
    build_source_ports,
    flatten_binding,
    protected_report,
    run_source_reuse,
    surface_views,
)

OWNED_CASE = "evidence"

REPOSITORY_VIEW = {"kind": "repository", "namespace": "27", "native_id": "35", "source_revision": "repo-rev"}
ENVIRONMENT_VIEW = {
    "kind": "environment", "namespace": "000000000000", "native_id": "us-east-1",
    "source_revision": "secret-rev", "observed_at": "2026-10-20T00:00:00Z",
    "verified_environment": {"provider": "aws", "account_id": "000000000000", "regions": ["us-east-1"],
                             "role_ref": "role/example", "source_revision": "secret-rev",
                             "verified_at": "2026-10-20T00:00:00Z"},
}
PROVIDER_STATE = {
    "repository": {"id": 35, "owner": {"id": 27}, "updated_at": "repo-rev"},
    "environment": {"account_id": "000000000000", "region": "us-east-1", "role_ref": "role/example"},
}
USED_PORTS = ("discover", "create_binding", "verify_binding", "read_surface", "read_provider",
              "provider_calls", "artifact", "list_bindings", "unlink_binding")


@contextmanager
def owned_source_run(request):
    """Open the run-owned deployed Product fixture and wire its published ports."""
    from tests.e2e.new_ui.product_release import check_served_assets, private_capture_directory
    from tests.e2e.new_ui.test_product_resume import checked_fixture
    from tests.e2e.product_onboarding.product_v02_record import CaseEvidence

    provider = request.getfixturevalue("product_onboarding_live_provider")
    page = request.getfixturevalue("product_onboarding_live_page")
    record = CaseEvidence()
    record.cli_events = []
    directory = Path(private_capture_directory(os.environ["E2E_SCREENSHOT_DIR"]))
    with provider.fixture(OWNED_CASE, record) as fixture:
        fixture["evidence_record"] = record
        checked_fixture(fixture, os.environ["PRODUCT_EXPECTED_REVISION"])
        check_served_assets(provider.request, provider.base_url, fixture["frontend_release"],
                            fixture["source_revision"])
        ports = build_source_ports(provider, fixture, directory, page=page)
        yield fixture, ports, directory / (fixture["run_id"] + "-v06-sources-report.json")


@pytest.mark.live_only
def live_sources_reuse(request, tmp_path):
    """Produce SCN-01: real reuse of selected sources on every independent surface."""
    if os.environ.get("PRODUCT_V06_LIVE_ENABLED") != "1":
        pytest.skip("Issue-8256 AC-01 needs the authorized deployed Product fixtures")
    for variable in ("PRODUCT_EXPECTED_REVISION", "E2E_SCREENSHOT_DIR"):
        if not os.environ.get(variable):
            raise ValueError("The deployed source producer needs " + variable + " from the pinned workflow")
    with owned_source_run(request) as (fixture, ports, report_path):
        written = run_source_reuse(ports, run_id=fixture["run_id"], tmp_path=tmp_path, report_path=report_path)
        observed = json.loads(Path(written).read_text())
    assert observed["run_id"] == fixture["run_id"] and observed["cleanup"]["remaining_owned_binding_ids"] == []


class FakeDeployment:
    """A stand-in for the deployed source API, used only by the offline checks."""

    def __init__(self, *, environment=True, installed_cli=True, mutate_provider=False, leak_cleanup=False,
                 simulate_surface=False):
        self.environment = environment
        self.installed_cli = installed_cli
        self.mutate_provider = mutate_provider
        self.leak_cleanup = leak_cleanup
        self.simulate_surface = simulate_surface
        self.bindings = {}
        self.unlinked = []
        self.calls = []
        self.reads = 0
        self.counter = 0

    def discover(self):
        if not self.environment:
            raise SourcePrerequisite(PREREQUISITES["environment_selection"])
        return {kind: {"kind": kind, "provider": "aws" if kind == "environment" else "github",
                       "namespace": "27", "native_id": "35" if kind == "repository" else "us-east-1"}
                for kind in ("repository", "environment")}

    def create_binding(self, selection):
        self.counter += 1
        identifier = "binding-" + str(self.counter)
        self.bindings[identifier] = {"id": identifier, "selection": selection}
        return {"id": identifier}

    def verify_binding(self, binding):
        view = REPOSITORY_VIEW if binding["id"] == "binding-1" else ENVIRONMENT_VIEW
        self.bindings[binding["id"]] = {"id": binding["id"], **view}
        return dict(self.bindings[binding["id"]])

    def list_bindings(self):
        return [dict(view) for view in self.bindings.values()]

    def unlink_binding(self, binding_id):
        self.unlinked.append(binding_id)
        if not self.leak_cleanup:
            self.bindings.pop(binding_id, None)

    def read_surface(self, surface, bindings):
        if surface == "installed_cli" and not self.installed_cli:
            raise SourcePrerequisite(PREREQUISITES["installed_cli_sources"])
        if self.simulate_surface and surface == "browser":
            return {"artifact_ref": surface + ".json"}
        return {"repository": dict(REPOSITORY_VIEW), "environment": dict(ENVIRONMENT_VIEW),
                "artifact_ref": surface + ".json"}

    def read_provider(self):
        self.reads += 1
        self.calls.extend(["GET https://api.github.com/repos/example/example", "sts:GetCallerIdentity"])
        state = json.loads(json.dumps(PROVIDER_STATE))
        if self.mutate_provider and self.reads > 1:
            state["repository"]["updated_at"] = "changed"
        return state

    def ports(self):
        return {
            "discover": self.discover,
            "create_binding": self.create_binding,
            "verify_binding": self.verify_binding,
            "list_bindings": self.list_bindings,
            "unlink_binding": self.unlink_binding,
            "read_surface": self.read_surface,
            "read_provider": self.read_provider,
            "provider_calls": lambda: list(self.calls),
            "artifact": lambda name, payload=None: name + "-artifact.json",
        }


def test_source_reuse_producer_observes_every_surface_and_retires_owned_bindings(tmp_path):
    deployment = FakeDeployment()
    written = run_source_reuse(deployment.ports(), run_id="example-run", tmp_path=tmp_path,
                               report_path=tmp_path / "reports" / "sources.json")
    report = json.loads(Path(written).read_text())
    assert report["owned_binding_ids"] == ["binding-1", "binding-2"]
    assert set(report["observations"]) == {"api", "installed_cli", "browser", "independent_provider"}
    assert report["observations"]["independent_provider"]["before"] == PROVIDER_STATE
    assert "sts:GetCallerIdentity" in report["observations"]["independent_provider"]["calls"]
    assert report["cleanup"]["remaining_owned_binding_ids"] == []
    assert report["cleanup"]["independent_provider_unchanged"] is True
    assert deployment.unlinked == ["binding-1", "binding-2"] and not deployment.bindings
    assert Path(written).stat().st_mode & 0o077 == 0


def test_source_reuse_producer_refuses_leaked_mutated_or_simulated_observations(tmp_path):
    for deployment in (FakeDeployment(leak_cleanup=True), FakeDeployment(mutate_provider=True),
                       FakeDeployment(simulate_surface=True)):
        with pytest.raises(ValueError):
            run_source_reuse(deployment.ports(), run_id="example-run", tmp_path=tmp_path,
                             report_path=tmp_path / "refused.json")
        assert deployment.unlinked, "A refused observation still retires what the run created"
    assert not (tmp_path / "refused.json").exists()


def test_source_reuse_producer_names_the_missing_endpoint_or_fixture(tmp_path):
    missing_environment = FakeDeployment(environment=False)
    with pytest.raises(SourcePrerequisite, match="authorized AWS environment selection"):
        run_source_reuse(missing_environment.ports(), run_id="example-run", tmp_path=tmp_path,
                         report_path=tmp_path / "missing.json")
    assert missing_environment.unlinked == []
    missing_cli = FakeDeployment(installed_cli=False)
    with pytest.raises(SourcePrerequisite, match="no source or binding readback command"):
        run_source_reuse(missing_cli.ports(), run_id="example-run", tmp_path=tmp_path,
                         report_path=tmp_path / "missing.json")
    assert missing_cli.unlinked == ["binding-1", "binding-2"], "Cleanup owns the run even when refused"
    for name in USED_PORTS:
        ports = {key: value for key, value in FakeDeployment().ports().items() if key != name}
        with pytest.raises(SourcePrerequisite) as refusal:
            run_source_reuse(ports, run_id="example-run", tmp_path=tmp_path, report_path=tmp_path / "missing.json")
        assert str(refusal.value) == PREREQUISITES[name], "Every refusal must name the missing capability"
    assert not (tmp_path / "missing.json").exists()


def test_surface_views_refuse_a_surface_that_read_nothing_back():
    views = {"repository": dict(REPOSITORY_VIEW), "environment": dict(ENVIRONMENT_VIEW)}
    assert surface_views(views, "api") is views
    with pytest.raises(ValueError, match="did not read back the environment source"):
        surface_views({"repository": dict(REPOSITORY_VIEW)}, "installed_cli")
    with pytest.raises(ValueError, match="no source readback"):
        surface_views(None, "browser")


def test_protected_report_is_private_and_refuses_links(tmp_path):
    target = tmp_path / "real.json"
    written = protected_report(target, {"run_id": "example-run"})
    assert json.loads(Path(written).read_text())["run_id"] == "example-run"
    assert target.stat().st_mode & 0o077 == 0
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        protected_report(link, {"run_id": "example-run"})


def test_binding_views_are_flattened_for_the_reviewed_surface_check():
    flattened = flatten_binding({"id": "binding-1", "selection": {"kind": "repository", "native_id": "35"},
                                 "source_revision": "repo-rev"})
    assert flattened["kind"] == "repository" and flattened["native_id"] == "35"
    assert flattened["source_revision"] == "repo-rev" and "selection" not in flattened
    with pytest.raises(ValueError, match="not an object"):
        flatten_binding(["binding-1"])
