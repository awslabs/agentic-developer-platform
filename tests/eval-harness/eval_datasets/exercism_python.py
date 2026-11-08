"""Exercism-Python practice exercises, vendored at one pinned commit, MIT licensed (#9710).

Loaded only from the vendored snapshot in exercism_python_vendor/, never from
the network: a live run must not depend on GitHub being reachable or unchanged,
and nothing here can select tasks or expected answers an operator did not
already review. The commit SHA and license are recorded in manifest.json and
re-checked on every load.
"""

from __future__ import annotations

import json
from pathlib import Path

from harness import Task

VENDOR_DIR = Path(__file__).resolve().parent / "exercism_python_vendor"
LICENSE_FILE = VENDOR_DIR / "LICENSE"
MANIFEST_FILE = VENDOR_DIR / "manifest.json"
DIFFICULTIES = ("easy", "medium", "hard")


def manifest() -> dict:
    if not LICENSE_FILE.is_file():
        raise RuntimeError(
            f"Vendored dataset is missing its license file: {LICENSE_FILE}"
        )
    data = json.loads(MANIFEST_FILE.read_text())
    if (
        data.get("license") != "MIT"
        or not data.get("commit")
        or not data.get("exercises")
    ):
        raise RuntimeError(
            "Vendored dataset manifest is missing its license, commit or exercise list"
        )
    for entry in data["exercises"]:
        if entry.get("difficulty") not in DIFFICULTIES:
            raise RuntimeError(
                f"Exercise {entry.get('slug')!r} has no valid difficulty label"
            )
    return data


def load_tasks(
    *,
    difficulty: str | None = None,
    limit: int | None = None,
    task_ids: list[str] | None = None,
) -> list[Task]:
    """task_ids selects exactly those slugs, in the given order, and ignores difficulty/limit.

    Otherwise: difficulty filters to one label; limit takes the first N entries
    in manifest order after that filter.
    """
    data = manifest()
    known = {entry["slug"]: entry for entry in data["exercises"]}
    if task_ids is not None:
        missing = [task_id for task_id in task_ids if task_id not in known]
        if missing:
            raise ValueError(f"Unknown task id(s): {missing}")
        entries = [known[task_id] for task_id in task_ids]
    else:
        entries = data["exercises"]
        if difficulty is not None:
            entries = [entry for entry in entries if entry["difficulty"] == difficulty]
        if limit is not None:
            entries = entries[:limit]
    tasks = []
    for entry in entries:
        exercise_dir = VENDOR_DIR / entry["slug"]
        tasks.append(
            Task(
                task_id=entry["slug"],
                instructions=(exercise_dir / "instructions.md").read_text(),
                stub=(exercise_dir / "stub.py").read_text(),
                test_source=(exercise_dir / "test.py").read_text(),
                entry_module=entry["module"],
                difficulty=entry["difficulty"],
                metadata={
                    "source": data["source"],
                    "commit": data["commit"],
                    "license": data["license"],
                },
            )
        )
    return tasks
