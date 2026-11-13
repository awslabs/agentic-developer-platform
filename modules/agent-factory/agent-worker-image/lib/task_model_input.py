"""One ephemeral, bounded model input per authenticated child attempt.

No durable/provider operation is allocated until commit; a host crash discards
only uncommitted bytes. The gateway owns all model claims and unknown outcomes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time

from lib.task_protocol import TaskProtocolError, validate_child_frame

POLICY = {"version": 1, "max_request_bytes": 1048576, "chunk_bytes": 32768}


class ModelInputTransfer:
    def __init__(self, policy, *, clock=time.monotonic):
        if policy is not None and (
            not isinstance(policy, dict)
            or policy != POLICY
            or any(type(value) is not int for value in policy.values())
        ):
            raise TaskProtocolError("model input policy is not supported")
        self.policy, self.clock = policy, clock
        self.active = None
        self.used = set()

    def clear(self):
        self.active = None

    def check_deadline(self):
        if self.active is not None and self.clock() >= self.active["deadline"]:
            self.clear()
            raise TaskProtocolError("model input transfer expired")

    def accept(self, frame):
        if self.policy is None:
            raise TaskProtocolError("model input transfer is not admitted")
        self.check_deadline()
        if self.active is None:
            if frame["sequence"] != 1 or frame["turn_id"] in self.used or len(self.used) >= 1000:
                raise TaskProtocolError("model input transfer is duplicate or out of order")
            # Validate quota before allocating; do not reserve based on chunk text.
            if not 1 <= frame["total_bytes"] <= self.policy["max_request_bytes"]:
                raise TaskProtocolError("model logical input quota exceeded")
            self.used.add(frame["turn_id"])
            self.active = {
                "turn_id": frame["turn_id"],
                "total_bytes": frame["total_bytes"],
                "content_sha256": frame["content_sha256"],
                "sequence": 1,
                "offset": 0,
                "bytes": bytearray(frame["total_bytes"]),
                "deadline": self.clock() + 30,
                "complete": False,
            }
        current = self.active
        if current["complete"] or any(
            frame[key] != current[key]
            for key in ("turn_id", "total_bytes", "content_sha256", "sequence")
        ):
            raise TaskProtocolError("model input transfer binding changed")
        try:
            data = base64.b64decode(frame["data_base64"], validate=True)
        except (binascii.Error, ValueError):
            raise TaskProtocolError("model input chunk is invalid base64") from None
        remaining = current["total_bytes"] - current["offset"]
        if (
            base64.b64encode(data).decode() != frame["data_base64"]
            or len(data) != min(32768, remaining)
            or frame["last"] != (len(data) == remaining)
        ):
            raise TaskProtocolError("model input chunk size or final marker differs")
        current["bytes"][current["offset"] : current["offset"] + len(data)] = data
        current["offset"] += len(data)
        current["sequence"] += 1
        if frame["last"]:
            if hashlib.sha256(current["bytes"]).hexdigest() != current["content_sha256"]:
                raise TaskProtocolError("model input transfer digest mismatch")
            current["complete"] = True

    def commit(self, frame):
        self.check_deadline()
        current = self.active
        if (
            self.policy is None
            or current is None
            or not current["complete"]
            or frame["turn_id"] != current["turn_id"]
            or frame["responses_transfer"]
            != {key: current[key] for key in ("content_sha256", "total_bytes")}
        ):
            raise TaskProtocolError("model input transfer is incomplete or foreign")
        try:

            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate JSON field")
                    result[key] = value
                return result

            request = json.loads(current["bytes"].decode("utf-8"), object_pairs_hook=unique)
        except (ValueError, UnicodeDecodeError):
            raise TaskProtocolError("model input transfer is not UTF-8 JSON") from None
        expanded = {key: value for key, value in frame.items() if key != "responses_transfer"}
        expanded["responses_request"] = request
        validate_child_frame(expanded, frame["task_id"], model_input_transport=True)
        self.clear()
        return expanded
