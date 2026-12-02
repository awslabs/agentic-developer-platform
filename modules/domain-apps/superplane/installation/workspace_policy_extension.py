"""Add one scoped workspace policy while preserving a paused installed runtime.

``plan`` is pure. ``prepare`` reads the live owner projection and consumer census.
``apply_locked`` requires and rechecks the caller's actual Installer.exclusive S3
lock, journals create/patch intentions, and leaves dispatch and launch disabled.
It neither admits a workspace nor changes any previous policy or paid authority.
"""

import copy
import hashlib
import json
import re
from uuid import UUID, uuid5

from . import lifecycle_foundations
from .config import LABEL, digest, identity, image, require
from .lifecycle_worker import expected_binding
from .provider_authority import contract
from .runtime_approval import decode_json
from .runtime_maintenance import (
    container,
    paused,
    payload,
    read,
    replacements,
    variable,
)

KEY = "workspace_policy_extension"
PUBLICATION = "workspace_policy_publication"
ANNOTATION = "adp.aws-e.io/lifecycle-policy-sha256"
CENSUS = "deployments,statefulsets,daemonsets,replicasets,jobs,cronjobs,scaledjobs,pods"


def sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def one(values, name):
    found = [v for v in values if v.get("name") == name]
    require(len(found) == 1, "Exact policy volume or mount is unavailable")
    return found[0]


def pod_spec(value):
    kind = value["kind"]
    spec = value.get("spec", {})
    if kind == "Pod":
        return spec
    if kind == "ScaledJob":
        return spec["jobTargetRef"]["template"]["spec"]
    if kind == "CronJob":
        return spec["jobTemplate"]["spec"]["template"]["spec"]
    return spec.get("template", {}).get("spec", {})


def references(pod):
    names = set()
    for volume in pod.get("volumes", []):
        names.add(volume.get("configMap", {}).get("name"))
        for source in volume.get("projected", {}).get("sources", []):
            names.add(source.get("configMap", {}).get("name"))
    for primary in (
        pod.get("containers", [])
        + pod.get("initContainers", [])
        + pod.get("ephemeralContainers", [])
    ):
        for source in primary.get("envFrom", []):
            names.add(source.get("configMapRef", {}).get("name"))
        for value in primary.get("env", []):
            names.add(value.get("valueFrom", {}).get("configMapKeyRef", {}).get("name"))
    return names - {None}


def terminal(value):
    status = value.get("status", {})
    if value["kind"] == "Pod":
        return status.get("phase") in {"Succeeded", "Failed"}
    return (
        value["kind"] == "Job"
        and not status.get("active", 0)
        and any(
            c.get("type") in {"Complete", "Failed"} and c.get("status") == "True"
            for c in status.get("conditions", [])
        )
    )


def owned_by(value, kind, uids):
    return any(
        row.get("kind") == kind
        and row.get("uid") in uids
        and row.get("controller") is True
        for row in value["metadata"].get("ownerReferences", [])
    )


def consumers(rows, api, worker, names):
    """Classify history, but refuse unknown live consumers and authority workers."""
    replicas = {
        row["metadata"]["uid"]
        for row in rows
        if row["kind"] == "ReplicaSet"
        and owned_by(row, "Deployment", {api["metadata"]["uid"]})
    }
    history = []
    for row in rows:
        pod = pod_spec(row)
        used = references(pod) & set(names)
        if terminal(row):
            if used:
                history.append({"kind": row["kind"], "uid": row["metadata"]["uid"]})
            continue
        require(
            row["kind"] not in {"Pod", "Job"}
            or pod.get("serviceAccountName") != "superplane-paid-worker",
            "A live paid authority worker prevents policy extension",
        )
        if not used:
            continue
        selected = (row["kind"], row["metadata"]["uid"]) in {
            ("Deployment", api["metadata"]["uid"]),
            ("ScaledJob", worker["metadata"]["uid"]),
        }
        owned_api = (
            row["kind"] == "ReplicaSet" and row["metadata"]["uid"] in replicas
        ) or (row["kind"] == "Pod" and owned_by(row, "ReplicaSet", replicas))
        require(selected or owned_api, "Unexpected live lifecycle policy consumer")
    return sorted(history, key=lambda row: (row["kind"], row["uid"]))


