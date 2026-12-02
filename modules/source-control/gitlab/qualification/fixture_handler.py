"""Restrict a real GitLab producer to one expiring, owner-selected fixture.

This filter never authenticates or publishes. The unchanged production handler
still verifies the native project token, human/event identity and producer STS
admission before it can send the gateway's canonical envelope to SQS.
"""

import base64
import json
import os
import time


def handler(event, context):
    try:
        if time.time() >= int(os.environ["FIXTURE_EXPIRES_AT"]):
            raise ValueError()
        raw = event.get("body", "")
        if not isinstance(raw, str) or len(raw) > 90_000:
            raise ValueError()
        raw = base64.b64decode(raw, validate=True).decode("utf-8") if event.get("isBase64Encoded") else raw
        if len(raw.encode()) > 65_536:
            raise ValueError()
        body = json.loads(raw)
        project, human, issue = (int(os.environ[name]) for name in ("FIXTURE_PROJECT_ID", "FIXTURE_HUMAN_ID", "FIXTURE_ISSUE_IID"))
        marker = os.environ["FIXTURE_NOTE_MARKER"]
        if (
            min(project, human, issue) < 1 or not marker
            or body.get("object_kind") != "note"
            or type(body.get("project", {}).get("id")) is not int or body["project"]["id"] != project
            or type(body.get("user", {}).get("id")) is not int or body["user"]["id"] != human
            or body["user"].get("bot") is True
            or body.get("object_attributes", {}).get("noteable_type") != "Issue"
            or type(body.get("issue", {}).get("iid")) is not int or body["issue"]["iid"] != issue
            or marker not in body["object_attributes"].get("note", "")
        ):
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError, UnicodeError):
        return {"statusCode": 403, "headers": {"Content-Type": "application/json"}, "body": '{"error":"fixture event refused"}'}
    from handler import handler as native_handler

    return native_handler(event, context)
