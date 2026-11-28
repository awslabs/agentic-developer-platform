"""The installed CLI MCP entrypoint with a durable operation-store mirror.

Only persistence is extended. Discovery, arguments, owner binding, execution,
recovery and all provider calls remain in the canonical adp-mcp implementation.
Mirroring happens synchronously before that implementation sends a request.
"""
import json
import os
from pathlib import Path

from .common import canonical, module, require, save


def main():
    import boto3
    from botocore.config import Config

    s3 = boto3.client("s3", config=Config(retries={"total_max_attempts": 1}))
    bucket, prefix = os.environ["LIVE_MCP_BUCKET"], os.environ["LIVE_MCP_PREFIX"]
    cli = module("adp-mcp")
    listing = s3.get_paginator("list_objects_v2")
    for page in listing.paginate(Bucket=bucket, Prefix=prefix + "/"):
        for row in page.get("Contents", []):
            data = json.loads(s3.get_object(Bucket=bucket, Key=row["Key"])["Body"].read())
            require(row["Key"] == prefix + "/" + data["request_id"] + ".json", "invalid_mcp_record")
            save(Path(cli.operation_path(data["request_id"])), data)
    original = cli.store_operation

    def store(record, *, create=False):
        # CLI records have arguments, receipts and scope, never bearer credentials.
        require(not {"access_token", "refresh_token", "credentials", "capability"} & set(record),
                "mcp_record_contains_credentials")
        result = s3.put_object(Bucket=bucket, Key=prefix + "/" + record["request_id"] + ".json",
                               Body=canonical(record), ServerSideEncryption="AES256",
                               **({"IfNoneMatch": "*"} if create else {}))
        require(result.get("VersionId") not in (None, "null"), "mcp_versioning_required")
        original(record, create=create)

    cli.store_operation = store
    cli.main()


if __name__ == "__main__":
    main()
