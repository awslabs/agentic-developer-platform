"""Session fixtures shared by the unchanged catalog API and browser selectors."""

import os
from pathlib import Path

import pytest


def retain_catalog_cleanup(receipt, directory, environment):
    from tests.e2e.new_ui.product_suite_cleanup import retain_cleanup, retain_setup_cleanup

    if receipt.get("setup_aborted") is True:
        return retain_setup_cleanup(receipt, directory, environment)
    return retain_cleanup(receipt, directory, environment)


@pytest.fixture(scope="session")
def catalog_playwright():
    if os.environ.get("PRODUCT_CATALOG_LIVE_ENABLED") != "1":
        raise ValueError("Catalog live execution requires explicit scoped authorization")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        yield playwright


@pytest.fixture(scope="session")
def catalog_suite_provider(catalog_playwright):
    import boto3
    from tests.e2e.chat.helpers import fetch_test_credentials, get_cognito_tokens
    from tests.e2e.new_ui.product_fixture_bootstrap import read_configuration
    from tests.e2e.new_ui.product_fixture_provider import build_provider
    from tests.e2e.product_onboarding.product_catalog_suite import CatalogSuite
    from tests.e2e.product_onboarding.product_v02_record import private_json

    environment = dict(os.environ)
    directory = Path("test-results").resolve()
    fixture_path = directory / "catalog-membership.json"
    directory.mkdir(mode=0o700, exist_ok=True)
    context = catalog_playwright.request.new_context()
    provider = None
    suite = None
    try:
        provider = build_provider(environment, environment["E2E_CLOUDFRONT_URL"].rstrip("/"), context,
                                  get_cognito_tokens(fetch_test_credentials()))
        private_json(directory / "catalog-recovery.json", {
            "run_id": provider.run_id, "suite_id": provider.state.namespace, "source_revision": provider.binding["source_revision"]})
        configuration = read_configuration(boto3.Session(region_name=environment["AWS_REGION"]).client("secretsmanager"), "dev")
        suite = CatalogSuite(provider, environment, configuration)
        suite.setup(fixture_path)
        provider.catalog_fixture_path = str(fixture_path)
        provider.catalog_peer_session = suite.peer_session
        yield provider
    finally:
        try:
            if suite is not None and "catalog_suite" in provider.state.document:
                receipt = suite.cleanup()
                retain_catalog_cleanup(receipt, directory, environment)
            elif provider is not None:
                # No catalog writes can precede the catalog_suite journal.
                provider.recover()
        finally:
            context.dispose()


def recover_attempts(root, environment):
    """Restore only journals in the two fixed passes of this workflow attempt."""
    import json
    import stat
    import boto3
    from playwright.sync_api import sync_playwright
    from tests.e2e.chat.helpers import fetch_test_credentials, get_cognito_tokens
    from tests.e2e.new_ui.product_fixture_bootstrap import read_configuration
    from tests.e2e.new_ui.product_fixture_provider import build_provider
    from tests.e2e.new_ui.product_suite_cleanup import validate_cleanup, validate_setup_cleanup
    from tests.e2e.product_onboarding.product_catalog_suite import CatalogSuite

    root = Path(root)
    if not root.is_absolute() or root.is_symlink() or root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) != 0o700:
        raise ValueError("Catalog recovery requires the private original attempt root")
    run_id = f"product-{environment['GITHUB_RUN_ID']}-{environment['GITHUB_RUN_ATTEMPT']}"
    for prefix in ("pass-1", "pass-2"):
        directory = root / prefix / "issue-8273-catalog" / "test-results"
        marker = directory / "catalog-recovery.json"
        if not marker.exists():
            continue
        for selected in (directory, marker):
            if selected.is_symlink() or selected.stat().st_uid != os.getuid() or selected.stat().st_mode & 0o077:
                raise ValueError("Catalog recovery marker is not privately owned")
        value = json.loads(marker.read_text())
        expected = {"run_id": run_id, "suite_id": prefix + "-issue-8273", "source_revision": environment["PRODUCT_EXPECTED_REVISION"]}
        if value != expected:
            raise ValueError("Catalog recovery marker differs from this original workflow pass")
        selected_environment = {**environment, "PRODUCT_SUITE_ID": expected["suite_id"]}
        setup_cleanup_path = directory / "catalog-setup-cleanup.json"
        if setup_cleanup_path.exists():
            if setup_cleanup_path.is_symlink() or setup_cleanup_path.stat().st_uid != os.getuid() or setup_cleanup_path.stat().st_mode & 0o077:
                raise ValueError("Catalog setup cleanup receipt is not privately owned")
            validate_setup_cleanup(json.loads(setup_cleanup_path.read_text()), selected_environment)
            continue
        cleanup_path = directory / "product-suite-cleanup.json"
        if cleanup_path.exists():
            if cleanup_path.is_symlink() or cleanup_path.stat().st_uid != os.getuid() or cleanup_path.stat().st_mode & 0o077:
                raise ValueError("Catalog cleanup receipt is not privately owned")
            validate_cleanup(json.loads(cleanup_path.read_text()), selected_environment)
            continue
        with sync_playwright() as playwright:
            context = playwright.request.new_context()
            try:
                provider = build_provider(selected_environment, environment["E2E_CLOUDFRONT_URL"].rstrip("/"), context,
                    get_cognito_tokens(fetch_test_credentials()), recovery_run_id=run_id)
                configuration = read_configuration(boto3.Session(region_name=environment["AWS_REGION"]).client("secretsmanager"), "dev")
                suite = CatalogSuite(provider, selected_environment, configuration)
                receipt = suite.cleanup()
                retain_catalog_cleanup(receipt, directory, selected_environment)
            finally:
                context.dispose()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Recover the original catalog acceptance fixtures")
    parser.add_argument("directory", type=Path)
    recover_attempts(parser.parse_args().directory, dict(os.environ))