def live_identity(value, kind, name, env):
    meta = value.get("metadata", {})
    require(
        value.get("kind") == kind
        and meta.get("name") == name
        and meta.get("namespace") == env["namespace"]
        and meta.get("labels", {}).get(LABEL) == identity(env)
        and meta.get("uid")
        and not meta.get("deletionTimestamp"),
        "Policy extension object owner or UID is unavailable",
    )


def plan(
    env,
    lock,
    before,
    *,
    request_id,
    workspace_id,
    policy_json,
    configmap_name,
    target_account=None,
):
    """Return a closed replacement plan without changing inputs or external state."""
    require(
        all(
            isinstance(v, str) and str(UUID(v)) == v for v in (request_id, workspace_id)
        )
        and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", configmap_name)
        and isinstance(policy_json, str)
        and 0 < len(policy_json.encode()) <= 65536,
        "Canonical request, workspace, ConfigMap name and bounded policy required",
    )
    require(
        set(before) == {"api", "worker", "policy", "state", "binding", "worker_config"},
        "Incomplete owner snapshot",
    )
    require(
        workspace_id
        == str(uuid5(contract().WORKSPACE_NAMESPACE, f"{env['org_id']}/{request_id}")),
        "Workspace identity differs from the original request",
    )
    before = {key: payload(value) for key, value in before.items()}
    worker = env["paid_worker"]
    require(
        worker["mode"] == "native-lifecycle", "Native lifecycle installation required"
    )
    names = {
        "api": ("Deployment", "superplane-api"),
        "worker": ("ScaledJob", "superplane-paid-worker"),
        "policy": ("ConfigMap", worker["lifecycle_policy_configmap"]),
        "state": ("PersistentVolumeClaim", worker["lifecycle_state_claim"]),
        "binding": ("ConfigMap", "superplane-paid-worker-binding"),
        "worker_config": ("ConfigMap", "superplane-paid-worker-config"),
    }
    for key, (kind, name) in names.items():
        live_identity(before[key], kind, name, env)
    require(
        json.loads(before["binding"]["data"]["binding.json"])
        == expected_binding(env, lock),
        "Installed worker binding differs from the selected release",
    )
    old = before["policy"]
    require(
        old.get("immutable") is True
        and set(old.get("data", {})) == {"lifecycle.json"}
        and not old.get("binaryData")
        and old["data"]["lifecycle.json"] == env["lifecycle_foundations"]["policy_json"]
        and sha(old["data"]["lifecycle.json"]) == worker["lifecycle_policy_sha256"]
        and configmap_name != old["metadata"]["name"],
        "Original immutable lifecycle policy differs from installed inputs",
    )
    previous = decode_json(old["data"]["lifecycle.json"].encode())
    candidate = decode_json(policy_json.encode())
    org = env["org_id"]
    expected = copy.deepcopy(previous)
    if target_account is None:
        require(
            workspace_id not in previous.get("workspace_policies", {}).get(org, {}),
            "Workspace already has a scoped policy",
        )
        added = candidate.get("workspace_policies", {}).get(org, {}).get(workspace_id)
        expected.setdefault("workspace_policies", {}).setdefault(org, {})[
            workspace_id
        ] = added
        require(
            isinstance(added, dict) and candidate == expected,
            "Only one new scoped policy may be added",
        )
    else:
        require(
            isinstance(target_account, str)
            and re.fullmatch(r"[0-9]{12}", target_account),
            "Target account must be an exact AWS account ID",
        )
        tenant = expected["tenants"][org]
        require(
            target_account not in tenant["permitted_target_accounts"]
            and target_account not in tenant["credential_references"],
            "Target account already has an installed policy",
        )
        reference = (
            candidate.get("tenants", {})
            .get(org, {})
            .get("credential_references", {})
            .get(target_account)
        )
        require(
            isinstance(reference, dict)
            and reference.get("credential_service") == "aws"
            and isinstance(reference.get("credential_id"), str)
            and re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                reference["credential_id"],
            ),
            "Target account requires an exact Product AWS credential reference",
        )
        tenant["permitted_target_accounts"].append(target_account)
        tenant["credential_references"][target_account] = reference
        require(
            candidate == expected,
            "Only one target account and its credential reference may be added",
        )
    next_env = copy.deepcopy(env)
    next_env["paid_worker"].update(
        lifecycle_policy_configmap=configmap_name,
        lifecycle_policy_sha256=sha(policy_json),
    )
    next_env["lifecycle_foundations"]["policy_json"] = policy_json
    lifecycle_foundations.validate(env)
    lifecycle_foundations.validate(next_env)
    after = copy.deepcopy(before)
    api_pod, worker_pod = pod_spec(after["api"]), pod_spec(after["worker"])
    primary = container(api_pod, "superplane-api")
    paid = container(worker_pod, "paid-worker")
    require(
        variable(primary, "SUPERPLANE_OPERATION_DISPATCH_ENABLED")["value"] == "false"
        and after["worker"]["metadata"]
        .get("annotations", {})
        .get("autoscaling.keda.sh/paused")
        == "true"
        and primary["image"] == image(lock, "superplane-api")
        and variable(primary, "SUPERPLANE_SOURCE_REVISION")["value"]
        == lock["source_revision"]
        and variable(primary, "SUPERPLANE_RELEASE_ID")["value"] == digest(lock)
        and paid["image"] == image(lock, "superplane-paid-worker")
        and one(worker_pod["volumes"], "state")["persistentVolumeClaim"]["claimName"]
        == worker["lifecycle_state_claim"],
        "Paused launch, disabled dispatch, pinned images and original state are required",
    )
    for pod, primary, volume_name, path, setting in (
        (
            api_pod,
            primary,
            "lifecycle-policy",
            "/run/lifecycle-policy",
            "SUPERPLANE_LIFECYCLE_CONFIG_FILE",
        ),
        (worker_pod, paid, "policy", "/run/policy", "SUPERPLANE_LIFECYCLE_POLICY_FILE"),
    ):
        volume = one(pod["volumes"], volume_name)
        mount = one(primary["volumeMounts"], volume_name)
        require(
            volume.get("configMap", {}).get("name") == old["metadata"]["name"]
            and mount.get("mountPath") == path
            and mount.get("readOnly") is True
            and not mount.get("subPath")
            and not mount.get("subPathExpr")
            and variable(primary, setting)["value"] == path + "/lifecycle.json",
            "Existing lifecycle policy mount differs from its installed contract",
        )
        volume["configMap"]["name"] = configmap_name
    annotations = after["api"]["spec"]["template"]["metadata"]["annotations"]
    require(
        annotations.get(ANNOTATION) == worker["lifecycle_policy_sha256"],
        "API policy digest differs",
    )
    annotations[ANNOTATION] = sha(policy_json)
    new_map = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": configmap_name,
            "namespace": env["namespace"],
            "labels": {LABEL: identity(env)},
            "annotations": {
                "adp.aws-e.io/workspace-policy-extension": digest(
                    {
                        "request_id": request_id,
                        "workspace_id": workspace_id,
                        "original_uid": old["metadata"]["uid"],
                        "policy_sha256": sha(policy_json),
                    }
                )
            },
        },
        "immutable": True,
        "data": {"lifecycle.json": policy_json},
    }
    return {
        **({"target_account": target_account} if target_account is not None else {}),
        "kind": "workspace-policy-extension-v1",
        "request_id": request_id,
        "workspace_id": workspace_id,
        "installation_id": identity(env),
        "environment_sha256": digest(env),
        "release_sha256": digest(lock),
        "before": before,
        "after": after,
        "new_configmap": new_map,
        "next_environment": next_env,
    }


