"""Host-only authenticated GitLab merge; no owner credential reaches the worker."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from lib import run_report, status_gateway_client


def main():
    try:
        body = {"head_sha": sys.argv[1], "method": sys.argv[2], "base_sha": sys.argv[3]}
        if os.environ.get("ADP_RUN_REPORT_CREDENTIAL_FILE"):
            run_report._assignment = {
                "credential": Path(os.environ["ADP_RUN_REPORT_CREDENTIAL_FILE"]).read_text(),
                "run_id": os.environ["ADP_MESSAGE_ID"],
                "attempt": int(os.environ["ADP_ORCHESTRATION_ATTEMPT"]),
            }
            result = run_report.request("/review-merge", body, timeout=120)
        else:
            result = status_gateway_client._post_bytes(
                "/review-merge", json.dumps(body).encode(), content_type="application/json", timeout_seconds=120, max_response_bytes=4096)
    except (run_report.RunReportError, status_gateway_client.StatusGatewayError) as error:
        print(json.dumps({"error": error.code, "retryable": error.retryable}))
        return
    print(json.dumps(result))


if __name__ == "__main__":
    main()
