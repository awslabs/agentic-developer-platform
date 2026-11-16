#!/usr/bin/env python3
"""Read original candidate evidence and write a private, inert catalog proposal.

Uses only Product GET, STS identity, Lambda/EKS metadata, Kubernetes GET and S3
HEAD/version GET. Never assumes roles, invokes Lambda, changes configuration,
starts a native session, or publishes a qualification catalog.
"""

import argparse
import asyncio
import base64
import json
import os
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
import httpx

from l5_services.adapters.transform import isolation_probe
from l5_services.adapters.transform.artifacts import TransformArtifacts
from l5_services.adapters.transform.kubernetes import TransformKubernetesAPI
from l5_services.adapters.transform.pod_isolation import validate_node, validate_pod
from l5_services.adapters.transform.qualification_candidate import CONTROLS, CandidatePins, digest
from l5_services.adapters.transform.qualification_proposal import CandidateProposalReader, require, target_scope
from l5_services.adapters.transform.verification import _timestamp
from qualification_transform_isolation import pod_manifest as isolation_manifest, verified_result


class CandidateEvidence:
    def __init__(self, selection, session, *, clock=None):
        self.selection, self.session = selection, session
        self.clock = clock or (lambda: datetime.now(UTC))
        self.receipts = []
        self.bounds = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1})
        self.s3 = session.client("s3", config=self.bounds)
        self.artifacts = TransformArtifacts(self.s3, selection["artifact_bucket"], clock=self.clock)

    async def exact(self, reference, *, maximum=32 * 1024 * 1024):
        require(set(reference) >= {"bucket", "key", "version", "sha256"}
                and all(isinstance(reference[key], str) and reference[key] for key in ("bucket", "key", "version", "sha256"))
                and reference["version"] != "null" and re.fullmatch(r"[a-f0-9]{64}", reference["sha256"]),
                "immutable object reference missing")
        result = await asyncio.to_thread(self.s3.get_object, Bucket=reference["bucket"],
                                         Key=reference["key"], VersionId=reference["version"])
        try:
            require(type(result.get("ContentLength")) is int and 0 <= result["ContentLength"] <= maximum
                    and result.get("VersionId") == reference["version"], "object version or bound differs")
            raw = await asyncio.to_thread(result["Body"].read, result["ContentLength"] + 1)
        finally:
            result["Body"].close()
        require(len(raw) == result["ContentLength"] and sha256(raw).hexdigest() == reference["sha256"]
                and ("bytes" not in reference or type(reference["bytes"]) is int and len(raw) == reference["bytes"]),
                "object content differs")
        receipt = {key: reference[key] for key in ("bucket", "key", "version", "sha256")}
        receipt["bytes"] = len(raw)
        if receipt not in self.receipts:
            self.receipts.append(receipt)
        return raw

    async def artifact(self, reference, authority):
        await authority.revalidate()
        # Ordinary artifact reader enforces the original operation's private
        # prefix, version, byte/hash bounds and current retention.
        raw = await self.artifacts.read(reference=reference, authority=authority)
        encoded = reference["artifact_id"].removeprefix("tf-artifact-")
        key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        receipt = {"bucket": self.selection["artifact_bucket"], "key": key,
                   **{field: reference[field] for field in ("version", "sha256", "bytes")}}
        if receipt not in self.receipts:
            self.receipts.append(receipt)
        return raw

    async def checkpoint(self, name, authority):
        await authority.revalidate()
        key = self.artifacts._checkpoint_key(name, authority)
        bucket = self.selection["artifact_bucket"]
        head = await asyncio.to_thread(self.s3.head_object, Bucket=bucket, Key=key)
        expiry = _timestamp(head.get("Metadata", {}).get("expires-at"))
        require(expiry is not None and expiry > self.clock(), "checkpoint retention expired")
        reference = {"bucket": bucket, "key": key, "version": head.get("VersionId"),
                     "sha256": head.get("Metadata", {}).get("sha256"), "bytes": head.get("ContentLength")}
        # Discover once, then read that exact actual version. Never accept an
        # unversioned latest response as the retained review receipt.
        raw = await self.exact(reference)
        authority.assert_current()
        return json.loads(raw)

    async def source_artifact(self, reference, authority):
        await authority.revalidate()
        require(isinstance(reference.get("artifact_id"), str)
                and reference["artifact_id"].startswith("products/source-snapshots/"), "source object prefix differs")
        raw = await self.exact({"bucket": self.selection["source_bucket"], "key": reference["artifact_id"],
                                **{field: reference[field] for field in ("version", "sha256", "bytes")}})
        authority.assert_current()
        return raw

    async def installed(self, *, selected):
        expected = self.selection["installed"]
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
        candidate = json.loads(await self.exact(self.selection["candidate_reference"], maximum=1024 * 1024))
        pins = CandidatePins.model_validate(candidate["pins"]).model_dump()
        expiry = _timestamp(candidate.get("expires_at"))
        require(candidate.get("schema") == "transform-operator-candidate/v1"
                and candidate.get("native_qualified") is False
                and candidate.get("scope") == self.selection["scope"] == target_scope(selected["scope"])
                and expiry is not None and expiry > self.clock()
                and pins == selected["pins"] and candidate.get("transform_test_policy") == selected["transform_test_policy"]
                and candidate["isolation"].get("node_name") == pins["node_name"]
                and candidate["isolation"].get("node_uid") == pins["node_uid"]
                and digest(candidate["isolation"]) == pins["isolation_sha256"], "protected candidate differs")
        for field in ("provider_image", "check_image", "node_name", "node_uid"):
            require(environment.get("L5_TRANSFORM_" + field.upper()) == pins[field], "worker pins differ")
        require(environment.get("L5_TRANSFORM_ARTIFACT_BUCKET") == self.selection["artifact_bucket"], "artifact bucket differs")
        cluster = (await asyncio.to_thread(self.session.client("eks", config=self.bounds).describe_cluster,
                                          name=environment["L5_TRANSFORM_CLUSTER_NAME"]))["cluster"]
        require(cluster.get("arn") == expected["cluster_arn"] and cluster.get("status") == "ACTIVE"
                and cluster.get("endpoint") == environment["L5_TRANSFORM_CLUSTER_ENDPOINT"]
                and cluster["certificateAuthority"]["data"] == environment["L5_TRANSFORM_CLUSTER_CA"], "cluster differs")
        api = TransformKubernetesAPI(endpoint=cluster["endpoint"], cluster=environment["L5_TRANSFORM_CLUSTER_NAME"],
                                     ca=cluster["certificateAuthority"]["data"], region=expected["region"])
        try:
            node = await asyncio.to_thread(api.request, "GET", "/api/v1/nodes/" + pins["node_name"],
                                            maximum=65536, timeout_seconds=2)
            admitted_node = validate_node(node, name=pins["node_name"], uid=pins["node_uid"])
            require(not node["metadata"].get("deletionTimestamp") and any(
                item.get("type") == "Ready" and item.get("status") == "True" for item in node["status"]["conditions"]),
                "current node unavailable")
            namespace = environment["L5_TRANSFORM_CHECK_NAMESPACE"]
            require(namespace != environment["L5_TRANSFORM_PROVIDER_NAMESPACE"], "check namespace shares provider identity")
            policy = await asyncio.to_thread(api.request, "GET",
                f"/apis/networking.k8s.io/v1/namespaces/{namespace}/networkpolicies/deny-all", maximum=65536, timeout_seconds=2)
            require(policy["metadata"].get("uid") and not policy["metadata"].get("deletionTimestamp")
                    and policy["spec"].get("podSelector") == {}
                    and sorted(policy["spec"].get("policyTypes", [])) == ["Egress", "Ingress"]
                    and not policy["spec"].get("ingress") and not policy["spec"].get("egress"), "check network policy differs")
            probes = candidate["isolation"]["probes"]
            require(len(probes) == 2 and {item["kind"] for item in probes} == {"provider", "check"}, "isolation probes missing")
            for probe in probes:
                envelope = json.loads(await self.exact(self.selection["isolation_outputs"][probe["kind"]], maximum=1024 * 1024))
                verify_isolation(probe, envelope, pins, namespace, admitted_node)
            # Stable, meaningful metadata only. Heartbeat/resourceVersion changes
            # do not change node identity, installation pins or policy semantics.
            return {"candidate": candidate, "candidate_reference_sha256": digest(self.selection["candidate_reference"]),
                    "worker_revision": current["RevisionId"],
                    "worker_code_sha256": current["CodeSha256"], "cluster_arn": cluster["arn"],
                    "node": {"name": pins["node_name"], "uid": pins["node_uid"],
                             "labels": node["metadata"]["labels"], "spec": node["spec"]},
                    "policy": {"uid": policy["metadata"]["uid"], "spec": policy["spec"]}}
        finally:
            api.client.close()


