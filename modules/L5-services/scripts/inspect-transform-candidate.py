#!/usr/bin/env python3
"""GET-only original candidate inspection; no provider send, cleanup or settlement."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
import httpx

from l5_services.adapters.transform.kubernetes import TransformKubernetesAPI
from l5_services.adapters.transform.provider_endpoint import TransformProviderEndpoint
from l5_services.adapters.transform.qualification_proposal import require
from l5_services.adapters.transform.qualification_recovery import CandidateRecoveryReader


class RecoveryEvidence:
    def __init__(self, selection, session):
        self.selection, self.session = selection, session
        self.bounds = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1})
        self.api = None

    async def installation(self, selected):
        expected, pins = self.selection["installed"], selected["pins"]
        identity = await asyncio.to_thread(self.session.client("sts", config=self.bounds).get_caller_identity)
        require(identity.get("Account") == expected["account_id"], "AWS account differs")
        current = await asyncio.to_thread(self.session.client("lambda", config=self.bounds).get_function_configuration,
                                          FunctionName=expected["worker_name"])
        require(current.get("FunctionArn") == expected["worker_arn"]
                and current.get("CodeSha256") == expected["worker_code_sha256"]
                and current.get("RevisionId") == expected["worker_revision"]
                and current.get("Role") == expected["worker_role_arn"]
                and current.get("State") == "Active" and current.get("LastUpdateStatus") == "Successful"
                and current.get("Handler") == "l5_services.workers.execution.lambda_handler"
                and current.get("Runtime") == "python3.12" and not current.get("Layers"), "installed worker differs")
        environment = current["Environment"]["Variables"]
        require(environment.get("L5_WORKER_FACTORY") == "l5_services.runtime_transform:factory"
                and environment.get("L5_SERVICE_ID") == "transform"
                and not any(key.startswith(("AWS_LAMBDA_EXEC_WRAPPER", "PYTHONPATH")) for key in environment),
                "worker factory differs")
        require(all(environment.get("L5_TRANSFORM_" + field.upper()) == pins[field]
                    for field in ("provider_image", "check_image", "node_name", "node_uid")), "worker pins differ")
        cluster = (await asyncio.to_thread(self.session.client("eks", config=self.bounds).describe_cluster,
                                          name=environment["L5_TRANSFORM_CLUSTER_NAME"]))["cluster"]
        require(cluster.get("arn") == expected["cluster_arn"] and cluster.get("status") == "ACTIVE"
                and cluster.get("name") == environment["L5_TRANSFORM_CLUSTER_NAME"]
                and cluster.get("endpoint") == environment["L5_TRANSFORM_CLUSTER_ENDPOINT"]
                and cluster["certificateAuthority"]["data"] == environment["L5_TRANSFORM_CLUSTER_CA"], "cluster differs")
        if self.api is None:
            self.api = TransformKubernetesAPI(endpoint=cluster["endpoint"], cluster=environment["L5_TRANSFORM_CLUSTER_NAME"],
                ca=cluster["certificateAuthority"]["data"], region=expected["region"])
        endpoint = environment.get("L5_TRANSFORM_PROVIDER_ENDPOINT_REF")
        provider_environment = []
        if endpoint is not None:
            endpoint = TransformProviderEndpoint.from_installed(endpoint, region=expected["region"],
                                                                 provider_image=pins["provider_image"])
            provider_environment = [{"name": "L5_TRANSFORM_PROVIDER_ENDPOINT_REF", "value": endpoint.as_json()},
                                    {"name": "L5_TRANSFORM_PROVIDER_IMAGE", "value": pins["provider_image"]}]
        uid = self.selection["original_executor_uid"]
        require(isinstance(uid, str) and uid, "original executor UID required from retained evidence")
        # Retain exactly the validated identity, not boto3 response metadata such
        # as createdAt (a datetime) in the canonical JSON evidence digest.
        cluster_identity = {key: cluster[key] for key in ("arn", "name", "status", "endpoint")}
        cluster_identity["certificateAuthority"] = {"data": cluster["certificateAuthority"]["data"]}
        return {"worker_revision": current["RevisionId"], "worker_code_sha256": current["CodeSha256"],
                "cluster": cluster_identity, "namespace": environment["L5_TRANSFORM_PROVIDER_NAMESPACE"],
                "provider_environment": provider_environment, "original_executor_uid": uid}

    async def read(self, path, *, raw, maximum):
        require(self.api is not None, "installed read target unavailable")
        kwargs = {"params": {"container": "provider", "limitBytes": maximum}} if raw else {}
        return await asyncio.to_thread(self.api.request, "GET", path, raw=raw, maximum=maximum, timeout_seconds=2, **kwargs)

    def close(self):
        if self.api is not None:
            self.api.client.close()


async def inspect(selection, token):
    endpoint = urlsplit(selection["api_base_url"])
    require(endpoint.scheme == "https" and endpoint.hostname and not endpoint.username
            and not endpoint.password and not endpoint.query and not endpoint.fragment, "API origin invalid")
    expected = selection["installed"]
    require(expected["worker_arn"] == f"arn:aws:lambda:{expected['region']}:{expected['account_id']}:function:{expected['worker_name']}"
            and expected["cluster_arn"].startswith(f"arn:aws:eks:{expected['region']}:{expected['account_id']}:cluster/"),
            "selected AWS target differs")
    evidence = RecoveryEvidence(selection, boto3.Session(region_name=expected["region"]))
    try:
        async with httpx.AsyncClient(base_url=selection["api_base_url"].rstrip("/") + "/",
                                    headers={"Authorization": "Bearer " + token}, timeout=10) as client:
            return await CandidateRecoveryReader(client, evidence, selection["scope"], selection["operation_id"]).read()
    finally:
        evidence.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        require(args.selection.stat().st_size <= 1024 * 1024, "selection exceeds bound")
        token = os.environ.get("ADP_TOKEN")
        require(isinstance(token, str) and token, "current owner token required in ADP_TOKEN")
        result = asyncio.run(inspect(json.loads(args.selection.read_bytes()), token))
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(result, output, sort_keys=True, indent=2)
            output.write("\n")
        print("Original candidate evidence retained; native state unchanged; no replacement or cleanup authorized")
        return 0
    except Exception as error:
        print("Candidate inspection incomplete (" + type(error).__name__ + "); original native state remains unchanged")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
