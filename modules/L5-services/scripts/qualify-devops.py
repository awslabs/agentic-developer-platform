#!/usr/bin/env python3
"""Run one owner-authorized DA19 selector against private target configuration."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests/live/devops"))

from selector import qualify_journeys
from recovery_selector import qualify_recovery
from context_selector import qualify_context, qualify_acceptance, qualify_portability


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] not in {"journeys", "recovery", "context", "acceptance", "portability"}:
        raise SystemExit("usage: qualify-devops.py {journeys|recovery|context|portability|acceptance} REVIEWED_SHA PRIVATE_MANIFEST PRIVATE_EVIDENCE_DIR")
    try:
        selectors = {"journeys": qualify_journeys, "recovery": qualify_recovery,
                     "context": qualify_context, "portability": qualify_portability,
                     "acceptance": qualify_acceptance}
        selectors[sys.argv[1]](*sys.argv[2:])
    except Exception:
        raise SystemExit("DevOps live readback did not pass; inspect private evidence and target") from None
    print("bounded DevOps selector finished; this is not complete live acceptance")