def verify_isolation(probe, envelope, pins, namespace, node):
    program_hash = sha256(Path(isolation_probe.__file__).read_bytes()).hexdigest()
    raw = envelope["output"].encode()
    value = json.loads(raw)
    selection = {key: value[key] for key in ("protocol", "nonce", "program_sha256", "control_addresses")}
    verified_result(raw, selection)
    require(selection["protocol"] == isolation_probe.PROTOCOL and selection["program_sha256"] == program_hash
            and probe.get("program_sha256") == program_hash and set(probe.get("observations", {})) == CONTROLS
            and all(item is True for item in probe["observations"].values())
            and probe.get("image") == pins[probe["kind"] + "_image"]
            and probe.get("command") == ["python", "-m", "l5_services.adapters.transform.isolation_probe"]
            and sha256(raw).hexdigest() == probe.get("output_sha256") == envelope.get("output_sha256")
            and envelope.get("kind") == probe["kind"], "raw isolation output differs from protected proof")
    pod = envelope["pod"]
    binding = pod["metadata"]["labels"].get("adp.dev/transform-isolation")
    require(isinstance(binding, str) and re.fullmatch(r"[a-f0-9]{40}", binding), "isolation owner missing")
    target = {"namespace": namespace, "node_name": pins["node_name"]}
    expected = isolation_manifest(target, probe["image"], pod["metadata"]["name"], "", selection, binding)
    expected["spec"]["containers"][0]["command"] = probe["command"] + [json.dumps(selection, sort_keys=True)]
    validate_pod(pod, expected, node=node)
    statuses = pod.get("status", {}).get("containerStatuses", [])
    require(pod["metadata"].get("uid") == probe["pod_uid"] and len(statuses) == 1
            and statuses[0].get("name") == "isolation" and statuses[0].get("restartCount") == 0
            and statuses[0].get("imageID", "").endswith(probe["image"].split("@", 1)[1])
            and type(statuses[0].get("state", {}).get("terminated", {}).get("exitCode")) is int
            and statuses[0]["state"]["terminated"]["exitCode"] == 0
            and _timestamp(statuses[0]["state"]["terminated"].get("startedAt")) is not None
            and _timestamp(statuses[0]["state"]["terminated"].get("finishedAt")) is not None,
            "original isolation Pod identity or completion differs")


