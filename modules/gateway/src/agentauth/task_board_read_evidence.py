"""Read exact reviewed tool sources from their original immutable ECR images.

CloudWatch identifies the stopped worker's image, independently of an operator's
local checkout. HTTP evidence identifies the Gateway implementation in service;
it is not treated as a receipt of the Task's lost output.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tarfile
import tempfile
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from uuid import UUID

import requests

from src.agentauth.task_board_read_recovery import CONTRACT, SOURCE_HASHES
from src.tasks.records import payload_digest

_MAX_LAYER_BYTES = 512 * 1024 * 1024
_MAX_EVENT_PAGES = 40
_MAX_EVENTS = 10000
_MAX_EVENT_BYTES = 16 * 1024 * 1024


def image_sources(ecr, *, image, account, region, expected):
    match = re.fullmatch(re.escape(f"{account}.dkr.ecr.{region}.amazonaws.com/") + r"([a-z0-9/_-]+)@sha256:([a-f0-9]{64})", image)
    if not match:
        raise ValueError("Historical image is not pinned to the selected account and region")
    repository, digest = match[1], "sha256:" + match[2]
    response = ecr.batch_get_image(repositoryName=repository, imageIds=[{"imageDigest": digest}])
    images = response.get("images", [])
    if response.get("failures") or len(images) != 1 or images[0].get("imageId", {}).get("imageDigest") != digest:
        raise ValueError("Historical image manifest is unavailable")
    raw = images[0]["imageManifest"].encode()
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Historical image manifest digest differs")
    layers = json.loads(raw).get("layers", [])
    if not 0 < len(layers) <= 128:
        raise ValueError("Historical image is not a bounded single-platform manifest")
    found, traversed, downloaded = {}, [], 0
    for layer in reversed(layers):
        if len(found) == len(expected):
            break
        layer_digest = layer.get("digest", "")
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", layer_digest) or not 0 < layer.get("size", 0) <= _MAX_LAYER_BYTES:
            raise ValueError("Historical source layer exceeds the verified bound")
        downloaded += layer["size"]
        if downloaded > 2 * 1024 * 1024 * 1024 or len(traversed) >= 32:
            raise ValueError("Historical source image traversal exceeds bound")
        response = ecr.get_download_url_for_layer(repositoryName=repository, layerDigest=layer_digest)
        url = response["downloadUrl"]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".amazonaws.com") or parsed.username or parsed.password:
            raise ValueError("Historical source layer download origin is invalid")
        with tempfile.TemporaryFile() as compressed, requests.Session() as session:
            session.trust_env = False
            with session.get(url, timeout=45, stream=True, allow_redirects=False) as download:
                download.raise_for_status()
                size, checksum = 0, hashlib.sha256()
                for chunk in download.iter_content(1024 * 1024):
                    size += len(chunk)
                    if size > layer["size"] or size > _MAX_LAYER_BYTES:
                        raise ValueError("Historical source layer size differs")
                    checksum.update(chunk)
                    compressed.write(chunk)
            if size != layer["size"] or "sha256:" + checksum.hexdigest() != layer_digest:
                raise ValueError("Historical source layer digest differs")
            compressed.seek(0)
            current, masked = {}, set()
            with tarfile.open(fileobj=compressed, mode="r|*") as archive:
                for index, member in enumerate(archive):
                    if index >= 100000:
                        raise ValueError("Historical source layer member inventory exceeds bound")
                    name = str(PurePosixPath(member.name.removeprefix("./").lstrip("/")))
                    if ".." in PurePosixPath(name).parts:
                        raise ValueError("Historical source layer contains an unsafe path")
                    for target in expected.keys() - found.keys():
                        parents = [str(parent) for parent in PurePosixPath(target).parents if str(parent) != "."]
                        whiteouts = {str(PurePosixPath(parent) / ".wh..wh..opq") for parent in parents}
                        whiteouts.update(str(PurePosixPath(value).parent / (".wh." + PurePosixPath(value).name)) for value in [target, *parents])
                        if name in whiteouts:
                            masked.add(target)
                        if name in parents and not member.isdir():
                            raise ValueError("Historical source path is shadowed or removed: " + name)
                        if name == target:
                            if name in current or not member.isfile() or not 0 < member.size <= 1024 * 1024:
                                raise ValueError("Historical source file is not a unique bounded regular file")
                            content = archive.extractfile(member).read(1024 * 1024 + 1)
                            current[name] = hashlib.sha256(content).hexdigest()
            # OCI whiteouts mask lower layers, never files supplied by the
            # current layer. Do not fall through an opaque directory to an old
            # reviewed source when this layer did not supply its replacement.
            if masked - current.keys():
                raise ValueError("Historical source path is removed: " + sorted(masked - current.keys())[0])
            found.update(current)
            traversed.append(layer_digest)
    if found != expected:
        raise ValueError("Historical image sources differ from the reviewed implementation")
    return {"image": image, "manifest_sha256": digest, "layers": traversed, "sources": found}


def _events(logs, group, *, start, end, needle):
    events, token, seen = {}, None, set()
    retained_bytes = 0
    for _ in range(_MAX_EVENT_PAGES):
        # FilterLogEvents may return partial or empty pages with a nextToken.
        # Use its native page size; the small response limit formerly exhausted
        # the call bound on a complete, otherwise bounded request inventory.
        args = {"logGroupName": group, "startTime": start, "endTime": end, "filterPattern": '"' + needle + '"', "limit": 10000}
        if token:
            args["nextToken"] = token
        page = logs.filter_log_events(**args)
        for event in page.get("events", []):
            if event["eventId"] in events:
                if events[event["eventId"]] != event:
                    raise ValueError("Historical duplicate event contents differ")
                continue
            if len(events) >= _MAX_EVENTS:
                raise ValueError("Historical event count exceeds bound")
            retained_bytes += len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode())
            if retained_bytes > _MAX_EVENT_BYTES:
                raise ValueError("Historical event bytes exceed bound")
            events[event["eventId"]] = event
        following = page.get("nextToken")
        if not following:
            return sorted(events.values(), key=lambda event: event["eventId"])
        if following in seen:
            raise ValueError("Historical event pagination did not progress")
        seen.add(following)
        token = following
    raise ValueError("Historical event inventory is incomplete")


def _envelope(event):
    envelope = json.loads(event["message"])
    try:
        value = json.loads(envelope["log"])
    except ValueError:
        value = {"message": envelope["log"]}
    if "log_processed" in envelope and envelope["log_processed"] != value:
        raise ValueError("Historical structured log differs from raw data")
    return value, envelope["kubernetes"]


class HistoricalBoardReadEvidence:
    def __init__(self, *, aws, account, region, log_group, gateway_request_id, worker_namespace, gateway_namespace):
        UUID(gateway_request_id)
        self.aws, self.account, self.region, self.group = aws, account, region, log_group
        self.request_id, self.worker_namespace, self.gateway_namespace = gateway_request_id, worker_namespace, gateway_namespace

    def _read(self, basis):
        if self.worker_namespace != basis["workload"]["namespace"]:
            raise ValueError("Historical worker namespace differs from the native Task grant")
        if self.aws.client("sts").get_caller_identity()["Account"] != self.account:
            raise ValueError("AWS account differs from selected target")
        task, tool = basis["task"], basis["tool"]
        stopped = datetime.fromisoformat(task["child_exit"]["stopped_at"].replace("Z", "+00:00"))
        start, end = int((stopped - timedelta(minutes=5)).timestamp() * 1000), int((stopped + timedelta(seconds=30)).timestamp() * 1000)
        logs = self.aws.client("logs", region_name=self.region)
        worker = _events(logs, self.group, start=start, end=end, needle=basis["workload"]["uid"])
        gateway = _events(logs, self.group, start=start, end=end, needle=self.request_id)
        if not worker or not gateway:
            raise ValueError("Historical implementation identity events are unavailable")
        worker_images = set()
        correlated = False
        for event in worker:
            value, pod = _envelope(event)
            if (
                pod.get("pod_id") != basis["workload"]["uid"]
                or pod.get("namespace_name") != self.worker_namespace
                or pod.get("container_name") != "agent-worker"
                or pod.get("pod_name") != basis["workload"]["name"]
            ):
                raise ValueError("Historical worker identity differs from native Task grant")
            worker_images.add(pod["container_hash"])
            correlated |= task["invocation_id"] in value.get("message", "") or task["task_id"] in value.get("message", "")
        if len(worker_images) != 1 or not correlated:
            raise ValueError("Historical worker Task/image correlation is ambiguous")
        requests_seen, gateway_images, gateway_pods = {}, set(), set()
        for event in gateway:
            value, pod = _envelope(event)
            if value.get("request_id") != self.request_id:
                raise ValueError("Historical Gateway request correlation differs")
            if pod.get("namespace_name") != self.gateway_namespace or pod.get("container_name") != "bedrockgateway":
                raise ValueError("Historical Gateway implementation identity differs")
            gateway_images.add(pod["container_hash"])
            gateway_pods.add(pod["pod_id"])
            if value.get("event") in {"request_start", "request_end"}:
                if value["event"] in requests_seen:
                    raise ValueError("Historical Gateway request boundary is ambiguous")
                requests_seen[value["event"]] = (event, value)
        if len(gateway_images) != 1 or len(gateway_pods) != 1 or set(requests_seen) != {"request_start", "request_end"}:
            raise ValueError("Historical Gateway request boundaries are incomplete")
        first, last = requests_seen["request_start"], requests_seen["request_end"]
        if (
            any(value.get("path") != "/internal/v1/agent/task/artifact" or value.get("method") != "POST" for _, value in (first, last))
            or last[1].get("status_code") != 200
            or first[0]["timestamp"] > last[0]["timestamp"]
        ):
            raise ValueError("Historical Gateway route contract differs")
        claimed = datetime.fromisoformat(tool["claimed_at"].replace("Z", "+00:00")).timestamp() * 1000
        completed = datetime.fromisoformat(tool["completed_at"].replace("Z", "+00:00")).timestamp() * 1000
        if not claimed <= first[0]["timestamp"] <= last[0]["timestamp"] < completed + 1000:
            raise ValueError("Historical Gateway implementation was not observed during this read window")
        ecr = self.aws.client("ecr", region_name=self.region)
        provenance = {}
        for kind, image in (("worker", next(iter(worker_images))), ("gateway", next(iter(gateway_images)))):
            paths = {
                ("app/lib/" if kind == "worker" else "app/src/tasks/") + key.split("/")[1]: digest
                for key, digest in SOURCE_HASHES.items()
                if key.startswith(kind + "/")
            }
            provenance[kind] = image_sources(ecr, image=image, account=self.account, region=self.region, expected=paths)
        return {
            "contract": CONTRACT,
            "sources": SOURCE_HASHES,
            "basis_sha256": payload_digest(basis),
            "mutable_effect": "none",
            "output": "unavailable",
            "replay_permitted": False,
            "image_provenance": provenance,
            "request_evidence": {
                "log_group": self.group,
                "gateway_request_id": self.request_id,
                "http_receipt_attributed_to_task": False,
                "events": [
                    {"id": event["eventId"], "stream": event["logStreamName"], "sha256": hashlib.sha256(event["message"].encode()).hexdigest()}
                    for event in worker + gateway
                ],
            },
        }

    async def read(self, basis):
        return await asyncio.to_thread(self._read, basis)
