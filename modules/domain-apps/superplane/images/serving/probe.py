"""Per-replica readiness; credentials stay in the mounted file and HTTP header."""

import sys
import urllib.request

from adp_auth import read_token

request = urllib.request.Request(
    f"http://127.0.0.1:{int(sys.argv[1])}/healthz",
    headers={"X-Superplane-Token": read_token().decode()},
)
with urllib.request.urlopen(request, timeout=5) as response:
    if response.status != 200:
        raise SystemExit(1)
