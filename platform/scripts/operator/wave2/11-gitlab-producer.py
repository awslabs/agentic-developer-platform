#!/usr/bin/env python3
"""Authenticated GitLab producer lifecycle for an existing Wave2 fixture."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).resolve().parents[4] / "modules/source-control/gitlab/qualification/producer.py"),
        run_name="__main__",
    )
