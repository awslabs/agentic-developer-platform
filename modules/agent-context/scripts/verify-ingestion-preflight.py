#!/usr/bin/env python3
"""Consume a fresh Gateway prerequisite from this trusted workflow attempt.

GitHub's required job dependency supplies these outputs. This check grants no
Gateway access and must run before activation reservation and ingestion cutover.
"""

import os
import re
import subprocess
import time


def validate(source, environment, now):
    observed = environment.get("ADP_INGESTION_PREFLIGHT_AT", "")
    run_id = environment.get("GITHUB_RUN_ID", "")
    attempt = environment.get("GITHUB_RUN_ATTEMPT", "")
    if (
        not re.fullmatch(r"[0-9a-f]{40}", source)
        or environment.get("ADP_INGESTION_PREFLIGHT_SOURCE") != source
        or not re.fullmatch(r"[1-9][0-9]*", run_id)
        or not re.fullmatch(r"[1-9][0-9]*", attempt)
        or environment.get("ADP_INGESTION_PREFLIGHT_RUN") != f"{run_id}/{attempt}"
        or not re.fullmatch(r"[0-9]{1,12}", observed)
        or not 0 <= now - int(observed) <= 900
    ):
        raise ValueError(
            "Gateway ingestion prerequisite is missing, stale or belongs to another source/attempt; hold activation"
        )


if __name__ == "__main__":
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    validate(source, os.environ, int(time.time()))
    print("Fresh Gateway ingestion prerequisite verified for this source and workflow attempt")
