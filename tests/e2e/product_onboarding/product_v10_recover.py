"""Restore a V10 interruption in the same protected Actions job before cleanup."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from tests.e2e.new_ui.product_suite_cleanup import retain_cleanup, validate_cleanup
from tests.e2e.product_onboarding.product_v10_attempts import (
    RELEASE_SELECTOR,
    owned_bytes,
    suite_id,
)
from tests.e2e.product_onboarding.product_v10_rollback import execution_identity


def pending_controls(root, environment):
    """Only the two known AC-03 suites may request this job's recovery."""
    root = Path(root)
    expected = execution_identity(environment)
    digest = hashlib.sha256(RELEASE_SELECTOR.encode()).hexdigest()[:8]
    result = []
    for prefix in ("pass-1", "pass-2"):
        work = root / prefix / "issue-8267-ac-03" / ("selected-" + digest)
        directory = work / "test-results/screenshots"
        pointer = directory / "v10-rollback-control.json"
        if not pointer.exists() and not pointer.is_symlink():
            continue
        control = json.loads(owned_bytes(root, pointer))
        selected_suite = suite_id(prefix, "AC-03", RELEASE_SELECTOR)
        if control != {
            **expected,
            "source_revision": environment["PRODUCT_EXPECTED_REVISION"],
            "suite_id": selected_suite,
        }:
            raise ValueError(
                "V10 recovery pointer belongs to another execution or suite"
            )
        selected = {
            **environment,
            "PRODUCT_SUITE_ID": selected_suite,
            "E2E_SCREENSHOT_DIR": str(directory),
        }
        receipt = work / "test-results/product-suite-cleanup.json"
        if receipt.exists() or receipt.is_symlink():
            validate_cleanup(json.loads(owned_bytes(root, receipt)), selected)
            continue
        result.append((work, selected))
    return result


def recover(
    root, environment, *, build=None, credentials=None, playwright_factory=None
):
    controls = pending_controls(root, environment)
    if not controls:
        return []
    if playwright_factory is None:
        from playwright.sync_api import sync_playwright

        playwright_factory = sync_playwright

    from tests.e2e.chat.helpers import fetch_test_credentials, get_cognito_tokens
    from tests.e2e.new_ui.product_fixture_provider import PrivateSession, build_provider

    control = PrivateSession(
        (credentials or (lambda: get_cognito_tokens(fetch_test_credentials())))()
    )
    results = []
    with playwright_factory() as playwright:
        request = playwright.request.new_context()
        try:
            for work, selected in controls:
                # The provider reclaims its original durable lease, restores any
                # pending candidate, then checks retirement and membership.
                # Keep selected values visible to its maintained recovery hook.
                previous = {
                    key: os.environ.get(key)
                    for key in ("PRODUCT_SUITE_ID", "E2E_SCREENSHOT_DIR")
                }
                try:
                    os.environ.update({key: selected[key] for key in previous})
                    provider = (build or build_provider)(
                        selected,
                        selected["E2E_CLOUDFRONT_URL"].rstrip("/"),
                        request,
                        control,
                        recovery_run_id=execution_identity(selected)["run_id"],
                        onboarding_enabled=True,
                    )
                    receipt = provider.recover()
                    retain_cleanup(receipt, work / "test-results", selected)
                    results.append(
                        {
                            "suite_id": selected["PRODUCT_SUITE_ID"],
                            "status": "recovered",
                        }
                    )
                finally:
                    for key, value in previous.items():
                        if value is None:
                            os.environ.pop(key, None)
                        else:
                            os.environ[key] = value
        finally:
            request.dispose()
    return results


def main():
    import sys

    results = recover(Path(sys.argv[1]), dict(os.environ))
    print(
        f"V10 recovery inspected both suites; {len(results)} interrupted suites recovered."
    )


if __name__ == "__main__":
    main()
