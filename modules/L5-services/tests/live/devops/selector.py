"""Owner-authorized, bounded live readback entry point; never creates a target."""

import json
import os
import re
import stat
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from qualification import MATRIX, ROOT, load_manifest, timestamp, verify_release
from ingress_policy import read_ingress_policy, validate_policy_scope
from journey_driver import drive_journeys, validate_driver, verify_driven_journeys


CHANNELS = ("release", "ingress", "capabilities", "journeys")


def authorize(manifest, source_sha, evidence_dir, *, scenario="journeys", now=None):
    permission = manifest.get("authorization", {})
    now = now or datetime.now(UTC)
    expires_at = timestamp(permission.get("expires_at"))
    if (permission.get("source_sha") != source_sha or source_sha != manifest["release"]["source_sha"]
            or not isinstance(permission.get("scenarios"), list)
            or scenario not in permission["scenarios"]
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", permission.get("run_id", ""))
            or not now < expires_at <= now + timedelta(hours=24)):
        raise ValueError("current owner authorization must pin this run and reviewed source")
    directory = Path(evidence_dir)
    if (not directory.is_absolute() or directory.is_relative_to(ROOT) or not directory.is_dir()
            or directory.is_symlink() or directory.resolve().is_relative_to(ROOT)
            or directory.stat().st_mode & 0o077):
        raise ValueError("attempt evidence needs a pre-existing private directory outside the checkout")
    limits = manifest.get("limits", {})
    capabilities = {item["id"] for item in json.loads(MATRIX.read_text())["capabilities"]}
    if not isinstance(limits, dict) or set(limits) != capabilities:
        raise ValueError("all committed capabilities need per-capability bounds")
    for limit in limits.values():
        try:
            spend = Decimal(str(limit["max_spend_usd"]))
        except (KeyError, TypeError, InvalidOperation):
            raise ValueError("every native capability needs a positive spend allocation") from None
        if (not spend.is_finite() or spend <= 0
                or type(limit.get("max_requests")) is not int or not 1 <= limit["max_requests"] <= 50
                or type(limit.get("deadline_seconds")) is not int
                or not 30 <= limit["deadline_seconds"] <= 900):
            raise ValueError("every capability needs bounded spend, requests and time")
    channels = manifest.get("readback_channels", {})
    if not isinstance(channels, dict) or set(channels) != set(CHANNELS):
        raise ValueError("four independent target readback channels are required")
    selected_tokens = []
    for name, channel in channels.items():
        if not isinstance(channel, dict) or channel.get("source") != name:
            raise ValueError("readback channel does not name its independent source")
        parsed = urlsplit(channel.get("url", ""))
        token_env = channel.get("token_env", "")
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not re.fullmatch(r"[A-Z][A-Z0-9_]+", token_env)
                or not os.environ.get(token_env)):
            raise ValueError("readbacks require private HTTPS endpoints and independent credentials")
        selected_tokens.append(os.environ[token_env])
    if len(set(selected_tokens)) != len(CHANNELS):
        raise ValueError("independent readback channels must not share credentials")
    return directory


class HTTPReader:
    def __init__(self, manifest, *, deadline, max_requests):
        import httpx
        self.client = httpx.Client(timeout=15, follow_redirects=False)
        self.channels = manifest["readback_channels"]
        self.deadline = deadline
        self.max_requests = max_requests
        self.calls = 0

    def close(self):
        self.client.close()

    def _fetch(self, channel, target):
        self.calls += 1
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.calls > self.max_requests:
            raise ValueError("readback exceeded its authorized request or time bound")
        selected = self.channels[channel]
        with self.client.stream("GET", selected["url"], params={"target_ref": target},
                                headers={"Authorization": "Bearer " + os.environ[selected["token_env"]]},
                                timeout=min(remaining, 15)) as response:
            if response.status_code != 200:
                raise ValueError("independent readback unavailable")
            content = bytearray()
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > 1024 * 1024:
                    raise ValueError("independent readback oversized")
        body = json.loads(content)
        if not isinstance(body, dict) or body.get("target_ref") != target:
            raise ValueError("readback returned a foreign target")
        return body.get("observation")

    def read_release(self, target):
        return self._fetch("release", target)

    def read_ingress(self, target):
        return self._fetch("ingress", target)

    def read_capabilities(self, target):
        return self._fetch("capabilities", target)

    def read_journeys(self, target):
        return self._fetch("journeys", target)


def qualify_journeys(source_sha, manifest_path, evidence_dir, *, reader_factory=HTTPReader,
                     policy_reader=read_ingress_policy, journey_runner=drive_journeys, now=None):
    manifest = load_manifest(manifest_path)
    directory = authorize(manifest, source_sha, evidence_dir, now=now)
    validate_policy_scope(manifest)
    validate_driver(manifest)
    run_id = manifest["authorization"]["run_id"]
    if ((directory / f"devops-{run_id}-journey-actions.jsonl").exists()
            or (directory / f"devops-{run_id}-journeys.json").exists()):
        raise FileExistsError("first-party attempt already exists; reconcile before a new run")
    budget = max(limit["deadline_seconds"] for limit in manifest["limits"].values())
    requests = sum(limit["max_requests"] for limit in manifest["limits"].values())
    deadline = time.monotonic() + budget
    policy = policy_reader(manifest, deadline=deadline, max_requests=requests)
    if (not isinstance(policy, dict) or policy.get("function_urls") != []
            or policy.get("public_launchers") != [] or not policy.get("verified_functions")
            or policy.get("aws_account") != manifest["ingress_policy"]["account_id"]):
        raise ValueError("independent deployed ingress policy was not verified")
    reader = reader_factory(manifest, deadline=deadline, max_requests=requests)
    try:
        driven = journey_runner(manifest, directory, deadline=deadline)
        result = verify_release(manifest, reader, now=now, qualification_run_id=run_id)
        verify_driven_journeys(manifest, result["journeys"], driven)
        result["driven_journeys"] = driven
        result["ingress_policy"] = policy
        result["live_checks"]["sso-gateway-only-ingress"] = {**result["ingress"], "aws_policy": policy}
        result["authorization_run_id"] = manifest["authorization"]["run_id"]
        save_evidence(directory, result["authorization_run_id"], "journeys", result)
        return result["authorization_run_id"]
    finally:
        reader.close()


def save_evidence(directory, run_id, scenario, result):
    descriptor = os.open(directory / f"devops-{run_id}-{scenario}.json",
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as evidence:
        if not stat.S_ISREG(os.fstat(evidence.fileno()).st_mode):
            raise ValueError("attempt evidence must be a private regular file")
        json.dump(result, evidence, sort_keys=True)
        evidence.flush()
        os.fsync(evidence.fileno())
