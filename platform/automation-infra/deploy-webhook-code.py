#!/usr/bin/env python3
"""Single-attempt code deployment from a committed manifest and clean build."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import time
import zipfile


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class Receipt:
    """Remote conditional journal. An uncertain write poisons this process."""

    def __init__(self, s3, bucket, key, local):
        self.s3, self.bucket, self.key = s3, bucket, key
        self.local = Path(local)
        self.etag = None
        self.poisoned = False
        self.data = {}

    def save(self):
        if not (not self.poisoned):
            raise AssertionError("Uncertain journal write; reconcile without replay")
        body = encode(self.data)
        self.local.parent.mkdir(parents=True, exist_ok=True)
        with self.local.open("wb") as stream:
            stream.write(encode({"receipt": self.data, "commit_acknowledged": False}))
            stream.flush()
            os.fsync(stream.fileno())
        self.poisoned = True
        result = self.s3.put_object(
            Bucket=self.bucket,
            Key=self.key,
            Body=body,
            ContentType="application/json",
            **({"IfMatch": self.etag} if self.etag else {"IfNoneMatch": "*"}),
        )
        if not (result.get("VersionId") not in (None, "", "null")):
            raise AssertionError("Versioned journal required")
        if not (result.get("ETag")):
            raise AssertionError("Journal commit acknowledgement required")
        self.etag = result["ETag"]
        self.poisoned = False
        with self.local.open("wb") as stream:
            stream.write(
                encode(
                    {
                        "receipt": self.data,
                        "commit_acknowledged": True,
                        "etag": self.etag,
                        "version": result["VersionId"],
                    }
                )
            )
            stream.flush()
            os.fsync(stream.fileno())


def validate_manifest(manifest):
    account = manifest["account_id"]
    if not (re.fullmatch(r"[0-9]{12}", account)):
        raise AssertionError()
    if not (re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]+", manifest["region"])):
        raise AssertionError()
    prefix = manifest["archive_prefix"]
    if not (re.fullmatch(r"lambda-artifacts/[a-z0-9/_-]+", prefix)):
        raise AssertionError()
    targets = manifest["targets"]
    if not (0 < len(targets) <= 20):
        raise AssertionError("Unbound profile or excessive targets")
    if not (len({t["function_arn"] for t in targets}) == len(targets)):
        raise AssertionError()
    if not (len({t["artifact"] for t in targets}) == len(targets)):
        raise AssertionError()
    for target in targets:
        if not (re.fullmatch(r"[a-z0-9_-]+\.zip", target["artifact"])):
            raise AssertionError()
        if not (
            re.fullmatch(
                rf"arn:aws:lambda:{re.escape(manifest['region'])}:{account}:function:[A-Za-z0-9_-]+",
                target["function_arn"],
            )
        ):
            raise AssertionError()
        if not (
            re.fullmatch(
                rf"arn:aws:iam::{account}:role/(adp-|bedrockgw-)[A-Za-z0-9_-]+",
                target["execution_role"],
            )
        ):
            raise AssertionError()
        if not (not re.search(r"trusted-|operator", target["execution_role"])):
            raise AssertionError()


def archive(path):
    if not (not path.is_symlink() and path.is_file()):
        raise AssertionError()
    if not (0 < path.stat().st_size <= 250 * 1024 * 1024):
        raise AssertionError()
    body = path.read_bytes()
    with zipfile.ZipFile(path) as package:
        for entry in package.infolist():
            parts = Path(entry.filename).parts
            if not (not entry.filename.startswith("/") and ".." not in parts):
                raise AssertionError()
            if not ((entry.external_attr >> 16) & 0o170000 != 0o120000):
                raise AssertionError("Archive symlink refused")
    return body, base64.b64encode(hashlib.sha256(body).digest()).decode()


def stable_configuration(configuration):
    # Lambda changes RevisionId as an asynchronous code update settles. Compare
    # the actual configuration instead of treating its transient revision as a
    # permanent lock. RuntimeVersionConfig is AWS-selected for code updates.
    volatile = {
        "CodeSha256", "CodeSize", "RevisionId", "LastModified",
        "LastUpdateStatus", "LastUpdateStatusReason", "LastUpdateStatusReasonCode",
        "State", "StateReason", "StateReasonCode", "RuntimeVersionConfig",
        "ResponseMetadata",  # SDK request IDs/headers are transport metadata.
    }
    return {k: v for k, v in configuration.items() if k not in volatile}


def configuration_digest(configuration):
    return hashlib.sha256(encode(stable_configuration(configuration))).hexdigest()


def configuration_evidence(configuration):
    # Hash whole fields, including Environment: never persist credential values
    # or individual low-entropy environment values in the deployment journal.
    return {
        key: hashlib.sha256(encode(value)).hexdigest()
        for key, value in stable_configuration(configuration).items()
    }


def select_targets(manifest, target):
    validate_manifest(manifest)
    if target == "all":
        return manifest
    if target not in {"github", "gitlab"}:
        raise AssertionError("Unadmitted webhook target")
    selected = [item for item in manifest["targets"] if item["artifact"] == target + ".zip"]
    if len(selected) != 1:
        raise AssertionError("Target must select one committed manifest entry")
    return {**manifest, "targets": selected}


def inspect_configuration(manifest, source_sha, run_id, s3, lambdas, receipt_path):
    """Read through the protected identity without claiming a deployment journal."""
    validate_manifest(manifest)
    if not re.fullmatch(r"[a-f0-9]{40}", source_sha) or not re.fullmatch(r"[0-9]+", run_id):
        raise AssertionError("Invalid inspection identity")
    journal = Receipt(s3, "adp-terraform-state-" + manifest["account_id"],
                      f"{manifest['archive_prefix']}/diagnostics/{source_sha}/{run_id}.json", receipt_path)
    results = []
    for target in manifest["targets"]:
        configuration = lambdas.get_function_configuration(FunctionName=target["function_arn"])
        if configuration["Role"] != target["execution_role"]:
            raise AssertionError("Execution role drift during inspection")
        error = configuration.get("Environment", {}).get("Error")
        # AWS authorization diagnostics are private evidence, never console
        # output. No environment variables, code download URL or credentials.
        results.append({"function": target["function_arn"],
                        "configuration_fields": configuration_evidence(configuration),
                        "environment_readable": not bool(error), "environment_error": error})
    journal.data = {"source_sha": source_sha, "run_id": run_id,
                    "inspection_only": True, "results": results}
    journal.save()
    return journal.data


def deploy(
    manifest, artifacts, source_sha, run_id, s3, lambdas, receipt_path, sleep=time.sleep
):
    validate_manifest(manifest)
    if not (re.fullmatch(r"[a-f0-9]{40}", source_sha)):
        raise AssertionError()
    if not (re.fullmatch(r"[0-9]+", run_id)):
        raise AssertionError()
    bucket = "adp-terraform-state-" + manifest["account_id"]
    prefix = manifest["archive_prefix"]
    # A source commit has one deployment journal; a new workflow run cannot replay it.
    journal = Receipt(s3, bucket, f"{prefix}/receipts/{source_sha}.json", receipt_path)
    prepared = []
    for target in manifest["targets"]:
        body, digest = archive(Path(artifacts) / target["artifact"])
        prepared.append((target, body, digest))
    journal.data = {
        "source_sha": source_sha,
        "run_id": run_id,
        "manifest_sha256": hashlib.sha256(encode(manifest)).hexdigest(),
        "complete": False,
        "operations": [],
    }
    journal.save()
    for target, body, digest in prepared:
        operation = {"target": target, "code_sha256": digest, "upload_intent": True}
        journal.data["operations"].append(operation)
        journal.save()
        key = f"{prefix}/sources/{source_sha}/{hashlib.sha256(body).hexdigest()}-{target['artifact']}"
        upload = s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            IfNoneMatch="*",
            Metadata={"commit": source_sha},
        )
        version = upload.get("VersionId")
        if not (version not in (None, "", "null")):
            raise AssertionError("Versioned code archive required")
        operation["source"] = {"bucket": bucket, "key": key, "version": version}
        journal.save()
        current = lambdas.get_function_configuration(
            FunctionName=target["function_arn"]
        )
        if not (current["Role"] == target["execution_role"]):
            raise AssertionError("Execution role drift before update")
        if not (
            current.get("RevisionId")
            and current.get("LastUpdateStatus") == "Successful"
        ):
            raise AssertionError()
        operation["before"] = {
            k: current[k] for k in ("Role", "RevisionId", "CodeSha256")
        }
        expected_configuration = configuration_digest(current)
        operation["configuration_sha256"] = expected_configuration
        operation["configuration_fields"] = configuration_evidence(current)
        if current.get("Environment", {}).get("Error"):
            operation["environment_error_code"] = current["Environment"]["Error"].get("ErrorCode")
            journal.save()
            raise AssertionError("Lambda environment is unreadable; reconcile access before update")
        operation["update_intent"] = True
        journal.save()
        # No Publish, alias change, role/configuration update, retry or fallback.
        updated = lambdas.update_function_code(
            FunctionName=target["function_arn"],
            S3Bucket=bucket,
            S3Key=key,
            S3ObjectVersion=version,
            RevisionId=current["RevisionId"],
            Publish=False,
        )
        if not (
            updated["Role"] == target["execution_role"]
            and updated["CodeSha256"] == digest
        ):
            raise AssertionError()
        if not (updated.get("RevisionId")):
            raise AssertionError("Missing update revision")
        operation["update_response"] = {
            k: updated[k] for k in ("Role", "RevisionId", "CodeSha256")
        }
        journal.save()
        settled_revision = None
        for attempt in range(60):
            final = lambdas.get_function_configuration(
                FunctionName=target["function_arn"]
            )
            if not (
                final["Role"] == target["execution_role"]
                and final["CodeSha256"] == digest
            ):
                raise AssertionError("Code or role drift")
            if configuration_digest(final) != expected_configuration:
                operation["observed_configuration_fields"] = configuration_evidence(final)
                operation["changed_configuration_fields"] = sorted(
                    key for key in operation["configuration_fields"].keys() | operation["observed_configuration_fields"].keys()
                    if operation["configuration_fields"].get(key) != operation["observed_configuration_fields"].get(key)
                )
                operation["environment_error_code"] = final.get("Environment", {}).get("Error", {}).get("ErrorCode")
                journal.save()
                raise AssertionError("Configuration drift during code update")
            if not final.get("RevisionId"):
                raise AssertionError("Missing settled revision")
            if not (final["LastUpdateStatus"] in ("InProgress", "Successful")):
                raise AssertionError("Lambda update failed")
            if final["LastUpdateStatus"] == "Successful":
                if settled_revision is not None:
                    if final["RevisionId"] != settled_revision:
                        raise AssertionError("Concurrent revision change after completion")
                    break
                settled_revision = final["RevisionId"]
            elif settled_revision is not None:
                raise AssertionError("Concurrent update after completion")
            sleep(5)
        else:
            raise AssertionError(
                "Update timeout; reconcile saved intent without replay"
            )
        operation["settled_revision"] = settled_revision
        operation["verified"] = True
        journal.save()
    journal.data["complete"] = True
    journal.save()
    return journal.data


def validate_execution_context(environment):
    if not (
        environment["GITHUB_REF"] == "refs/heads/main"
        and environment["GITHUB_EVENT_NAME"] in {"workflow_dispatch", "workflow_call", "push"}
    ):
        raise AssertionError("Webhook code delivery requires main and a trusted event")
    if environment["GITHUB_RUN_ATTEMPT"] != "1":
        raise AssertionError("No workflow replay")


def main():
    import boto3
    from botocore.config import Config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--target", choices=("all", "github", "gitlab"), default="all")
    parser.add_argument("--inspect", action="store_true", help="Read configuration; do not deploy or claim its source journal")
    args = parser.parse_args()
    validate_execution_context(os.environ)
    manifest = select_targets(json.loads(Path(args.manifest).read_text()), args.target)
    validate_manifest(manifest)
    session = boto3.Session(region_name=manifest["region"])
    config = Config(
        connect_timeout=10, read_timeout=30, retries={"total_max_attempts": 1}
    )
    identity = session.client("sts", config=config).get_caller_identity()
    if not (identity["Account"] == manifest["account_id"]):
        raise AssertionError()
    if not (
        re.fullmatch(
            rf"arn:aws:sts::{manifest['account_id']}:assumed-role/adp-[a-z0-9-]+-trusted-webhook-code/webhook-code-[0-9]+-1",
            identity["Arn"],
        )
    ):
        raise AssertionError()
    if args.inspect:
        inspect_configuration(
            manifest, os.environ["GITHUB_SHA"], os.environ["GITHUB_RUN_ID"],
            session.client("s3", config=config), session.client("lambda", config=config), args.receipt,
        )
        return
    deploy(
        manifest,
        args.artifacts,
        os.environ["GITHUB_SHA"],
        os.environ["GITHUB_RUN_ID"],
        session.client("s3", config=config),
        session.client("lambda", config=config),
        args.receipt,
    )


if __name__ == "__main__":
    main()