def snapshots(installer):
    worker = installer.env["paid_worker"]
    return {
        key: read(installer, kind, name)
        for key, kind, name in (
            ("api", "Deployment", "superplane-api"),
            ("worker", "ScaledJob", "superplane-paid-worker"),
            ("policy", "ConfigMap", worker["lifecycle_policy_configmap"]),
            ("state", "PersistentVolumeClaim", worker["lifecycle_state_claim"]),
            ("binding", "ConfigMap", "superplane-paid-worker-binding"),
            ("worker_config", "ConfigMap", "superplane-paid-worker-config"),
        )
    }


def quiescent(installer, current, names):
    paused(installer, [current["api"], current["worker"]])
    rows = installer.json(
        installer.kube("get", CENSUS, "-n", installer.env["namespace"], "-o", "json")
    )["items"]
    return consumers(rows, current["api"], current["worker"], names)


def unconsumed(installer, name):
    rows = installer.json(
        installer.kube("get", CENSUS, "-n", installer.env["namespace"], "-o", "json")
    )["items"]
    require(
        all(terminal(row) or name not in references(pod_spec(row)) for row in rows),
        "Published policy has a live consumer; a fresh full switch review is required",
    )


def prepare(installer, *, published_uid=None, **arguments):
    current = snapshots(installer)
    value = plan(installer.env, installer.lock, current, **arguments)
    if published_uid:
        check_new_map(installer, value["new_configmap"], published_uid)
    else:
        require(
            installer.existing(value["new_configmap"]) is None,
            "New policy ConfigMap already exists",
        )
    quiescent(
        installer,
        current,
        [current["policy"]["metadata"]["name"], arguments["configmap_name"]],
    )
    unconsumed(installer, arguments["configmap_name"])
    return value


