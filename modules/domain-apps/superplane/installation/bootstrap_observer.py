"""Plan one recovery-only Job without enabling the paid ScaledJob or API.

Use the ordinary authenticated bootstrap /observe response after compatible
source/CI/image qualification. The reviewed image must contain observation_only.
No command override, credentials, queue body or paid admission is an input.
The existing native task bootstrap and recovery engine perform all observation,
claim fencing, accounting and settlement. Unrelated messages are not acknowledged.
"""

import copy
from datetime import datetime, timezone
import json
import re

import yaml

from .config import LABEL, MODULE, digest, require
from .runner import atomic
from .runtime_maintenance import container, objects, paused, payload
from . import native_egress

KIND = "bounded-bootstrap-observer-job-v2"
VARIABLE = "SUPERPLANE_OBSERVATION_ONLY"
FIELDS = {"operation_id", "org_id", "workspace_id", "job_id", "attempt_id"}
OBSERVER_LABEL = "adp.aws-e.io/bootstrap-observer"


def selected(receipt):
    selector = receipt["selector"]
    require(
        receipt["observation_only"] is True
        and receipt["mode"] == "recovery"
        and receipt["status"] == "pending"
        and receipt["domain"] == "superplane"
        and set(selector) == FIELDS
        and all(isinstance(v, str) and 1 <= len(v) <= 255 for v in selector.values())
        and all(receipt[k] == v for k, v in selector.items())
        and type(receipt["source_fence"]) is int
        and receipt["source_fence"] > 0
        and type(receipt["source_version"]) is int
        and receipt["source_version"] > 0
        and datetime.fromisoformat(receipt["not_after"]) > datetime.now(timezone.utc),
        "Fresh exact native recovery dispatch is required",
    )
    return selector


def render(worker, receipt, owner, attempt):
    selector = selected(receipt)
    require(
        re.fullmatch(r"[a-f0-9]{24}", attempt), "Use a new recorded observer attempt"
    )
    require(
        worker["kind"] == "ScaledJob"
        and worker["metadata"]["name"] == "superplane-paid-worker"
        and worker["metadata"].get("labels", {}).get(LABEL) == owner
        and worker["metadata"].get("annotations", {}).get("autoscaling.keda.sh/paused")
        == "true",
        "Observer must derive from the original paused owned worker",
    )
    spec = copy.deepcopy(worker["spec"]["jobTargetRef"])
    pod = spec["template"]["spec"]
    primary = container(pod, "paid-worker")
    native_controller = receipt.get("observer_kind") in {
        "cancelled-registered-controller",
        "failed-aws-prejoin",
    }
    sidecars = pod.get("initContainers", [])
    if native_controller and sidecars:
        template = yaml.safe_load(
            (MODULE / "executor/deploy/paid-worker.yaml").read_text()
        )
        expected = template["spec"]["jobTargetRef"]["template"]["spec"][
            "initContainers"
        ]
        require(
            len(sidecars) == 1
            and re.fullmatch(r".+@sha256:[a-f0-9]{64}", sidecars[0].get("image", "")),
            "Observer requires the pinned native controller sidecar",
        )
        expected[0]["image"] = sidecars[0]["image"]
        require(
            sidecars == expected,
            "Observer must preserve the maintained native controller sidecar",
        )
    require(
        len(pod["containers"]) == 1
        and (native_controller or not sidecars)
        and not primary.get("command")
        and not primary.get("args")
        and "@sha256:" in primary["image"]
        and VARIABLE not in {e["name"] for e in primary["env"]},
        "Observer requires the qualified native worker entrypoint",
    )
    primary["env"].append(
        {"name": VARIABLE, "value": json.dumps(selector, sort_keys=True)}
    )
    mounts = [v for v in primary["volumeMounts"] if v["name"] == "state"]
    if native_controller:
        modes = [
            entry.get("value")
            for entry in primary["env"]
            if entry["name"] == "SUPERPLANE_PAID_WORKER_MODE"
        ]
        require(
            modes == ["native-controller"] and not mounts,
            "Controller observer requires the original native-controller worker",
        )
    else:
        require(len(mounts) == 1, "Original lifecycle state must remain mounted")
        mounts[0]["readOnly"] = True
    labels = dict(spec["template"]["metadata"]["labels"])
    labels.pop("scaledjob.keda.sh/name", None)
    labels.update({LABEL: owner, OBSERVER_LABEL: attempt})
    # Preserve native NetworkPolicy selectors, but do not enable KEDA ownership.
    spec["template"]["metadata"]["labels"] = labels
    spec.update(backoffLimit=0, parallelism=1, completions=1, activeDeadlineSeconds=600)
    spec.pop("ttlSecondsAfterFinished", None)  # Owner proves UID-bound teardown.
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": "superplane-bootstrap-observer-" + attempt,
            "namespace": worker["metadata"]["namespace"],
            "labels": labels,
        },
        "spec": spec,
    }


