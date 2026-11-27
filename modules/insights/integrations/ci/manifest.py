"""Publish a bounded set of locally retained CI reports."""

import json
from pathlib import Path


def publish_manifest(path, publish_one):
    with path.open("rb") as handle:
        content = handle.read(64 * 1024 + 1)
    if len(content) > 64 * 1024:
        raise ValueError("report manifest is too large")
    entries = json.loads(content)
    if (not isinstance(entries, list) or not 1 <= len(entries) <= 16
            or any(not isinstance(entry, dict) or set(entry) != {"report", "metadata"}
                   or any(not isinstance(value, str) or not value for value in entry.values())
                   for entry in entries)):
        raise ValueError("invalid report manifest")
    return [publish_one(Path(entry["report"]), Path(entry["metadata"])) for entry in entries]