def require_lock(installer):
    recorded = installer.receipt.get("remote_lock")
    require(
        recorded and installer.reconcile_lock_attempt() == recorded,
        "Original Installer.exclusive lock is required",
    )


def observe(installer, value, *, locked=True):
    if locked:
        require_lock(installer)
    current = snapshots(installer)
    for key, row in current.items():
        require(
            payload(row) in (value["before"][key], value["after"][key]),
            "Owner projection changed after policy review",
        )
    quiescent(
        installer,
        current,
        [
            value["before"]["policy"]["metadata"]["name"],
            value["new_configmap"]["metadata"]["name"],
        ],
    )
    created_uid = installer.receipt.get(KEY, {}).get("configmap_uid")
    if created_uid:
        check_new_map(installer, value["new_configmap"], created_uid)
    return current


def check_new_map(installer, desired, expected_uid=None):
    actual = installer.existing(desired)
    require(actual is not None, "Created policy ConfigMap is unavailable")
    live_identity(actual, "ConfigMap", desired["metadata"]["name"], installer.env)
    normalized = payload(actual)
    uid = normalized["metadata"].pop("uid")
    require(
        normalized == desired and (expected_uid is None or expected_uid == uid),
        "New policy bytes, owner or UID changed",
    )
    return uid


def closed_plan(installer, value, approved_sha256):
    require(
        digest(value) == approved_sha256,
        "Exact policy-extension plan approval required",
    )
    require(
        value
        == plan(
            installer.env,
            installer.lock,
            value["before"],
            request_id=value["request_id"],
            workspace_id=value["workspace_id"],
            target_account=value.get("target_account"),
            policy_json=value["new_configmap"]["data"]["lifecycle.json"],
            configmap_name=value["new_configmap"]["metadata"]["name"],
        ),
        "Policy extension plan changed",
    )


def observe_publication(installer, value, *, locked=True):
    if locked:
        require_lock(installer)
    current = snapshots(installer)
    require(
        {key: payload(row) for key, row in current.items()} == value["before"],
        "Publication cannot change or adopt changed runtime references",
    )
    quiescent(
        installer,
        current,
        [value["before"]["policy"]["metadata"]["name"]],
    )
    unconsumed(installer, value["new_configmap"]["metadata"]["name"])
    uid = installer.receipt.get(PUBLICATION, {}).get("configmap_uid")
    if uid:
        check_new_map(installer, value["new_configmap"], uid)
    return current