def plan(installer, dispatch, *, attempt, qualification_sha256):
    installer.verify_deployment_identity()
    values = objects(installer)
    paused(installer, values)
    require(
        re.fullmatch(r"[a-f0-9]{64}", qualification_sha256),
        "Bind image/source qualification",
    )
    job = render(values[1], dispatch, installer.owner, attempt)
    network = network_policy(installer, job)
    require(
        installer.existing(network) is None,
        "Observer network policy already exists; reconcile its original attempt",
    )
    api_selector = values[0]["spec"]["selector"]["matchLabels"]
    require(
        not all(
            job["spec"]["template"]["metadata"]["labels"].get(k) == v
            for k, v in api_selector.items()
        ),
        "Observer must not join the API Service",
    )
    return {
        "kind": KIND,
        "installation_id": installer.owner,
        "release_id": installer.release,
        "qualification_sha256": qualification_sha256,
        "dispatch": dispatch,
        "attempt": attempt,
        "before": [payload(v) for v in values],
        "job": job,
        "network_policy": network,
    }


def network_policy(installer, job):
    """Allow the reviewed transports for one observer, never the paused launcher."""
    env = installer.network_environment
    require(native_egress.enabled(env), "Observer requires reviewed native egress")
    selector = {
        LABEL: installer.owner,
        OBSERVER_LABEL: job["metadata"]["labels"][OBSERVER_LABEL],
    }
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": job["metadata"]["name"],
            "namespace": job["metadata"]["namespace"],
            "labels": selector,
        },
        "spec": {
            "podSelector": {"matchLabels": selector},
            "policyTypes": ["Egress"],
            "egress": native_egress.rules(env),
        },
    }


def reviewed(installer, value, approved):
    require(
        value["kind"] == KIND
        and digest(value) == approved
        and value["installation_id"] == installer.owner
        and value["release_id"] == installer.release
        and value["job"]
        == render(
            value["before"][1], value["dispatch"], installer.owner, value["attempt"]
        )
        and value["network_policy"] == network_policy(installer, value["job"]),
        "Observer differs from the reviewed exact recovery Job",
    )


def apply(installer, value, approved):
    reviewed(installer, value, approved)
    installer.verify_deployment_identity()
    require(
        installer.receipt.get("remote_lock"),
        "Observer requires the installation owner lock",
    )
    values = objects(installer)
    paused(installer, values)
    require(
        [payload(v) for v in values] == value["before"], "Paused installation changed"
    )
    jobs = installer.json(
        installer.kube(
            "get",
            "jobs",
            "-n",
            installer.env["namespace"],
            "-l",
            OBSERVER_LABEL,
            "-o",
            "json",
        )
    )["items"]
    require(
        not jobs, "Observe and remove the previous observer before starting another"
    )
    intent = installer.directory / "bootstrap-observer-create-intent.json"
    require(
        not intent.exists(),
        "Observe any previous create; never replay an uncertain Job",
    )
    network = value["network_policy"]
    network_intent = (
        installer.directory / "bootstrap-observer-network-create-intent.json"
    )
    require(
        not network_intent.exists() and installer.existing(network) is None,
        "Reconcile the previous observer network create; never replay it",
    )
    atomic(
        network_intent, {"approved_plan_sha256": approved, "network_policy": network}
    )
    created = installer.json(
        installer.kube("create", "-f", "-", "-o", "json", data=json.dumps(network))
    )
    require(
        created["metadata"]["name"] == network["metadata"]["name"]
        and created["metadata"]["namespace"] == network["metadata"]["namespace"]
        and created["metadata"].get("labels") == network["metadata"]["labels"]
        and created["metadata"].get("uid")
        and created["spec"] == network["spec"],
        "Created observer network policy differs from its reviewed scope",
    )
    atomic(installer.directory / "bootstrap-observer-network-created.json", created)
    installer.receipt["bootstrap_observer_network"] = {
        "name": created["metadata"]["name"],
        "uid": created["metadata"]["uid"],
        "plan_sha256": approved,
    }
    installer.save()
    atomic(intent, {"approved_plan_sha256": approved, "job": value["job"]})
    result = installer.json(
        installer.kube("create", "-f", "-", "-o", "json", data=json.dumps(value["job"]))
    )
    require(
        result["metadata"]["name"] == value["job"]["metadata"]["name"],
        "Observer create identity changed",
    )
    atomic(installer.directory / "bootstrap-observer-created.json", result)
    installer.receipt["bootstrap_observer"] = {
        "name": result["metadata"]["name"],
        "uid": result["metadata"]["uid"],
        "plan_sha256": approved,
        "paid_dispatch_enabled": False,
        "paid_launcher_enabled": False,
    }
    installer.save()
    return installer.receipt["bootstrap_observer"]


