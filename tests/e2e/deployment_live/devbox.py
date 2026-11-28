"""Normal owner Start/Open, managed SSH/Codex, Crew UI reply and Stop.

The configured box belongs exclusively to the test identity. No replacement,
workspace deletion, budget change or operator SSM command is used.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
from urllib.parse import urlsplit

from .common import command, module, poll, require


def shell_probe(marker):
    require(re.fullmatch(r"live-[0-9]+", marker), "invalid_shell_marker")
    return f"""set +x
umask 077
test "$(id -un)" = ec2-user || exit 91
test "$(type -t codex)" = function || exit 92
test -n "${{ADP_CREW_RUN_ID:-}}" || exit 93
command adp --version >/dev/null || exit 94
command codex --version >/dev/null || exit 95
printf '\\nADP_LIVE_HOST_RUN=%s\\n' "$ADP_CREW_RUN_ID"
codex exec --json --skip-git-repo-check --sandbox read-only \\
  -c 'approval_policy="never"' -c 'web_search="disabled"' \\
  -c 'model_providers.adp-shell.request_max_retries=0' \\
  -c 'model_providers.adp-shell.stream_max_retries=0' \\
  'Reply with exactly pong-{marker}. Do not use tools.'
adp_live_exit=$?
printf '\\nADP_LIVE_EXIT=%s\\n' "$adp_live_exit"
exit "$adp_live_exit"
"""


def ssh_proxy():
    """Use the same short-lived owner grant/EIC/SSM transport as adp devbox."""
    box, key = sys.argv[2:4]
    cli = module("adp-devbox")
    cli.key_path = lambda requested: Path(key) if requested == box else None
    cli.proxy(box)


class Devbox:
    def __init__(self, context):
        self.c = context
        self.config = context.target["devbox"]
        self.box_id = self.config["box_id"]
        self.path = "/cloud-desktops/" + self.box_id

    def box(self):
        value = self.c.api.request("GET", self.path)
        require(value["desktop_id"] == self.box_id, "devbox_identity_changed")
        generation = self.c.journal.value.get("devbox.generation")
        require(generation is None or value["machine_generation"] == generation, "devbox_generation_changed")
        return value

    def preflight(self):
        listing = self.c.api.request("GET", "/cloud-desktops")["items"]
        require(len([b for b in listing if b["status"] != "released"]) == 1, "dedicated_owner_box_not_unique")
        box = self.box()
        policy = self.c.api.request("GET", "/admin/organizations/" + self.c.target["owner"]["org_id"] + "/dev-box-policy")
        require(policy["max_lease_minutes"] <= self.config["max_lease_minutes"], "devbox_lease_exceeds_test_bound")
        if self.c.mode in {"run", "preflight"}:
            require(box["observed_state"] == "stopped", "test_box_must_start_stopped")
        self.c.journal.record("devbox.generation", box["machine_generation"])
        self.c.journal.record("devbox.initial_state", box["observed_state"])
    def operation(self, action):
        key = self.c.qualification + "-" + action
        require(action in {"start", "stop"}, "unsupported_devbox_lifecycle_action")
        require(action != "start" or self.c.mode == "run", "start_not_allowed_during_recovery")
        generation = self.box()["machine_generation"]
        request = {"desktop_id": self.box_id, "generation": generation, "action": action,
                   "idempotency_key": key, "body": None}

        def submit():
            require(self.box()["machine_generation"] == generation, "devbox_generation_changed")
            return self.c.api.request("POST", self.path + "/" + action, None,
                                      extra_headers={"Idempotency-Key": key})

        # The canonical route returns the existing receipt for this exact key and
        # request digest before changing state. Recovery never chooses a new key;
        # only Stop may use this receipt lookup in a restored workflow.
        response = self.c.journal.once("devbox." + action, request, submit,
            reconcile=(lambda _: submit()) if action == "stop" else None)
        require(response["desktop_id"] == self.box_id, "devbox_operation_identity_changed")

        def read():
            result = self.c.api.request("GET", self.path + "/operations/" + response["operation_id"])
            self.box()
            require(result["desktop_id"] == self.box_id and result["operation_id"] == response["operation_id"],
                    "devbox_operation_identity_changed")
            require(result["status"] != "failed", "devbox_operation_failed")
            return result if result["status"] == "succeeded" else None

        poll(read, seconds=min(self.config["timeout_seconds"], 900))
        return response

    def enroll(self):
        def key_ready():
            try:
                return self.c.api.request("GET", self.path + "/host-enrollment-key")
            except self.c.common.CliError as error:
                if error.status_code == 409:
                    return None
                raise

        key = poll(key_ready, seconds=420)
        pem = base64.b64decode(key["public_key_b64"], validate=True)
        require(hashlib.sha256(pem).hexdigest() == key["public_key_digest"]
                and key["generation"] == self.box()["machine_generation"], "devbox_host_key_changed")
        # Challenge and sealed bytes are never journaled. A lost enrollment response
        # remains attempted, requiring readback rather than another challenge.
        def enrollment():
            approval = self.c.api.request("POST", self.path + "/host-enrollment",
                                         {"public_key_digest": key["public_key_digest"]})
            descriptor = os.memfd_create("devbox-test-public-key")
            try:
                os.write(descriptor, pem)
                import subprocess
                reply = subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", f"/proc/self/fd/{descriptor}",
                                        "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256",
                                        "-pkeyopt", "rsa_mgf1_md:sha256"], input=approval["challenge"].encode(),
                                       capture_output=True, pass_fds=(descriptor,), timeout=30)
            finally:
                os.close(descriptor)
            require(reply.returncode == 0 and len(reply.stdout) == 384, "host_enrollment_seal_failed")
            self.c.api.request("POST", self.path + "/host-enrollment/" + approval["device_id"] + "/sealed",
                               {"ciphertext_b64": base64.b64encode(reply.stdout).decode()})
            return {"public_key_digest": key["public_key_digest"], "device_id": approval["device_id"]}

        self.c.journal.once("devbox.enroll", {"key": key["public_key_digest"]}, enrollment)

    def run(self):
        self.operation("start")
        poll(lambda: self.box()["observed_state"] == "running", seconds=600)
        if self.box()["host_binding"] == "none":
            self.enroll()

        def ready():
            try:
                target = self.c.api.request("GET", "/crew/target")
            except self.c.common.CliError as error:
                if error.status_code in {404, 409}:
                    return None
                raise
            lease = target.get("lease", {})
            require(lease.get("target_ref") == self.box_id and lease.get("target_kind") == "ec2-instance"
                    and lease.get("generation") == self.box()["machine_generation"], "crew_target_mismatch")
            return target if target.get("health") == "ready" else None

        target = poll(ready, seconds=600)
        images = [p for p in self.c.target["provenance"] if p["module"] == "devbox-image" and p["kind"] == "ami"]
        require(len(images) == 1, "devbox_image_provenance_missing")
        instance = self.c.client("ec2").describe_instances(InstanceIds=[target["host_instance_ref"]])["Reservations"][0]["Instances"][0]
        require(instance["InstanceId"] == target["host_instance_ref"] and instance["ImageId"] == images[0]["artifact"],
                "running_devbox_image_not_qualified")
        self.c.journal.record("devbox.runtime_image", {"instance_id": instance["InstanceId"], "ami": instance["ImageId"]})
        self.c.journal.record("devbox.target", {"instance": target["host_instance_ref"],
                                               "run_id": target["host_run_id"], "lease": {
                                                   k: target["lease"][k] for k in ("target_kind", "target_ref", "generation")}})
        self.c.journal.record("devbox.usage_before", self.c.api.request("GET", "/crew/model-usage/" + target["host_run_id"]))
        self.c.journal.once("devbox.crew", {"marker": self.c.qualification}, self.crew)
        self.c.journal.once("devbox.codex", {"marker": self.c.qualification}, self.codex)
        self.c.journal.record("devbox.assertions", {"start": True, "crew_dashboard_reply": True,
                               "managed_ssh_codex_reply": True, "adp_cli_installed": True})

    def codex(self):
        key = self.c.auth_root / "ssh" / "key"
        cli = module("adp-devbox")
        cli.key_path = lambda _: key
        cli.ensure_key(self.box_id)
        proxy = shlex.join([sys.executable, "-m", "tests.e2e.deployment_live.devbox", "proxy", self.box_id, str(key)])
        output = command(["ssh", "-tt", "-i", str(key), "-o", "IdentitiesOnly=yes",
                          "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                          "-o", "UserKnownHostsFile=" + str(key.parent / "known_hosts"),
                          "-o", "ProxyCommand=" + proxy, "ec2-user@" + self.box_id, "bash", "-il"],
                         data=shell_probe(self.c.qualification).encode(), timeout=300)
        # JSON result proves a model reply, unlike the echoed input in a PTY.
        events = []
        for line in output.decode(errors="replace").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
        replies = [e.get("item", {}).get("text") for e in events if e.get("type") == "item.completed"
                   and e.get("item", {}).get("type") == "agent_message"]
        require(replies == ["pong-" + self.c.qualification], "managed_codex_reply_not_verified")
        require(b"ADP_LIVE_EXIT=0" in output, "managed_codex_exit_not_verified")
        return {"reply": replies[0], "output_sha256": hashlib.sha256(output).hexdigest(), "submissions": 1}

    def crew(self):
        from playwright.sync_api import sync_playwright

        ticket = self.c.api.request("POST", "/crew/handoff-ticket")
        parsed = urlsplit(ticket["handoff_url"])
        require(parsed.scheme + "://" + parsed.netloc == self.config["crew_origin"]
                and parsed.path == "/crew/handoff", "crew_handoff_origin_mismatch")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(ticket["handoff_url"], wait_until="domcontentloaded")
                require(urlsplit(page.url).netloc == parsed.netloc, "crew_redirect_origin_changed")
                composer = page.locator('textarea[data-composer-input][aria-label="Message input"]')
                composer.wait_for(timeout=90000)
                marker = "pong-crew-" + self.c.qualification
                composer.fill("Reply with exactly " + marker + ". Do not use tools.")
                composer.press("Enter")  # One native Send, including when the reply is lost.
                page.get_by_text(marker, exact=True).last.wait_for(timeout=180000)
                # Read the native transcript; a visible echoed prompt cannot satisfy this.
                value = page.evaluate("""async () => {
                    const r = await fetch('/api/chat/slots', {redirect:'error'});
                    if (!r.ok) throw new Error('slots');
                    return await r.json();
                }""")
                require(isinstance(value, list) and len(value) == 1 and not value[0].get("running"),
                        "crew_test_slot_not_unique_or_not_idle")
                slot = value[0]["key"]
                detail = page.evaluate("""async slot => {
                    const r = await fetch('/api/chat/slots/' + encodeURIComponent(slot), {redirect:'error'});
                    if (!r.ok) throw new Error('slot'); return await r.json();
                }""", slot)
                messages = detail.get("messages", [])
                require(any(m.get("role") == "assistant" and m.get("content") == marker for m in messages),
                        "crew_assistant_reply_missing")
                return {"slot": slot, "reply": marker, "submissions": 1, "browser": "playwright_native_crew_ui"}
            finally:
                browser.close()

    def observe(self):
        self.box()
        require(self.c.journal.value.get("devbox.assertions"), "devbox_acceptance_incomplete_no_prompt_replay")

    def cleanup(self):
        if "devbox.start" in self.c.journal.value["operations"]:
            box = self.box()
            if box["observed_state"] == "stopped" and box["desired_state"] != "stopped":
                # A lost Start reply can leave a still-stopped instance with an
                # admitted start. Wait for that original transition; don't claim
                # cleanup while it can subsequently start in the background.
                poll(lambda: self.box()["observed_state"] == "running"
                     or self.box()["desired_state"] == "stopped", seconds=600)
                box = self.box()
            if box["observed_state"] != "stopped" or "devbox.stop" in self.c.journal.value["operations"]:
                self.operation("stop")
            poll(lambda: self.box()["observed_state"] == "stopped", seconds=600)
            target = self.c.journal.value.get("devbox.target")
            if target:
                instance = self.c.client("ec2").describe_instances(InstanceIds=[target["instance"]])["Reservations"][0]["Instances"][0]
                require(instance["State"]["Name"] == "stopped", "devbox_provider_not_stopped")
                before = self.c.journal.value.get("devbox.usage_before", [])
                def settled():
                    rows = self.c.api.request("GET", "/crew/model-usage/" + target["run_id"])
                    fresh = [r for r in rows if r not in before]
                    require(all(r["generation"] == self.c.journal.value["devbox.generation"] for r in rows),
                            "devbox_usage_generation_changed")
                    if not fresh or any(r["status"] == "pending" for r in fresh):
                        return None
                    require(all(r["status"] == "confirmed" and r.get("usage") for r in fresh),
                            "devbox_usage_not_confirmed")
                    return rows
                if "devbox.crew" in self.c.journal.value["operations"]:
                    self.c.journal.record("devbox.usage_after", poll(settled, seconds=180))
        self.c.journal.record("devbox.cleanup", "stopped_workspace_retained")


if __name__ == "__main__":
    require(sys.argv[1] == "proxy", "invalid_devbox_helper")
    ssh_proxy()
