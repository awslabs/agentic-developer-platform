"""Bounded ordinary AWS reads for operator-only stopped-response recovery."""

import asyncio
import gzip
import io
import json
import re
from datetime import datetime

from src.agentauth.task_logged_messages_recovery import validate_logged_messages
from src.agentauth.task_logged_response_recovery import validate_logged_response


class AwsLoggedResponseEvidence:
    validate = staticmethod(validate_logged_response)
    allow_inline_input = False

    def __init__(self, session, *, account, region, log_group, input_bucket, provider_request_id):
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", provider_request_id):
            raise ValueError("Exact provider request UUID is required")
        self.session, self.account, self.region = session, account, region
        self.log_group, self.input_bucket, self.request_id = log_group, input_bucket, provider_request_id

    async def read(self, operation, grant):
        return await asyncio.to_thread(self._read, operation, grant)

    def _read(self, operation, grant):
        if self.session.client("sts", region_name=self.region).get_caller_identity()["Account"] != self.account:
            raise ValueError("Recovery AWS reader account differs")
        claimed = datetime.fromisoformat(operation["claimed_at"].replace("Z", "+00:00"))
        milliseconds = int(claimed.timestamp() * 1000)
        logs = self.session.client("logs", region_name=self.region)
        args = dict(
            logGroupName=self.log_group,
            startTime=milliseconds - 1000,
            endTime=milliseconds + 121000,
            filterPattern='{ $.requestId = "' + self.request_id + '" }',
            limit=20,
        )
        events = []
        tokens = set()
        for _ in range(10):
            page = logs.filter_log_events(**args)
            events.extend(page.get("events", []))
            if len(events) > 1:
                raise ValueError("Provider log evidence is not singular")
            token = page.get("nextToken")
            if not token:
                break
            if token in tokens:
                raise ValueError("Provider log pagination does not advance")
            tokens.add(token)
            args["nextToken"] = token
        else:
            raise ValueError("Provider log inventory is incomplete")
        if len(events) != 1 or len(events[0]["message"].encode()) > 262144:
            raise ValueError("Exact bounded provider log is unavailable")
        event = json.loads(events[0]["message"])
        if event.get("requestId") != self.request_id:
            raise ValueError("Provider log request ID differs")
        inline = event.get("input", {}).get("inputBodyJson")
        if self.allow_inline_input and isinstance(inline, dict):
            if len(json.dumps(inline).encode()) > 65536 or event["input"].get("inputBodyS3Path"):
                raise ValueError("Logged inline request is oversized or ambiguous")
            proof = self.validate(operation, grant, event, inline, account=self.account, region=self.region)
            return {**proof, "provenance": {"log_group": self.log_group, "event_id": events[0]["eventId"], "input_source": "cloudwatch_inline"}}
        prefix = f"large-data/AWSLogs/{self.account}/BedrockModelInvocationLogs/{self.region}/"
        location = event.get("input", {}).get("inputBodyS3Path", "")
        bucket_prefix = "s3://" + self.input_bucket + "/"
        key = location.removeprefix(bucket_prefix)
        if not location.startswith(bucket_prefix) or not re.fullmatch(
            re.escape(prefix) + r"\d{4}/\d{2}/\d{2}/\d{2}/data/" + re.escape(self.request_id) + r"_input.json.gz", key
        ):
            raise ValueError("Logged input is outside the reviewed account, bucket or request")
        response = self.session.client("s3", region_name=self.region).get_object(Bucket=self.input_bucket, Key=key)
        body = response["Body"]
        try:
            compressed = body.read(1048577)
        finally:
            body.close()
        if len(compressed) > 1048576:
            raise ValueError("Logged request compressed bound exceeded")
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as decoded:
            raw = decoded.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("Logged request decoded bound exceeded")
        proof = self.validate(operation, grant, event, json.loads(raw), account=self.account, region=self.region)
        return {
            **proof,
            "provenance": {
                "log_group": self.log_group,
                "event_id": events[0]["eventId"],
                "input_bucket": self.input_bucket,
                "input_key": key,
                "input_version": response.get("VersionId"),
            },
        }


class AwsLoggedMessagesEvidence(AwsLoggedResponseEvidence):
    """The text contract accepts bounded inline input from the original AWS log."""

    validate = staticmethod(validate_logged_messages)
    allow_inline_input = True
