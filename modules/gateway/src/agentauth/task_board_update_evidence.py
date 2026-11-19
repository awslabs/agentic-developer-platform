"""Independent immutable-image proof for one historical rejected board batch.

The HTTP request establishes which reviewed implementation served the window.
It is explicitly not attributed to the Task and does not prove no effect; the
closed native Task, complete board/report history and atomic source contract do.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from uuid import UUID

from src.agentauth.task_board_read_evidence import _envelope, _events, image_sources
from src.agentauth.task_board_update_recovery import ARTIFACT_CONTRACT, CONTRACT, SCHEMA_CONTRACT, VALIDATION_CONTRACT, _time, contract_sources
from src.tasks.records import payload_digest


class HistoricalBoardUpdateEvidence:
    def __init__(self, *, aws, account, region, log_group, gateway_request_id, worker_namespace, gateway_namespace, worker_image, gateway_image):
        UUID(gateway_request_id)
        self.aws, self.account, self.region, self.group = aws, account, region, log_group
        self.request_id, self.worker_namespace, self.gateway_namespace = gateway_request_id, worker_namespace, gateway_namespace
        self.images = {"worker": worker_image, "gateway": gateway_image}

    def _read(self, basis):
        contract = basis.get("contract", CONTRACT)
        sources = contract_sources(contract)
        if self.worker_namespace != basis["workload"]["namespace"]:
            raise ValueError("Historical worker namespace differs from the stopped grant")
        if self.aws.client("sts").get_caller_identity()["Account"] != self.account:
            raise ValueError("AWS account differs from selected target")
        task, tool = basis["task"], basis["tool"]
        stopped = _time(task["child_exit"]["stopped_at"])
        start, end = int((stopped - timedelta(minutes=5)).timestamp() * 1000), int((stopped + timedelta(seconds=30)).timestamp() * 1000)
        logs = self.aws.client("logs", region_name=self.region)
        worker = _events(logs, self.group, start=start, end=end, needle=basis["workload"]["uid"])
        gateway = _events(logs, self.group, start=start, end=end, needle=self.request_id)
        if not worker or not gateway:
            raise ValueError("Historical implementation identity events are unavailable")
        correlated = False
        for event in worker:
            value, pod = _envelope(event)
            if (
                pod.get("pod_id") != basis["workload"]["uid"]
                or pod.get("namespace_name") != self.worker_namespace
                or pod.get("container_name") != "agent-worker"
                or pod.get("pod_name") != basis["workload"]["name"]
                or pod.get("container_hash") != self.images["worker"]
            ):
                raise ValueError("Historical worker identity or image differs from the stopped grant")
            correlated |= task["invocation_id"] in value.get("message", "") or task["task_id"] in value.get("message", "")
        if not correlated:
            raise ValueError("Historical worker Task/image correlation is unavailable")
        boundaries, pods = {}, set()
        for event in gateway:
            value, pod = _envelope(event)
            if (
                value.get("request_id") != self.request_id
                or pod.get("namespace_name") != self.gateway_namespace
                or pod.get("container_name") != "bedrockgateway"
                or pod.get("container_hash") != self.images["gateway"]
                or not pod.get("pod_id")
            ):
                raise ValueError("Historical Gateway implementation identity differs")
            pods.add(pod["pod_id"])
            if value.get("event") in {"request_start", "request_end"}:
                if value["event"] in boundaries:
                    raise ValueError("Historical Gateway request boundary is ambiguous")
                boundaries[value["event"]] = (event, value)
        if len(pods) != 1 or set(boundaries) != {"request_start", "request_end"}:
            raise ValueError("Historical Gateway request boundaries are incomplete")
        first, last = boundaries["request_start"], boundaries["request_end"]
        claimed = _time(tool["claimed_at"]).timestamp() * 1000
        completed = _time(tool["completed_at"]).timestamp() * 1000
        if (
            any(value.get("path") != "/internal/v1/agent/task/artifact" or value.get("method") != "POST" for _, value in (first, last))
            or last[1].get("status_code")
            != (200 if contract == VALIDATION_CONTRACT else 400 if contract in {SCHEMA_CONTRACT, ARTIFACT_CONTRACT} else 409)
            or not claimed <= first[0]["timestamp"] <= last[0]["timestamp"] < completed + 1000
        ):
            raise ValueError("Historical Gateway implementation was not observed in the rejected update window")
        ecr = self.aws.client("ecr", region_name=self.region)
        provenance = {
            kind: image_sources(ecr, image=image, account=self.account, region=self.region, expected=sources[kind])
            for kind, image in self.images.items()
        }

        def inventory(events):
            # Store a compact digest of complete native log identities. Operators
            # retain raw logs privately; do not embed an unbounded log in Dynamo.
            rows = [
                {"id": event["eventId"], "stream": event["logStreamName"], "sha256": hashlib.sha256(event["message"].encode()).hexdigest()}
                for event in events
            ]
            return {"count": len(rows), "sha256": payload_digest(rows)}

        return {
            "contract": contract,
            "sources": sources,
            "basis_sha256": payload_digest(basis),
            "mutable_effect": "none",
            "output": "unavailable",
            "replay_permitted": False,
            "image_provenance": provenance,
            "request_evidence": {
                "log_group": self.group,
                "gateway_request_id": self.request_id,
                "http_receipt_attributed_to_task": False,
                "worker": inventory(worker),
                "gateway": inventory(gateway),
            },
        }

    async def read(self, basis):
        return await asyncio.to_thread(self._read, basis)