def observe(installer, value):
    """Read native Job/Pod termination; success is not a workspace-ready claim."""
    installer.verify_deployment_identity()
    job = installer.existing(value["job"])
    saved = installer.receipt.get("bootstrap_observer")
    require(saved is not None, "Reconcile a lost create from its exact intent first")
    require(
        job is not None
        and job["metadata"]["uid"] == saved["uid"]
        and job["metadata"]["labels"].get(LABEL) == installer.owner,
        "Original observer Job absent or replaced",
    )
    pods = installer.json(
        installer.kube(
            "get",
            "pods",
            "-n",
            installer.env["namespace"],
            "-l",
            OBSERVER_LABEL + "=" + value["attempt"],
            "-o",
            "json",
        )
    )["items"]
    require(len(pods) <= 1, "Observer exceeded its single-pod bound")
    for pod in pods:
        require(
            any(
                o.get("uid") == saved["uid"]
                and o.get("kind") == "Job"
                and o.get("controller") is True
                for o in pod["metadata"].get("ownerReferences", [])
            ),
            "Observer pod owner changed",
        )
    terminal = (
        not job["status"].get("active", 0)
        and any(
            c.get("type") in {"Complete", "Failed"} and c.get("status") == "True"
            for c in job["status"].get("conditions", [])
        )
        and all(p["status"].get("phase") in {"Succeeded", "Failed"} for p in pods)
    )
    result = {
        "job_uid": saved["uid"],
        "terminal": terminal,
        "job_status": job["status"],
        "pods": [
            {
                "name": p["metadata"]["name"],
                "uid": p["metadata"]["uid"],
                "phase": p["status"].get("phase"),
            }
            for p in pods
        ],
    }
    atomic(installer.directory / "bootstrap-observer-observed.json", result)
    return result, job


def teardown(installer, value):
    require(
        installer.receipt.get("remote_lock"),
        "Observer teardown requires the owner lock",
    )
    result, job = observe(installer, value)
    require(
        result["terminal"], "Observe a running Job; do not interrupt its settlement"
    )
    values = objects(installer)
    paused(installer, values)
    require([payload(v) for v in values] == value["before"], "Paid runtime changed")
    _remove_network(installer, value)
    intent = installer.directory / "bootstrap-observer-delete-intent.json"
    require(
        not intent.exists(),
        "Observe the previous deletion; never replay an uncertain teardown",
    )
    options = {
        "apiVersion": "v1",
        "kind": "DeleteOptions",
        "preconditions": {
            "uid": job["metadata"]["uid"],
            "resourceVersion": job["metadata"]["resourceVersion"],
        },
        "propagationPolicy": "Foreground",
    }
    atomic(
        intent,
        {"job": value["job"]["metadata"], "options": options, "observed": result},
    )
    installer.kube(
        "delete",
        "--raw",
        "/apis/batch/v1/namespaces/"
        + installer.env["namespace"]
        + "/jobs/"
        + job["metadata"]["name"],
        "-f",
        "-",
        data=json.dumps(options),
    )
    return verify_absence(installer, value)


def _remove_network(installer, value):
    """After native termination, remove only the recorded policy; never reissue a delete."""
    reference = value["network_policy"]
    intent = installer.directory / "bootstrap-observer-network-delete-intent.json"
    actual = installer.existing(reference)
    if intent.exists():
        require(actual is None, "Observer network policy removal remains pending")
        return
    saved = installer.receipt.get("bootstrap_observer_network", {})
    require(
        actual is not None
        and actual["metadata"].get("uid") == saved.get("uid")
        and saved.get("plan_sha256") == digest(value)
        and actual["metadata"].get("labels") == reference["metadata"]["labels"]
        and actual["spec"] == reference["spec"],
        "Original observer network policy is absent, replaced or changed",
    )
    options = {
        "apiVersion": "v1",
        "kind": "DeleteOptions",
        "preconditions": {
            "uid": actual["metadata"]["uid"],
            "resourceVersion": actual["metadata"]["resourceVersion"],
        },
    }
    atomic(intent, {"network_policy": reference["metadata"], "options": options})
    installer.kube(
        "delete",
        "--raw",
        "/apis/networking.k8s.io/v1/namespaces/"
        + installer.env["namespace"]
        + "/networkpolicies/"
        + reference["metadata"]["name"],
        "-f",
        "-",
        data=json.dumps(options),
    )


