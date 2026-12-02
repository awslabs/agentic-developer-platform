"""Source models must register their FK targets without loading GitLab routes."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("first", ["src.products.models", "src.gitlab.home_models"])
def test_managed_home_foreign_key_resolves_in_fresh_process(first):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import {first}\n"
            "from src.products.models import ProductSourceBinding\n"
            "binding = ProductSourceBinding.__table__\n"
            "home_fk = next(iter(binding.c.managed_gitlab_product_id.foreign_keys))\n"
            "assert home_fk.column.table.name == 'product_gitlab_homes'\n"
            "assert home_fk.column.name == 'product_id'\n"
            "assert home_fk.column.table.metadata is binding.metadata\n",
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