async def propose(selection, token):
    endpoint = urlsplit(selection["api_base_url"])
    require(endpoint.scheme == "https" and endpoint.hostname and not endpoint.username
            and not endpoint.password and not endpoint.query and not endpoint.fragment, "API origin invalid")
    expected = selection["installed"]
    require(re.fullmatch(r"[0-9]{12}", expected["account_id"])
            and expected["worker_arn"] == f"arn:aws:lambda:{expected['region']}:{expected['account_id']}:function:{expected['worker_name']}"
            and expected["cluster_arn"].startswith(f"arn:aws:eks:{expected['region']}:{expected['account_id']}:cluster/"),
            "selected AWS target differs")
    session = boto3.Session(region_name=expected["region"])
    evidence = CandidateEvidence(selection, session)
    async with httpx.AsyncClient(base_url=selection["api_base_url"].rstrip("/") + "/",
                                headers={"Authorization": "Bearer " + token}, timeout=10) as client:
        return await CandidateProposalReader(client, evidence, selection["scope"], selection["operation_id"]).read()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        require(args.selection.stat().st_size <= 1024 * 1024, "selection exceeds bound")
        token = os.environ.get("ADP_TOKEN")
        require(isinstance(token, str) and token, "current owner token required in ADP_TOKEN")
        proposal = asyncio.run(propose(json.loads(args.selection.read_bytes()), token))
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(proposal, output, sort_keys=True, indent=2)
            output.write("\n")
        print("Candidate proposal retained; independent review and publication required; no normal Run admitted")
        return 0
    except Exception as error:
        # Provider/source/AWS errors can contain private identifiers or contents.
        print("Candidate proposal incomplete (" + type(error).__name__ + "); inspect original retained evidence")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
