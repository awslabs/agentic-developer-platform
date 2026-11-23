"""The native adapter refuses an unselected or mismatched Product before UI work."""

import pytest

from tests.e2e.product_onboarding.optional_install import qualify


@pytest.mark.parametrize("problem", ("disabled", "tenant", "existing", "financials"))
def test_adapter_refuses_ineligible_fixture_before_browser_or_cli(problem):
    fixture = {"tenant_id": "tenant-example", "product_id": "product-example", "project_id": "project-example", "run_id": "run-example"}
    profile = {**{key: fixture[key] for key in ("tenant_id", "product_id", "project_id")}, "revision": 1, "configuration": {}}
    if problem == "tenant":
        profile["tenant_id"] = "other-tenant"
    if problem == "existing":
        profile["revision"] = 2
    if problem == "financials":
        profile["configuration"] = {"financials": {"allocations": [{"id": "retained"}]}}

    def read(path):
        return {"features": {"product_profile": True, "product_onboarding": problem != "disabled"}} if path == "/features" else profile

    class NoBrowser:
        def goto(self, *args, **kwargs):
            pytest.fail("An ineligible fixture reached browser execution")

    def no_cli(*args):
        pytest.fail("An ineligible fixture reached installed CLI execution")

    with pytest.raises(ValueError):
        qualify(NoBrowser(), origin="https://frontend.example.test", fixture=fixture, api_read=read, cli_resume=no_cli,
                record=lambda *_: pytest.fail("An ineligible fixture was recorded as eligible"))
