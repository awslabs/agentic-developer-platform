"""Load Gateway fixtures only for local catalog scenarios.

The repository and Gateway both own a regular ``tests`` package. Explicitly
include Gateway's test helpers before importing its plugin from the repo root.
Live catalog selectors never load this plugin or its offline environment.
"""

from pathlib import Path

import tests

helper_path = str(Path(__file__).resolve().parents[3] / "modules" / "gateway" / "tests")
if helper_path not in tests.__path__:
    tests.__path__.append(helper_path)

pytest_plugins = ("modules.gateway.tests.conftest", "tests.e2e.product_onboarding.test_i18")
