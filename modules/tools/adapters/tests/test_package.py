"""Actual image proof is explicit; a skipped local check is not image evidence."""

import os
import runpy
from pathlib import Path

import pytest


@pytest.mark.skipif(
    os.environ.get("ADP_ADAPTER_IMAGE_TEST") != "1", reason="Requires the explicit Docker image qualification job"
)
def test_standalone_image(tmp_path):
    source = os.environ["ADP_SOURCE_SHA"]
    script = Path(__file__).resolve().parents[1] / "scripts" / "image_smoke.py"
    result = runpy.run_path(str(script))["verify"](source_revision=source, evidence_dir=tmp_path)
    assert result["passed"] is True
    assert result["cleanup_confirmed"] is True
    assert result["network_mode"] == "none"
    assert result["gateway_and_sql_absent"] is True