def publish_locked(installer, value, approved_sha256, *, guard):
    """Create one unreferenced ConfigMap; never patch consumers or grant authority."""
    closed_plan(installer, value, approved_sha256)
    observe_publication(installer, value)
    guard()
    journal = installer.receipt.setdefault(
        PUBLICATION, {"plan_sha256": approved_sha256}
    )
    require(
        journal["plan_sha256"] == approved_sha256, "Another publication is recorded"
    )
    desired = value["new_configmap"]
    if installer.existing(desired) is None:
        require(not journal.get("configmap_uid"), "Published policy disappeared")
        journal["state"] = "create-pending"
        installer.save()
        observe_publication(installer, value)
        guard()
        installer.kube("create", "-f", "-", data=json.dumps(desired))
    else:
        require(
            journal.get("state") in {"create-pending", "published-unconsumed"},
            "Unrecorded policy ConfigMap appeared",
        )
    uid = check_new_map(installer, desired, journal.get("configmap_uid"))
    journal.update(state="published-unconsumed", configmap_uid=uid)
    installer.save()
    observe_publication(installer, value)
    guard()
    return journal


def apply_locked(installer, value, approved_sha256, *, guard=None, published_uid=None):
    """Caller holds Installer.exclusive across this transition and subsequent work."""
    closed_plan(installer, value, approved_sha256)
    observe(installer, value)
    if guard:
        guard()
    journal = installer.receipt.setdefault(KEY, {"plan_sha256": approved_sha256})
    require(
        journal["plan_sha256"] == approved_sha256,
        "Another policy extension is already recorded",
    )
    new_map = value["new_configmap"]
    actual = installer.existing(new_map)
    if published_uid:
        check_new_map(installer, new_map, published_uid)
        if not journal.get("state"):
            journal.update(state="published", configmap_uid=published_uid)
            installer.save()
    if actual is None:
        require(
            not journal.get("configmap_uid"), "Created policy ConfigMap disappeared"
        )
        journal["state"] = "create-pending"
        installer.save()
        observe(installer, value)
        if guard:
            guard()
        installer.kube("create", "-f", "-", data=json.dumps(new_map))
        actual = installer.existing(new_map)
    else:
        require(
            journal.get("state")
            in {"create-pending", "published", "switching", "observed-paused"},
            "Unrecorded policy ConfigMap appeared",
        )
    uid = check_new_map(installer, new_map, journal.get("configmap_uid"))
    journal.update(state="switching", configmap_uid=uid)
    installer.save()
    # Change the still-paused launcher first; no worker can start on either policy.
    for key in ("worker", "api"):
        current = observe(installer, value)[key]
        if payload(current) == value["after"][key]:
            require(
                journal.get(key, {}).get("state") in {"patch-pending", "observed"},
                "Unrecorded policy reference change appeared",
            )
            journal[key]["state"] = "observed"
            installer.save()
            continue
        meta = current["metadata"]
        require(
            meta.get("resourceVersion"), "Current object resourceVersion unavailable"
        )
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": meta["resourceVersion"],
            },
            *replacements(value["before"][key], value["after"][key]),
        ]
        journal[key] = {"state": "patch-pending", "patch_sha256": digest(patch)}
        installer.save()
        if guard:
            guard()
        installer.kube(
            "patch",
            current["kind"],
            meta["name"],
            "-n",
            installer.env["namespace"],
            "--type=json",
            "--field-manager=superplane-installer",
            "--patch-file=/dev/stdin",
            data=json.dumps(patch),
        )
        require(
            payload(observe(installer, value)[key]) == value["after"][key],
            "Policy reference patch was not observed",
        )
        journal[key]["state"] = "observed"
        installer.save()
    journal["state"] = "observed-paused"
    installer.save()
    return {
        "plan_sha256": approved_sha256,
        "configmap_uid": uid,
        "state": journal["state"],
    }


if __name__ == "__main__":
    from .workspace_policy_extension_cli import main

    raise SystemExit(main())
