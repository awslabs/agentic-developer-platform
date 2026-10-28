"""Run isolated recovery through owner-supplied action and independent readback endpoints."""

import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from qualification import load_manifest, verify_release
from recovery import validate_recovery, verify_recovery
from selector import HTTPReader, authorize, save_evidence

ACTIONS = ("launch", "logout", "revoke", "inject_fault", "submit", "restart_worker", "cleanup_routes")
READBACKS = ("routes", "route_owners", "route_inventory", "spaces", "sessions",
             "provider_calls", "work")


def authorize_recovery(manifest, source_sha, evidence_dir, *, now=None):
    directory = authorize(manifest, source_sha, evidence_dir, scenario="recovery", now=now)
    recovery = validate_recovery(manifest)
    actions = recovery.get("action_channels", {})
    readbacks = recovery.get("readback_channels", {})
    if not isinstance(actions, dict) or set(actions) != set(ACTIONS) or not isinstance(readbacks, dict) or set(readbacks) != set(READBACKS):
        raise ValueError("recovery requires explicit action and independent readback channels")
    tokens = {os.environ[channel["token_env"]] for channel in manifest["readback_channels"].values()}
    for channels in (actions, readbacks):
        for name, channel in channels.items():
            if not isinstance(channel, dict) or channel.get("source") != name:
                raise ValueError("recovery channel does not name its authorized source")
            address = urlsplit(channel.get("url", ""))
            token_env = channel.get("token_env", "")
            if (address.scheme != "https" or not address.hostname or address.username or address.password
                    or address.query or address.fragment or not re.fullmatch(r"[A-Z][A-Z0-9_]+", token_env)
                    or not os.environ.get(token_env)):
                raise ValueError("recovery channels require private HTTPS endpoints and credentials")
            tokens.add(os.environ[token_env])
    if len(tokens) != len(ACTIONS) + len(READBACKS) + 4:
        raise ValueError("action, readback and release credentials must be mutually independent")
    for user in recovery["users"]:
        if (not re.fullmatch(r"[A-Z][A-Z0-9_]+", user["credential_ref"])
                or not os.environ.get(user["credential_ref"])
                or os.environ[user["credential_ref"]] in tokens):
            raise ValueError("two real users need separate private session credentials")
    if os.environ[recovery["users"][0]["credential_ref"]] == os.environ[recovery["users"][1]["credential_ref"]]:
        raise ValueError("two users cannot share a session credential")
    return directory


