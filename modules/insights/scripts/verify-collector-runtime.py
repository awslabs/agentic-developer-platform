"""Check IRSA, IAM PostgreSQL and native pickup without claiming collection work.

Run inside the selected cell's service account with EXPECTED_ROLE_ARN set and
the worker config path as the sole argument. Use a new cell without jobs:
pickup can retire invalid existing jobs. Output contains no tokens or headers.
Exit 0 means all checks passed, 2 means Gateway admission is still blocked,
and 1 means an identity, database or transport check failed.
"""

import asyncio
import json
import os
from pathlib import Path
import ssl
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import asyncpg
import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

progress = {}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


async def verify(configuration):
    config = json.loads(Path(configuration).read_text())
    assert len(config["Cells"]) == 1 and config["Cells"][0]["ID"] == config["CellID"]
    cell = config["Cells"][0]
    sdk = boto3.Session(region_name=config["Region"])
    progress["stage"] = "irsa_identity"
    identity = sdk.client("sts").get_caller_identity()
    expected = os.environ["EXPECTED_ROLE_ARN"].split(":", 5)
    assert identity["Account"] == expected[4]
    assert identity["Arn"].startswith(f"arn:aws:sts::{expected[4]}:assumed-role/{expected[5].rsplit('/', 1)[1]}/")
    report = {"principal": identity["Arn"], "database": cell["Database"], "users": {}}
    progress.update(report)
    for role in ("Writer", "Reader"):
        progress["stage"] = "database_" + role.lower()
        token = sdk.client("rds").generate_db_auth_token(
            DBHostname=cell["Host"], Port=5432, DBUsername=cell[role], Region=cell["Region"])
        connection = await asyncpg.connect(
            host=cell["Host"], port=5432, database=cell["Database"], user=cell[role], password=token,
            ssl=ssl.create_default_context(cafile=cell["CAPath"]), timeout=15,
            server_settings={"statement_timeout": "15000"})
        try:
            assert await connection.fetchval("SELECT current_user") == cell[role]
            row = await connection.fetchrow("""
                SELECT has_table_privilege(current_user, 'public.issues', 'SELECT') AS readable,
                       has_table_privilege(current_user, 'public.issues', 'INSERT') AS writable,
                       has_table_privilege(current_user, 'devlake_meta.schema_receipts', 'UPDATE') AS metadata_writable
            """)
            assert row["readable"] and row["writable"] == (role == "Writer") and not row["metadata_writable"]
            assert await connection.fetchval(
                "SELECT status FROM devlake_meta.schema_receipts WHERE cell_id=$1 AND db_resource_id=$2",
                cell["ID"], cell["ResourceID"]) == "applied"
            report["users"][role.lower()] = {"username": cell[role], **dict(row), "iam_tls_connection": "passed"}
        finally:
            await connection.close()
    url = config["GatewayURL"].rstrip("/") + "/internal/v1/collection-jobs/pickup"
    progress["stage"] = "gateway_pickup"
    payload = json.dumps({"cell_id": config["CellID"]}).encode()
    signed = AWSRequest(method="POST", url=url, data=payload, headers={"Content-Type": "application/json"})
    SigV4Auth(sdk.get_credentials().get_frozen_credentials(), "execute-api", config["Region"]).add_auth(signed)
    request = Request(url, data=payload, headers=dict(signed.headers.items()), method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            result = json.loads(response.read(8192))
            report["gateway"] = {"status": response.status, "work_available": bool(result.get("job"))}
    except HTTPError as error:
        result = json.loads(error.read(8192))
        detail = result.get("detail", result.get("error", {}))
        code = detail.get("code", detail.get("error")) if isinstance(detail, dict) else detail
        report["gateway"] = {"status": error.code, "code": code}
    return report


if __name__ == "__main__":
    try:
        result = asyncio.run(verify(sys.argv[1]))
        result["result"] = "passed" if result["gateway"]["status"] == 200 else "gateway_blocked"
        print(json.dumps(result, sort_keys=True))
        raise SystemExit(0 if result["result"] == "passed" else 2)
    except Exception as error:
        # Never log connection strings, generated IAM tokens or request headers.
        print(json.dumps({**progress, "result": "failed", "error_type": type(error).__name__,
                          "sqlstate": getattr(error, "sqlstate", None),
                          "aws_error": getattr(error, "response", {}).get("Error", {}).get("Code")}))
        raise SystemExit(1) from None
