"""Reviewed owner command for adding one policy to an existing paused runtime."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re

from . import lifecycle_foundations, workspace_policy_extension as extension
from .config import MODULE, Refusal, digest, image, load, require, validate
from .lifecycle_worker import expected_binding, proof
from .runner import Installer, atomic, local_lock
from .runtime_maintenance import (
    api_pods,
    payload,
    read,
    runtime_digests,
    verify_rollout,
    verify_schema,
)

KIND = "workspace-policy-extension-command-v1"
PUBLICATION_KIND = "workspace-policy-publication-command-v1"
PLAN = "policy-extension-plan.json"

POLICY_PARSE = """
import json,sys
from workspace_provisioning.lifecycle_policy import policy_digest,select_policy
v=json.load(sys.stdin);p=v['policy'];o=v['org_id']
print(json.dumps({'default':policy_digest(select_policy(p,o)),
 'workspaces':{w:policy_digest(select_policy(p,o,w))
  for w in p.get('workspace_policies',{}).get(o,{})}}))
"""


def policy_compatibility(installer, value):
    """Parse the candidate using actual immutable packages, without authority."""
    from workspace_provisioning.lifecycle_policy import policy_digest, select_policy

    document = json.loads(value["new_configmap"]["data"]["lifecycle.json"])
    org = installer.env["org_id"]
    expected = {
        "default": policy_digest(select_policy(document, org)),
        "workspaces": {
            workspace: policy_digest(select_policy(document, org, workspace))
            for workspace in document.get("workspace_policies", {}).get(org, {})
        },
    }
    data = json.dumps({"policy": document, "org_id": org})
    pods = [
        p
        for p in api_pods(installer, value["before"]["api"])
        if p.get("status", {}).get("phase") == "Running"
        and not p["metadata"].get("deletionTimestamp")
    ]
    require(bool(pods), "An actual API pod is required for policy compatibility")
    observed = installer.json(
        installer.kube(
            "exec",
            "-i",
            pods[0]["metadata"]["name"],
            "-n",
            installer.env["namespace"],
            "-c",
            "superplane-api",
            "--",
            "python",
            "-B",
            "-c",
            POLICY_PARSE,
            data=data,
        )
    )
    require(observed == expected, "Installed API policy schema or digest differs")
    reference = image(installer.lock, "superplane-paid-worker")
    worker = installer.json(
        installer.commands.call(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=10001:10001",
                "--pids-limit=128",
                "--memory=512m",
                "--cpus=1",
                "--entrypoint=python",
                reference,
                "-B",
                "-c",
                POLICY_PARSE,
            ],
            data=data,
            timeout=installer.env["timeout_seconds"],
        )
    )
    require(worker == expected, "Installed worker policy schema or digest differs")
    return {
        "policy_digests": expected,
        "worker_image": reference,
        "worker_manifest_digests": runtime_digests(installer, reference),
    }


def source_revision(installer):
    revision = installer.commands.call(
        ["git", "-C", str(MODULE), "rev-parse", "HEAD"]
    ).stdout.strip()
    status = installer.commands.call(
        ["git", "-C", str(MODULE), "status", "--porcelain", "--untracked-files=normal"]
    ).stdout.strip()
    require(
        re.fullmatch(r"[a-f0-9]{40}", revision) and not status,
        "Policy extension requires an unmodified maintained checkout",
    )
    return revision


def installed_receipt(path, installer):
    raw = path.read_bytes()
    original = load(path)
    status = original.get("status")
    current_env = original.get("environment")
    if status == "workspace-policy-extension-complete":
        current_env = original.get("next_environment")
        require(
            original.get(extension.KEY, {}).get("next_environment_sha256")
            == digest(current_env),
            "Completed policy extension environment differs",
        )
    require(
        status
        in {"runtime-maintenance-complete", "workspace-policy-extension-complete"}
        and original.get(
            "runtime_maintenance"
            if status == "runtime-maintenance-complete"
            else extension.KEY,
            {},
        ).get("state")
        == "observed-paused"
        and not original.get("remote_lock")
        and not original.get("lock_attempt")
        and current_env == installer.env
        and original.get("release_lock") == installer.lock
        and original.get("release_id") == digest(installer.lock)
        and original.get("installation_id") == installer.owner
        and re.fullmatch(r"[a-f0-9]{16}", str(original.get("run_id", ""))),
        "A completed paused receipt from the original installation is required",
    )
    return {"path": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest()}


def publication_receipt(path, installer):
    """Bind an earlier inert publication; this never supplies preparation proof."""
    raw = path.read_bytes()
    bundle = load(path)
    receipt, command = bundle["receipt"], bundle["command"]
    value = command["extension"]
    journal = receipt.get(extension.PUBLICATION, {})
    require(
        command.get("kind") == PUBLICATION_KIND
        and receipt.get("status") == "workspace-policy-published-unconsumed"
        and journal.get("state") == "published-unconsumed"
        and journal.get("plan_sha256") == digest(value)
        and journal.get("configmap_uid")
        and receipt.get("command_plan_sha256") == digest(command)
        and receipt.get("reviewed_plan_sha256") == digest(value)
        and receipt.get("installation_id") == installer.owner
        and value.get("installation_id") == installer.owner
        and receipt.get("release_id") == digest(receipt.get("release_lock"))
        and value.get("environment_sha256") == digest(receipt.get("environment"))
        and value.get("release_sha256") == digest(receipt.get("release_lock"))
        and re.fullmatch(r"[a-f0-9]{16}", str(receipt.get("run_id", "")))
        and not receipt.get("remote_lock")
        and not receipt.get("lock_attempt"),
        "A completed unlocked original-owner policy publication is required",
    )
    require(
        value
        == extension.plan(
            receipt["environment"],
            receipt["release_lock"],
            value["before"],
            request_id=value["request_id"],
            workspace_id=value["workspace_id"],
            target_account=value.get("target_account"),
            policy_json=value["new_configmap"]["data"]["lifecycle.json"],
            configmap_name=value["new_configmap"]["metadata"]["name"],
        ),
        "Published policy exceeds its original closed scope",
    )
    return {
        "path": str(path.resolve()),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "configmap_uid": journal["configmap_uid"],
        "new_configmap": value["new_configmap"],
        "request_id": value["request_id"],
        "workspace_id": value["workspace_id"],
    }


def boundary(installer, command):
    require(
        source_revision(installer) == command["source_revision"]
        and installed_receipt(Path(command["installed_receipt"]["path"]), installer)
        == command["installed_receipt"],
        "Reviewed source or original installation receipt changed",
    )
    if command["kind"] == PUBLICATION_KIND:
        # This local observation is deliberately not native preparation proof.
        # Its only permitted effect is an unreferenced immutable ConfigMap.
        current = {
            "binding_sha256": digest(
                json.loads(
                    extension.snapshots(installer)["binding"]["data"]["binding.json"]
                )
            )
        }
    else:
        current = proof(installer, "prepared")
    require(
        current["binding_sha256"] == command["binding_sha256"],
        "Reviewed worker binding identity changed",
    )
    require(
        lifecycle_foundations.snapshot(installer) == command["foundations"],
        "Retained lifecycle policy, state or volume identity changed",
    )
    publication = command.get("publication")
    if publication:
        require(
            command["kind"] == KIND
            and publication_receipt(Path(publication["path"]), installer) == publication
            and publication["new_configmap"] == command["extension"]["new_configmap"]
            and publication["request_id"] == command["extension"]["request_id"]
            and publication["workspace_id"] == command["extension"]["workspace_id"],
            "Reviewed inert publication changed or belongs to another workspace",
        )
        extension.check_new_map(
            installer, publication["new_configmap"], publication["configmap_uid"]
        )
    return current


def prepare(
    installer, receipt, *, publish_only=False, publication_bundle=None, **arguments
):
    original = installed_receipt(receipt, installer)
    revision = source_revision(installer)
    require(
        not (publish_only and publication_bundle),
        "Publication cannot consume an earlier publication",
    )
    publication = (
        publication_receipt(publication_bundle, installer)
        if publication_bundle
        else None
    )
    value = extension.prepare(
        installer,
        published_uid=publication["configmap_uid"] if publication else None,
        **arguments,
    )
    primary = value["before"]["api"]["spec"]["template"]["spec"]
    command = {
        "kind": PUBLICATION_KIND if publish_only else KIND,
        "extension": value,
        "source_revision": revision,
        "installed_receipt": original,
        "binding_sha256": (
            digest(expected_binding(installer.env, installer.lock))
            if publish_only
            else proof(installer, "prepared")["binding_sha256"]
        ),
        "binding_scope": "local-installed-projection-only"
        if publish_only
        else "native-prepared",
        "database": verify_schema(installer, value["before"]["api"]),
        "foundations": lifecycle_foundations.snapshot(installer),
        "policy_compatibility": policy_compatibility(installer, value),
        "runtime_image_digests": {
            ref: runtime_digests(installer, ref)
            for ref in sorted({c["image"] for c in primary["containers"]})
        },
    }
    if publication:
        command["publication"] = publication
    verify_rollout(
        installer,
        {
            "after": [value["before"]["api"]],
            "runtime_image_digests": command["runtime_image_digests"],
        },
    )
    boundary(installer, command)
    # No running consumer or runtime projection can change during qualification.
    require(
        {key: payload(row) for key, row in extension.snapshots(installer).items()}
        == value["before"],
        "Installed runtime changed during policy preparation",
    )
    return command


def reviewed(installer, command, approved):
    require(
        command.get("kind") in {KIND, PUBLICATION_KIND} and digest(command) == approved,
        "Exact saved policy-extension command approval required",
    )
    value = command["extension"]
    require(
        value
        == extension.plan(
            installer.env,
            installer.lock,
            value["before"],
            request_id=value["request_id"],
            workspace_id=value["workspace_id"],
            target_account=value.get("target_account"),
            policy_json=value["new_configmap"]["data"]["lifecycle.json"],
            configmap_name=value["new_configmap"]["metadata"]["name"],
        ),
        "Saved policy extension exceeds its closed scope",
    )
    boundary(installer, command)
    return value


POLICY_READ = """
import hashlib,json,os
from pathlib import Path
print(json.dumps({
 'policy_sha256':hashlib.sha256(Path('/run/lifecycle-policy/lifecycle.json').read_bytes()).hexdigest(),
 'binding':json.loads(Path('/run/paid-worker-binding/binding.json').read_text()),
 'dispatch':os.environ['SUPERPLANE_OPERATION_DISPATCH_ENABLED'],
 'source_revision':os.environ['SUPERPLANE_SOURCE_REVISION'],
 'release_id':os.environ['SUPERPLANE_RELEASE_ID']}))