class HTTPRecoveryTarget:
    def __init__(self, manifest, directory, *, deadline, max_requests):
        import httpx
        self.client = httpx.Client(timeout=15, follow_redirects=False)
        self.httpx = httpx
        self.actions = manifest["recovery"]["action_channels"]
        self.readbacks = manifest["recovery"]["readback_channels"]
        self.run_id = manifest["authorization"]["run_id"]
        self.target = manifest["target_ref"]
        self.deadline = deadline
        self.max_requests = max_requests
        self.calls = 0
        self.cleanup_grace = manifest["recovery"]["bounds"]["cleanup_grace_seconds"]
        self.cleanup_phase = False
        self.binding_id = manifest["recovery"]["binding_id"]
        self.journal = os.open(directory / f"devops-{self.run_id}-recovery.jsonl",
                               os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)

    def close(self):
        self.client.close()
        os.close(self.journal)

    def _journal(self, operation, phase, receipt):
        entry = {"operation": operation, "phase": phase, "receipt": receipt,
                 "run_id": self.run_id, "at": datetime.now(UTC).isoformat()}
        os.write(self.journal, (json.dumps(entry, sort_keys=True) + "\n").encode())
        os.fsync(self.journal)

    def _request(self, channel, body, *, action=False, token_env=None, receipt=None):
        self.calls += 1
        if action and channel == "cleanup_routes":
            self.cleanup_phase = True
        remaining = (self.deadline + (self.cleanup_grace if self.cleanup_phase else 0)) - time.monotonic()
        if (remaining <= 0 or self.calls > self.max_requests
                or (not self.cleanup_phase and self.calls >= self.max_requests - 4)):
            raise ValueError("recovery request exceeded authorized deadline or reserved cleanup bound")
        selected = (self.actions if action else self.readbacks)[channel]
        token = (None if token_env == "NO_AUTH" else "invalid"
                 if token_env == "INVALID_AUTH" else os.environ[token_env or selected["token_env"]])
        payload = {"target_ref": self.target, "qualification_run_id": self.run_id, **body}
        if action:
            self._journal(channel, "prepared", receipt)
        try:
            with self.client.stream("POST" if action else "GET", selected["url"],
                                    json=payload if action else None,
                                    params=None if action else {"selection": json.dumps(payload, sort_keys=True)},
                                    headers={**({"Authorization": "Bearer " + token} if token else {}),
                                             **({"Idempotency-Key": receipt} if receipt else {})},
                                    timeout=min(remaining, 15)) as response:
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > 1024 * 1024:
                        raise ValueError("recovery readback is oversized")
                status = response.status_code
                if status == 204 and not content:
                    observation = {}
                else:
                    observation = json.loads(content)
        except self.httpx.TimeoutException as error:
            if action:
                self._journal(channel, "uncertain", receipt)
                raise TimeoutError("uncertain recovery action; reconcile private journal") from error
            raise
        if (not isinstance(observation, dict)
                or ((not action or status != 204) and
                    (observation.get("target_ref") != self.target
                     or observation.get("qualification_run_id") != self.run_id))
                or status >= 500
                or 300 <= status < 400):
            raise ValueError("recovery response is unavailable, redirected or foreign")
        if action:
            self._journal(channel, "acknowledged", receipt)
        return status, observation.get("observation", {})

    def _read(self, channel, **selection):
        status, data = self._request(channel, selection)
        if status != 200:
            raise ValueError("independent recovery readback unavailable")
        return data

    def _act(self, channel, selection, *, credential=None, receipt=None):
        status, data = self._request(channel, selection, action=True, token_env=credential, receipt=receipt)
        return status, data

    def launch(self, credential, scope, kind, attempt_ref):
        selected_credential = ("NO_AUTH" if kind == "missing" else
                               "INVALID_AUTH" if kind == "invalid" else credential)
        status, data = self._act("launch", {"scope": scope, "binding_id": self.binding_id,
                                            "case": kind, "attempt_ref": attempt_ref},
                                  credential=selected_credential)
        if status == 200:
            if (data.get("binding_id") != self.binding_id or not data.get("expires_at")):
                raise ValueError("authorized native launch lacks a scoped handoff")
            return {"status": 200, "scope": scope}
        result = {"status": status}
        if data.get("launch_url") or data.get("native_session") or data.get("scope"):
            result["native_session"] = "unexpected disclosure"
        return result

    def logout(self, credential):
        if self._act("logout", {"binding_id": self.binding_id}, credential=credential)[0] != 204:
            raise ValueError("logout was not confirmed")

    def revoke(self, credential):
        if self._act("revoke", {"binding_id": self.binding_id}, credential=credential)[0] != 204:
            raise ValueError("membership revocation was not confirmed")

    def inject_fault(self, fault, scope, receipt):
        if self._act("inject_fault", {"fault": fault, "scope": scope}, receipt=receipt)[0] != 204:
            raise ValueError("scoped fault was not armed")

    def submit(self, scope, fault, receipt):
        if self._act("submit", {"fault": fault, "scope": scope}, receipt=receipt)[0] not in {200, 202}:
            raise ValueError("native work was not submitted")

    def restart_worker(self, fault):
        if self._act("restart_worker", {"fault": fault})[0] != 204:
            raise ValueError("isolated worker restart was not confirmed")

    def cleanup_routes(self, scope, routes):
        if self._act("cleanup_routes", {"scope": scope, "routes": routes})[0] != 204:
            raise ValueError("owned route cleanup was not confirmed")

    def read_routes(self, scope, routes):
        return self._read("routes", scope=scope, routes=routes)

    def read_route_owners(self, scope, routes):
        return self._read("route_owners", scope=scope, routes=routes)

    def read_route_inventory(self, scope):
        return self._read("route_inventory", scope=scope)

    def read_spaces(self, scope):
        return self._read("spaces", scope=scope)

    def read_sessions(self, scope):
        return self._read("sessions", scope=scope)

    def read_provider_calls(self, attempt_ref):
        return self._read("provider_calls", attempt_ref=attempt_ref)

    def read_work(self, scope, receipt):
        return self._read("work", scope=scope, receipt=receipt)


def qualify_recovery(source_sha, manifest_path, evidence_dir, *, target_factory=HTTPRecoveryTarget,
                     release_reader_factory=HTTPReader, now=None):
    manifest = load_manifest(manifest_path)
    directory = authorize_recovery(manifest, source_sha, evidence_dir, now=now)
    recovery = manifest["recovery"]
    reader = release_reader_factory(manifest, deadline=time.monotonic() + recovery["bounds"]["deadline_seconds"],
                                    max_requests=4)
    try:
        verify_release(manifest, reader, now=now,
                       qualification_run_id=manifest["authorization"]["run_id"])
    finally:
        reader.close()
    target = target_factory(manifest, directory,
                            deadline=time.monotonic() + recovery["bounds"]["deadline_seconds"],
                            max_requests=recovery["bounds"]["max_requests"])
    try:
        result = verify_recovery(manifest, target, target)
        result["authorization_run_id"] = manifest["authorization"]["run_id"]
        save_evidence(directory, result["authorization_run_id"], "recovery", result)
        return result["authorization_run_id"]
    finally:
        target.close()