def abandon_uncreated_job(installer, value):
    """Remove a recorded policy after a create failure only if no Job or pod exists."""
    require(
        installer.receipt.get("remote_lock")
        and not installer.receipt.get("bootstrap_observer"),
        "Uncreated observer cleanup requires the original owner lock and no bound Job",
    )
    installer.verify_deployment_identity()
    require(
        installer.existing(value["job"]) is None, "Reconcile the created observer Job"
    )
    pods = installer.json(
        installer.kube(
            "get",
            "pods",
            "-n",
            installer.env["namespace"],
            "-l",
            OBSERVER_LABEL + "=" + value["attempt"],
            "-o",
            "json",
        )
    )["items"]
    require(not pods, "Observer pods still exist; retain their network policy")
    values = objects(installer)
    paused(installer, values)
    require([payload(v) for v in values] == value["before"], "Paid runtime changed")
    if not installer.receipt.get("bootstrap_observer_network"):
        _reconcile_unbound_network_for_removal(installer, value)
    _remove_network(installer, value)
    require(
        installer.existing(value["network_policy"]) is None,
        "Observer network policy removal remains pending",
    )
    return {
        "observer_job_absent": True,
        "observer_pods_absent": True,
        "observer_network_policy_absent": True,
        "paid_dispatch_enabled": False,
        "paid_launcher_enabled": False,
    }


def _reconcile_unbound_network_for_removal(installer, value):
    """Bind a lost create response only for teardown, never to start a Job."""
    intent = installer.directory / "bootstrap-observer-network-create-intent.json"
    require(intent.exists(), "Original observer network create intent is required")
    reference = value["network_policy"]
    require(
        json.loads(intent.read_text())
        == {"approved_plan_sha256": digest(value), "network_policy": reference}
        and value["installation_id"] == installer.owner
        and value["release_id"] == installer.release
        and reference == network_policy(installer, value["job"]),
        "Original observer network create intent or scope changed",
    )
    actual = installer.existing(reference)
    if actual is None:
        atomic(
            installer.directory / "bootstrap-observer-network-delete-intent.json",
            {"network_policy": reference["metadata"], "already_absent": True},
        )
        return
    captured = installer.directory / "bootstrap-observer-network-created.json"
    require(
        all(
            actual["metadata"].get(key) == reference["metadata"][key]
            for key in ("name", "namespace", "labels")
        )
        and actual["spec"] == reference["spec"]
        and actual["metadata"].get("uid")
        and actual["metadata"].get("resourceVersion")
        and (
            not captured.exists()
            or json.loads(captured.read_text())["metadata"]["uid"]
            == actual["metadata"]["uid"]
        ),
        "Unbound observer network policy was replaced or changed",
    )
    atomic(installer.directory / "bootstrap-observer-network-reconciled.json", actual)
    installer.receipt["bootstrap_observer_network"] = {
        "name": actual["metadata"]["name"],
        "uid": actual["metadata"]["uid"],
        "plan_sha256": digest(value),
        "teardown_only": True,
    }
    installer.save()


def verify_absence(installer, value):
    """Independent absence read also handles a lost deletion response."""
    installer.verify_deployment_identity()
    require(
        (installer.directory / "bootstrap-observer-delete-intent.json").exists(),
        "No reviewed observer teardown intent exists",
    )
    require(
        installer.existing(value["job"]) is None, "Observer Job removal remains pending"
    )
    pods = installer.json(
        installer.kube(
            "get",
            "pods",
            "-n",
            installer.env["namespace"],
            "-l",
            OBSERVER_LABEL + "=" + value["attempt"],
            "-o",
            "json",
        )
    )["items"]
    require(not pods, "Observer pod removal remains pending")
    require(
        (installer.directory / "bootstrap-observer-network-delete-intent.json").exists()
        and installer.existing(value["network_policy"]) is None,
        "Observer network policy removal remains pending",
    )
    values = objects(installer)
    paused(installer, values)
    require(
        [payload(v) for v in values] == value["before"],
        "Paid runtime changed during teardown",
    )
    result = {
        "observer_job_absent": True,
        "observer_pods_absent": True,
        "observer_network_policy_absent": True,
        "paid_dispatch_enabled": False,
        "paid_launcher_enabled": False,
    }
    atomic(installer.directory / "bootstrap-observer-absence.json", result)
    return result
