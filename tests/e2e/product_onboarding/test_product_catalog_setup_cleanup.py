"""An aborted setup can be restored without claiming any case was executed."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.new_ui.product_suite_cleanup import validate_cleanup, validate_setup_cleanup
from tests.e2e.product_onboarding.product_catalog_live import retain_catalog_cleanup
from tests.e2e.product_onboarding import product_catalog_suite_cleanup as cleanup_module


@pytest.fixture
def environment():
    return {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
            "PRODUCT_EXPECTED_REVISION": "a" * 40, "PRODUCT_SUITE_ID": "pass-1-issue-8273"}


@pytest.fixture
def receipt():
    member = {"id": "owner", "org_id": "tenant", "kind": "member",
              "resource": {"role": "member", "team_id": "", "teams": [], "membership_status": "active"}}
    return {"run_id": "product-123-1", "source_revision": "a" * 40, "suite_id": "pass-1-issue-8273",
            "cases": {}, "memberships": {"owner": {"baseline": member, "observed": deepcopy(member)}},
            "ownership_lock": {"released": True, "version": "original-lock-release"},
            "setup_aborted": True, "no_work_created": True}


def test_aborted_setup_is_retained_separately_and_never_accepted(tmp_path, environment, receipt):
    tmp_path.chmod(0o700)
    retain_catalog_cleanup(receipt, tmp_path, environment)
    assert (tmp_path / "catalog-setup-cleanup.json").is_file()
    assert not (tmp_path / "product-suite-cleanup.json").exists()
    assert validate_setup_cleanup(receipt, environment) == receipt
    with pytest.raises(ValueError, match="not completed"):
        validate_cleanup(receipt, environment)


@pytest.mark.parametrize("change", [
    {"setup_aborted": False}, {"no_work_created": False}, {"cases": {"invented": {}}},
    {"ownership_lock": {"released": False, "version": "held"}}, {"memberships": {}},
    {"suite_id": "pass-2-issue-8273"}, {"run_id": "product-456-1"},
])
def test_incomplete_or_foreign_setup_cleanup_is_rejected(environment, receipt, change):
    receipt.update(change)
    with pytest.raises(ValueError):
        validate_setup_cleanup(receipt, environment)


def test_restoration_still_requires_the_original_membership(environment, receipt):
    receipt["memberships"]["owner"]["observed"]["resource"]["role"] = "org_admin"
    with pytest.raises(ValueError, match="membership differs"):
        validate_setup_cleanup(receipt, environment)


def test_ordinary_cleanup_still_rejects_empty_cases(environment, receipt):
    del receipt["setup_aborted"]
    del receipt["no_work_created"]
    with pytest.raises(ValueError, match="needs cases"):
        validate_cleanup(receipt, environment)


def empty_suite(monkeypatch, receipt):
    state = SimpleNamespace(document={"cases": {}, "catalog_suite": {
        "before": {"pre-existing-product": "original-digest"}, "cleanup_pending": True}})
    state.save = lambda document: setattr(state, "document", deepcopy(document))
    for name in ("restore_scope_owner_role", "restore_catalog_role", "restore_team", "restore_private_team"):
        monkeypatch.setattr(cleanup_module, name, lambda provider: None)
    from tests.e2e.product_onboarding import product_catalog_suite
    monkeypatch.setattr(product_catalog_suite, "catalog_editor", lambda provider: pytest.fail("Empty setup must not grant edit rights"))
    base_receipt = {k: v for k, v in receipt.items() if k not in ("setup_aborted", "no_work_created")}

    def recover():
        assert not state.document.get("catalog_suite", {}).get("cleanup_pending")
        return deepcopy(base_receipt)

    provider = SimpleNamespace(state=state, recover=recover,
                               snapshot=lambda: {"pre-existing-product": "original-digest"})
    return SimpleNamespace(provider=provider, state=state, journal=None)


@pytest.mark.parametrize("journal_created", [True, False])
def test_empty_setup_recovers_without_inventing_cases_or_granting_roles(monkeypatch, receipt, environment, journal_created):
    suite = empty_suite(monkeypatch, receipt)
    if not journal_created:
        del suite.state.document["catalog_suite"]
    result = cleanup_module.cleanup(suite)
    assert result["cases"] == {} and result["setup_aborted"] is True
    validate_setup_cleanup(result, environment)


def test_empty_setup_refuses_changed_shared_discovery(monkeypatch, receipt):
    suite = empty_suite(monkeypatch, receipt)
    suite.provider.snapshot = lambda: {"pre-existing-product": "changed-digest"}
    with pytest.raises(ValueError, match="pre-existing"):
        cleanup_module.cleanup(suite)
    assert suite.state.document["catalog_suite"]["cleanup_pending"] is True


def test_failed_restoration_does_not_produce_a_setup_receipt(monkeypatch, receipt):
    suite = empty_suite(monkeypatch, receipt)

    def refused():
        raise ValueError("original membership not restored")

    suite.provider.recover = refused
    with pytest.raises(ValueError, match="not restored"):
        cleanup_module.cleanup(suite)
