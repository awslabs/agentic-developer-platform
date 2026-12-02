#!/usr/bin/env python3
"""Compatibility preview; Insights Terraform now owns the prerequisite RBAC."""

from pathlib import Path
import runpy

SOURCE = Path(__file__).resolve().parents[2] / "modules/insights/bootstrap/render-release-read.py"
render = runpy.run_path(str(SOURCE))["render"]

if __name__ == "__main__":
    runpy.run_path(str(SOURCE), run_name="__main__")