"""


def verify(installer, command):
    value = command["extension"]
    publishing = command["kind"] == PUBLICATION_KIND
    observe = extension.observe_publication if publishing else extension.observe
    current = observe(installer, value)
    expected_objects = value["before"] if publishing else value["after"]
    require(
        all(payload(row) == expected_objects[key] for key, row in current.items()),
        "Policy extension did not reach every reviewed state",
    )
    api = current["api"]
    status, meta = api.get("status", {}), api["metadata"]
    desired = api["spec"].get("replicas", 1)
    require(
        desired > 0
        and status.get("observedGeneration") == meta["generation"]
        and status.get("updatedReplicas") == status.get("availableReplicas") == desired,
        "API policy rollout is not settled",
    )
    verify_rollout(
        installer,
        {
            "after": [expected_objects["api"]],
            "runtime_image_digests": command["runtime_image_digests"],
        },
    )
    pods = [p for p in api_pods(installer, api) if not extension.terminal(p)]
    require(len(pods) == desired, "API policy pod inventory is not settled")
    evidence = []
    expected = {
        "policy_sha256": (installer.env if publishing else value["next_environment"])[
            "paid_worker"
        ]["lifecycle_policy_sha256"],
        "binding": expected_binding(installer.env, installer.lock),
        "dispatch": "false",
        "source_revision": installer.lock["source_revision"],
        "release_id": installer.release,
    }
    for pod in pods:
        require(not pod["metadata"].get("deletionTimestamp"), "API pod is terminating")
        report = installer.json(
            installer.kube(
                "exec",
                pod["metadata"]["name"],
                "-n",
                installer.env["namespace"],
                "-c",
                "superplane-api",
                "--",
                "python",
                "-B",
                "-c",
                POLICY_READ,
            )
        )
        require(report == expected, "Serving API policy, binding or source differs")
        after = read(installer, "Pod", pod["metadata"]["name"])
        require(
            payload(after) == payload(pod)
            and after.get("status", {}).get("containerStatuses")
            == pod.get("status", {}).get("containerStatuses"),
            "API pod changed during mounted-policy verification",
        )
        evidence.append(
            {"name": pod["metadata"]["name"], "uid": pod["metadata"]["uid"], **report}
        )
    require(
        verify_schema(installer, api) == command["database"],
        "Installed database schema changed",
    )
    boundary(installer, command)
    observe(installer, value)
    return evidence


def apply(installer, command, approved):
    value = reviewed(installer, command, approved)
    require(
        not installer.receipt.get("remote_lock")
        and not installer.receipt.get("lock_attempt"),
        "Recover the retained native installation lock before continuing",
    )
    if command["kind"] == PUBLICATION_KIND:
        with installer.exclusive():
            extension.publish_locked(
                installer,
                value,
                digest(value),
                guard=lambda: boundary(installer, command),
            )
            installer.receipt[extension.PUBLICATION]["serving_pods"] = verify(
                installer, command
            )
            installer.receipt["status"] = "workspace-policy-published-unconsumed"
            installer.save()
        atomic(
            installer.directory / "policy-publication-bundle.json",
            {"receipt": installer.receipt, "command": command},
        )
        return installer.receipt
    with installer.exclusive():
        extension.apply_locked(
            installer,
            value,
            digest(value),
            guard=lambda: boundary(installer, command),
            published_uid=command.get("publication", {}).get("configmap_uid"),
        )
        installer.kube(
            "rollout",
            "status",
            "deployment/superplane-api",
            "-n",
            installer.env["namespace"],
            f"--timeout={installer.env['timeout_seconds']}s",
            timeout=installer.env["timeout_seconds"] + 30,
        )
        installer.receipt[extension.KEY]["serving_pods"] = verify(installer, command)
        installer.receipt[extension.KEY]["next_environment_sha256"] = digest(
            value["next_environment"]
        )
        installer.receipt["next_environment"] = value["next_environment"]
        installer.receipt["status"] = "workspace-policy-extension-complete"
        installer.save()
        atomic(installer.directory / "next-environment.json", value["next_environment"])
    # This consumable recovery bundle is published only after native lock release.
    atomic(
        installer.directory / "policy-extension-bundle.json",
        {
            "receipt": installer.receipt,
            "plan": value,
        },
    )
    return installer.receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("environment", "release-lock", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--installed-receipt", type=Path)
    parser.add_argument("--policy-json", type=Path)
    parser.add_argument("--publication-bundle", type=Path)
    parser.add_argument("--publish-only", action="store_true")
    for name in (
        "target-account",
        "request-id",
        "workspace-id",
        "configmap-name",
        "approved-plan-sha256",
        "confirm-stopped",
    ):
        parser.add_argument("--" + name)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("plan", "apply", "observe", "recover-lock"):
        mode.add_argument("--" + name, action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        env, lock = load(args.environment), load(args.release_lock)
        # The command retains worker image/provenance, configuration and binding.
        validate(
            env,
            lock,
            control_plane_only=env.get("control_plane_only", False),
            retain_worker=True,
        )
        with local_lock(args.output):
            path = args.output / PLAN
            if args.plan:
                require(
                    not path.exists() and not (args.output / "receipt.json").exists(),
                    "Use a new policy-extension output directory",
                )
                require(
                    all(
                        (
                            args.installed_receipt,
                            args.policy_json,
                            args.request_id,
                            args.workspace_id,
                            args.configmap_name,
                        )
                    ),
                    "Planning requires the original receipt and exact new workspace policy inputs",
                )
            else:
                require(
                    not any(
                        (
                            args.installed_receipt,
                            args.policy_json,
                            args.request_id,
                            args.workspace_id,
                            args.configmap_name,
                            args.target_account,
                            args.publication_bundle,
                            args.publish_only,
                        )
                    ),
                    "Policy selections are plan-only; continuation uses the saved command",
                )
            installer = Installer(env, lock, args.output.resolve())
            if args.plan:
                installer.target(verify_source=False)
                command = prepare(
                    installer,
                    args.installed_receipt,
                    publish_only=args.publish_only,
                    publication_bundle=args.publication_bundle,
                    request_id=args.request_id,
                    workspace_id=args.workspace_id,
                    target_account=args.target_account,
                    policy_json=args.policy_json.read_text(),
                    configmap_name=args.configmap_name,
                )
                atomic(path, command)
                installer.receipt.update(
                    command_plan_sha256=digest(command),
                    reviewed_plan_sha256=digest(command["extension"]),
                    mode="workspace-policy-publication"
                    if args.publish_only
                    else "workspace-policy-extension",
                )
                installer.save()
            else:
                command = load(path)
                require(
                    digest(command) == args.approved_plan_sha256,
                    "Exact saved command approval required",
                )
                previous = load(installer.receipt_path)
                require(
                    previous.get("installation_id") == installer.owner
                    and previous.get("environment") == installer.env
                    and previous.get("release_lock") == installer.lock
                    and previous.get("command_plan_sha256") == digest(command)
                    and previous.get("reviewed_plan_sha256")
                    == digest(command["extension"])
                    and re.fullmatch(r"[a-f0-9]{16}", str(previous.get("run_id", ""))),
                    "Policy extension receipt identity differs",
                )
                installer.receipt, installer.run_id = previous, previous["run_id"]
                installer.target(verify_source=False)
                if args.recover_lock:
                    # Recovering the exact original lock remains possible if a
                    # source/binding drift now prevents completing the extension.
                    installer.recover_lock(args.confirm_stopped)
                elif args.observe:
                    value = reviewed(installer, command, args.approved_plan_sha256)
                    publishing = command["kind"] == PUBLICATION_KIND
                    current = (
                        extension.observe_publication
                        if publishing
                        else extension.observe
                    )(installer, value, locked=False)
                    print(
                        json.dumps(
                            {
                                "state": "publication-observed-only"
                                if publishing
                                else "observed-only",
                                "objects": {
                                    key: "desired"
                                    if payload(row) == value["after"][key]
                                    else "previous"
                                    for key, row in current.items()
                                },
                                "lock_retained": bool(
                                    previous.get("remote_lock")
                                    or previous.get("lock_attempt")
                                ),
                            }
                        )
                    )
                    return 0
                else:
                    apply(installer, command, args.approved_plan_sha256)
            print(
                json.dumps(
                    {
                        "status": installer.receipt["status"],
                        "plan_sha256": digest(command),
                        "receipt": str(installer.receipt_path),
                        "run_id": installer.run_id,
                    }
                )
            )
            return 0
    except Refusal as exc:
        print(json.dumps({"status": "refused", "reason": str(exc)}))
        return 2
    except Exception:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "reason": "Preserve private policy-extension plan and receipt",
                }
            )
        )
        return 2
