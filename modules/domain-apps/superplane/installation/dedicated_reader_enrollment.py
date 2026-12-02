"""Initial reader enrollment into an owned, paused management installation.

IAM and the empty UID-pinned projection are separate reviewed prerequisites.
No full installer execution, native admission, worker activation or credential
rotation occurs here. Plans contain only public manifests and secret hashes.
An attempted apply is observed, never replayed.
"""

import base64
import copy
import json
import re
import secrets
from uuid import UUID, uuid4

from .config import LABEL, digest, image, require
from .dedicated_readers import documents, load_material, prepare_projection, validate
from .manifests import render
from .runtime_maintenance import container, objects, paused, payload, runtime_digests
from .workspace_policy_extension import require_lock

KEY = "dedicated_reader_enrollment"
KIND = "paused-dedicated-reader-enrollment-v1"
HEALTH_ENV = {
    "SUPERPLANE_PROVIDER_HEALTH_URL",
    "SUPERPLANE_PROVIDER_HEALTH_ORG_ID",
    "SUPERPLANE_PROVIDER_HEALTH_WORKSPACE_IDS",
    "SUPERPLANE_PROVIDER_HEALTH_TOKEN",
}


def prepare_prerequisites(installer, terraform_sha256):
    """After reviewed Terraform apply, initialize only its empty auth source.

    Call inside the original Installer.exclusive lock with management inputs.
    Existing material is verified and retained. An uncertain first value write
    is recovered by its recorded version ID, never regenerated or reissued.
    """
    require(
        installer.control_plane_only
        and re.fullmatch(r"[a-f0-9]{64}", terraform_sha256),
        "Reviewed management reader Terraform apply is required",
    )
    require_lock(installer)
    installer.verify_deployment_identity()
    paused(installer, objects(installer))
    name = f"adp/{installer.env['environment']}/superplane/dedicated-reader-auth"
    metadata = installer.json(
        installer.aws("secretsmanager", "describe-secret", "--secret-id", name)
    )
    require(
        not metadata.get("DeletedDate")
        and {"Key": "SuperplaneInstallation", "Value": installer.owner}
        in metadata.get("Tags", []),
        "Terraform-owned reader auth source is missing or foreign",
    )
    journal = installer.receipt.setdefault(
        "reader_prerequisites", {"terraform_sha256": terraform_sha256}
    )
    require(
        journal["terraform_sha256"] == terraform_sha256,
        "Another reader prerequisite plan is recorded",
    )
    versions = metadata.get("VersionIdsToStages", {})
    current = [
        version for version, stages in versions.items() if "AWSCURRENT" in stages
    ]
    if not current:
        require(
            not versions and not journal.get("auth_write_pending"),
            "Observe the previous reader auth value write; never regenerate it",
        )
        version = str(uuid4())
        journal.update(auth_write_pending=version, auth_arn=metadata["ARN"])
        installer.save()
        material = {
            "credential": "Bearer " + secrets.token_urlsafe(40),
            "signing_key": secrets.token_urlsafe(40),
        }
        installer.aws(
            "secretsmanager",
            "put-secret-value",
            "--cli-input-json",
            "file:///dev/stdin",
            data=json.dumps(
                {
                    "SecretId": metadata["ARN"],
                    "ClientRequestToken": version,
                    "SecretString": json.dumps(material),
                }
            ),
        )
        current = [version]
    require(len(current) == 1, "Reader auth source has ambiguous current material")
    if journal.get("auth_write_pending"):
        require(
            current[0] == journal["auth_write_pending"],
            "Reader source changed during initial preparation",
        )
    material, receipt = source(installer, name, current[0])
    require(
        set(material) == {"credential", "signing_key"}
        and all(isinstance(v, str) and len(v) >= 48 for v in material.values()),
        "Reader auth source fields differ",
    )
    journal["auth_source"] = receipt
    journal["projection"] = prepare_projection(installer)
    journal["state"] = "prepared-paused"
    installer.save()
    return copy.deepcopy(journal)


def reference(kind, name, namespace):
    return {"kind": kind, "metadata": {"name": name, "namespace": namespace}}


def owned(installer, value):
    require(
        value is not None
        and value["metadata"].get("labels", {}).get(LABEL) == installer.owner
        and value["metadata"].get("uid")
        and not value["metadata"].get("deletionTimestamp"),
        "Reader enrollment target owner or UID differs",
    )
    return value


def secret_values(value):
    return {
        key: base64.b64decode(raw, validate=True).decode()
        for key, raw in value.get("data", {}).items()
    }


def secret_summary(value):
    if value is None:
        return None
    result = payload(value)
    annotations = result["metadata"].get("annotations", {})
    previous_apply = annotations.pop(
        "kubectl.kubernetes.io/last-applied-configuration", None
    )
    if previous_apply is not None:
        annotations["last_applied_sha256"] = digest(previous_apply)
    data = result.pop("data", {})
    require(not result.get("stringData"), "Stored Secret has unexpected stringData")
    result["data_sha256"] = digest(data)
    result["keys"] = sorted(data)
    return result


def source(installer, name, version=None):
    meta = installer.json(
        installer.aws("secretsmanager", "describe-secret", "--secret-id", name)
    )
    require(
        not meta.get("DeletedDate")
        and {"Key": "SuperplaneInstallation", "Value": installer.owner}
        in meta.get("Tags", []),
        "Reader credential source is not installation-owned",
    )
    result = installer.json(
        installer.aws(
            "secretsmanager",
            "get-secret-value",
            "--secret-id",
            name,
            *(
                ["--version-id", version]
                if version
                else ["--version-stage", "AWSCURRENT"]
            ),
        )
    )
    require(
        result.get("ARN") == meta["ARN"],
        "Reader credential source was replaced during its read",
    )
    value = json.loads(result["SecretString"])
    return value, {
        "name": name,
        "arn": meta["ARN"],
        "version_id": result["VersionId"],
        "sha256": digest(value),
    }


def extend_observation(before, workspace_ids, health_token):
    """Only add the selected workspace purposes; retain every old credential."""
    after = copy.deepcopy(before)
    require(
        isinstance(health_token, str)
        and 48 <= len(health_token) <= 8192
        and all(33 <= ord(c) <= 126 for c in health_token)
        and health_token != before["skypilot-token"],
        "Reader health credential must be distinct and bounded",
    )
    require(
        "skypilot-health-token" not in before
        or before["skypilot-health-token"] == health_token,
        "Reader enrollment cannot rotate an existing health credential",
    )
    grants = json.loads(before["submitters"])
    require(len(grants) == 2, "Observation source must retain monitor and controller")
    for component in ("monitor", "controller"):
        selected = [
            g for g in grants if g["credential"] == before[component + "-credential"]
        ]
        require(
            len(selected) == 1
            and selected[0]["signing_key"] == before[component + "-signing-key"]
            and set(selected[0]["workspaces"]) <= set(workspace_ids),
            "Reader enrollment cannot remove an existing observation grant",
        )
        selected[0]["workspaces"] = sorted(workspace_ids)
    after["submitters"] = json.dumps(grants)
    after["skypilot-health-token"] = health_token
    return after


def snapshots(installer):
    ns, sky = installer.env["namespace"], installer.env["skypilot_namespace"]
    current = objects(installer)
    paused(installer, current)
    runtime = {
        "api": current[0],
        "worker": current[1],
        "binding": current[2],
        "worker_config": current[3],
        "controller": installer.existing(
            reference("Deployment", "superplane-controller", ns)
        ),
        "skypilot": installer.existing(reference("Deployment", "skypilot-api", sky)),
    }
    for value in runtime.values():
        owned(installer, value)
    selected_secrets = {
        "observation": reference("Secret", "superplane-observation", ns),
        "api_health": reference("Secret", "superplane-skypilot-auth", ns),
        "sky_health": reference("Secret", "superplane-skypilot-auth", sky),
        "projection": reference("Secret", "superplane-workspace-access", ns),
        "reader_auth": reference("Secret", "superplane-reader-auth", ns),
        "workspace_observations": reference(
            "Secret", "superplane-workspace-observations", ns
        ),
    }
    selected_secrets = {
        key: installer.existing(ref) for key, ref in selected_secrets.items()
    }
    for key, value in selected_secrets.items():
        if value is not None or key not in {"reader_auth", "workspace_observations"}:
            owned(installer, value)
    return {key: payload(value) for key, value in runtime.items()}, selected_secrets


def runtime_target(installer, before):
    after = copy.deepcopy(before)
    generated = {
        d["metadata"]["name"]: d
        for d in render(installer.env, installer.lock, control_plane_only=True)
        if d["kind"] == "Deployment"
    }
    for key, name, primary_name, fields in (
        ("api", "superplane-api", "superplane-api", HEALTH_ENV),
        (
            "skypilot",
            "skypilot-api",
            "authenticated-transport",
            {"SKYPILOT_HEALTH_TOKEN"},
        ),
    ):
        primary = container(after[key]["spec"]["template"]["spec"], primary_name)
        require(
            not fields & {e["name"] for e in primary["env"]},
            "Reader health configuration already exists; initial enrollment refused",
        )
        desired = container(generated[name]["spec"]["template"]["spec"], primary_name)
        additions = [e for e in desired["env"] if e["name"] in fields]
        require(
            {e["name"] for e in additions} == fields,
            "Reader health rendering is incomplete",
        )
        if key == "api":
            require(
                primary["image"] == image(installer.lock, "superplane-api"),
                "Install the qualified API release before reader enrollment",
            )
        else:
            primary["image"] = image(installer.lock, "superplane-api")
        primary["env"].extend(additions)
    return after


def guard(installer, value):
    require_lock(installer)
    installer.verify_deployment_identity()
    current, _ = snapshots(installer)
    require(
        all(
            row in (value["before"][key], value["after"][key])
            for key, row in current.items()
        ),
        "Original paused installation changed during reader enrollment",
    )


def plan(installer, qualification_sha256, terraform_sha256):
    validate(installer.env, installer.lock)
    require(installer.env.get("dedicated_readers"), "Select explicit reader workspaces")
    require(
        all(
            re.fullmatch(r"[a-f0-9]{64}", v)
            for v in (qualification_sha256, terraform_sha256)
        ),
        "Pin reviewed image and Terraform qualifications",
    )
    installer.verify_deployment_identity()
    before, current_secrets = snapshots(installer)
    projection = current_secrets["projection"]
    require(
        projection["metadata"]["uid"]
        == installer.env["dedicated_readers"]["projection"]["secret_uid"]
        and not projection.get("data")
        and current_secrets["reader_auth"] is None
        and current_secrets["workspace_observations"] is None,
        "Initial reader enrollment requires the empty original projection and absent new Secrets",
    )
    creates = documents(installer.network_environment, installer.lock)
    require(
        all(installer.existing(doc) is None for doc in creates),
        "Reader installation already exists; never duplicate or adopt it",
    )
    observation, old_source = source(installer, installer.env["secrets"]["observation"])
    workspace_ids = sorted(
        w["workspace_id"] for w in installer.env["dedicated_readers"]["workspaces"]
    )
    # A placeholder checks the bounded structural delta without generating or
    # exporting a credential during planning. Apply generates it once in memory.
    extended = extend_observation(
        observation,
        workspace_ids,
        observation.get("skypilot-health-token", "planned-health-token-" + "x" * 48),
    )
    installer.secret_values["observation"] = {"submitters": extended["submitters"]}
    load_material(installer)
    auth, auth_source = source(
        installer,
        installer.env["dedicated_readers"]["auth_secret"],
        installer.secret_versions["dedicated_reader_auth"],
    )
    prospective_secrets = projected_secrets(
        installer, current_secrets, observation, extended, auth
    )
    after = runtime_target(installer, before)
    runtime_images = {
        c["image"]
        for doc in [
            after["api"],
            after["skypilot"],
            *[d for d in creates if d["kind"] == "Deployment"],
        ]
        for c in doc["spec"]["template"]["spec"]["containers"]
    }
    return {
        "kind": KIND,
        "installation_id": installer.owner,
        "release_id": installer.release,
        "environment_sha256": digest(installer.env),
        "qualification_sha256": qualification_sha256,
        "terraform_sha256": terraform_sha256,
        "before": before,
        "after": after,
        "creates": creates,
        "runtime_digests": {
            ref: runtime_digests(installer, ref) for ref in sorted(runtime_images)
        },
        "before_secrets": {
            key: secret_summary(value) for key, value in current_secrets.items()
        },
        "after_secret_keys": {
            key: sorted(doc.get("data", {})) for key, doc in prospective_secrets.items()
        },
        "source": old_source,
        "auth_source": auth_source,
        "workspace_ids": workspace_ids,
        "source_version_id": str(uuid4()),
        "source_change": extended != observation,
        "source_delta": {
            "workspace_ids": workspace_ids,
            "add_health_token": "skypilot-health-token" not in observation,
            "preserve_existing_credentials": True,
        },
    }


def reviewed(installer, value, approved):
    require(
        value["kind"] == KIND
        and digest(value) == approved
        and value["installation_id"] == installer.owner
        and value["release_id"] == installer.release
        and value["environment_sha256"] == digest(installer.env)
        and value["source"]["name"] == installer.env["secrets"]["observation"]
        and value["auth_source"]["name"]
        == installer.env["dedicated_readers"]["auth_secret"]
        and str(UUID(value["source_version_id"])) == value["source_version_id"]
        and value["after"] == runtime_target(installer, value["before"])
        and value["creates"] == documents(installer.network_environment, installer.lock)
        and value["workspace_ids"]
        == sorted(
            w["workspace_id"] for w in installer.env["dedicated_readers"]["workspaces"]
        ),
        "Reader enrollment differs from the exact reviewed plan",
    )


def publish_source(installer, value, before, after):
    if not value["source_change"]:
        require(after == before, "Reviewed credential source delta changed")
        return before
    change = value["source"]
    candidate = value["source_version_id"]
    journal = installer.receipt[KEY]
    journal["source_state"] = "candidate-write-pending"
    installer.save()
    # Stage without moving AWSCURRENT; a concurrent owner remains authoritative.
    installer.aws(
        "secretsmanager",
        "put-secret-value",
        "--cli-input-json",
        "file:///dev/stdin",
        data=json.dumps(
            {
                "SecretId": change["arn"],
                "ClientRequestToken": candidate,
                "VersionStages": ["reader-enrollment-" + candidate],
                "SecretString": json.dumps(after),
            }
        ),
    )
    journal["source_state"] = "promotion-pending"
    installer.save()
    require_lock(installer)
    installer.aws(
        "secretsmanager",
        "update-secret-version-stage",
        "--secret-id",
        change["arn"],
        "--version-stage",
        "AWSCURRENT",
        "--move-to-version-id",
        candidate,
        "--remove-from-version-id",
        change["version_id"],
    )
    observed, receipt = source(installer, change["name"])
    require(
        observed == after and receipt["version_id"] == candidate,
        "Reader source promotion was not acknowledged; observe without replay",
    )
    journal["source_state"] = "published"
    journal["source_after"] = receipt
    installer.save()
    return after


def projected_secrets(installer, current, before_source, after_source, auth):
    """Preserve every unrelated live grant/key; only named reader purposes change."""
    selected = {
        key: payload(value) if value is not None else None
        for key, value in current.items()
    }
    selected["projection"] = copy.deepcopy(current["projection"])
    observation = secret_values(current["observation"])
    for key, value in before_source.items():
        if key != "submitters":
            require(
                observation.get(key) == value,
                "Live observation credential differs from its original source",
            )
    grants = json.loads(observation["submitters"])
    old_grants = json.loads(before_source["submitters"])
    new_grants = json.loads(after_source["submitters"])
    for old, new in zip(old_grants, new_grants, strict=True):
        matches = [
            index
            for index, grant in enumerate(grants)
            if grant["submitter_id"] == old["submitter_id"]
        ]
        require(
            len(matches) == 1 and grants[matches[0]] == old,
            "Live observation grant differs from the preserved source",
        )
        grants[matches[0]] = new
    reader = {
        "submitter_id": installer.owner + "-reader",
        **auth,
        "workspaces": [],
        "lease_scopes": [
            f"workspace_reader/{installer.env['org_id']}/{w['workspace_id']}"
            for w in sorted(
                installer.env["dedicated_readers"]["workspaces"],
                key=lambda w: w["workspace_id"],
            )
        ],
    }
    require(
        all(
            g["submitter_id"] != reader["submitter_id"]
            and g["credential"] != reader["credential"]
            for g in grants
        ),
        "Reader observation identity already exists or collides",
    )
    grants.append(reader)
    observation["submitters"] = json.dumps(grants)
    observation["skypilot-health-token"] = after_source["skypilot-health-token"]
    values = {"observation": observation}
    for key in ("api_health", "sky_health"):
        existing = secret_values(current[key])
        require(
            existing.get("token") == before_source["skypilot-token"]
            and "health-token" not in existing,
            "SkyPilot source or existing health credential differs",
        )
        values[key] = {
            **existing,
            "health-token": after_source["skypilot-health-token"],
        }
    values["reader_auth"] = {"credential": auth["credential"]}
    values["workspace_observations"] = {
        w["workspace_id"] + suffix: after_source[source_key]
        for w in installer.env["dedicated_readers"]["workspaces"]
        for suffix, source_key in (
            (".credential", "controller-credential"),
            (".signing-key", "controller-signing-key"),
        )
    }
    for key, data in values.items():
        if selected[key] is None:
            name = (
                "superplane-reader-auth"
                if key == "reader_auth"
                else "superplane-workspace-observations"
            )
            selected[key] = {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": name,
                    "namespace": installer.env["namespace"],
                    "labels": {LABEL: installer.owner},
                },
                "type": "Opaque",
            }
        selected[key]["data"] = {
            k: base64.b64encode(v.encode()).decode() for k, v in data.items()
        }
    return selected


def contains(observed, expected):
    """Allow server-defaulted map fields, never extra RBAC rules or list entries."""
    if isinstance(expected, dict):
        return isinstance(observed, dict) and all(
            k in observed and contains(observed[k], v) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(observed, list)
            and len(observed) == len(expected)
            and all(contains(a, b) for a, b in zip(observed, expected, strict=True))
        )
    return observed == expected


def serving(installer, deployment, expected, digests):
    namespace = deployment["metadata"]["namespace"]
    selector = deployment["spec"]["selector"]
    require(
        set(selector) == {"matchLabels"} and selector["matchLabels"],
        "Reader consumer selector differs",
    )
    label = ",".join(f"{k}={v}" for k, v in sorted(selector["matchLabels"].items()))

    def inventory(kind):
        return installer.json(
            installer.kube("get", kind, "-n", namespace, "-l", label, "-o", "json")
        )["items"]

    def controlled(value, kind, uids):
        return any(
            r.get("kind") == kind
            and r.get("uid") in uids
            and r.get("controller") is True
            for r in value["metadata"].get("ownerReferences", [])
        )

    replicas = {
        r["metadata"]["uid"]
        for r in inventory("replicasets")
        if controlled(r, "Deployment", {deployment["metadata"]["uid"]})
    }
    pods = [
        p
        for p in inventory("pods")
        if p.get("status", {}).get("phase") not in {"Succeeded", "Failed"}
    ]
    require(
        len(pods) == deployment["spec"].get("replicas", 1),
        "Reader consumer pod census has not settled",
    )
    for pod in pods:
        require(
            controlled(pod, "ReplicaSet", replicas)
            and not pod["metadata"].get("deletionTimestamp"),
            "Reader consumer pod owner differs",
        )
        statuses = {s["name"]: s for s in pod["status"].get("containerStatuses", [])}
        for desired in expected["spec"]["template"]["spec"]["containers"]:
            actual = container(pod["spec"], desired["name"])
            status = statuses.get(desired["name"], {})
            require(
                actual["image"] == desired["image"]
                and status.get("ready") is True
                and status.get("imageID", "").rsplit("@", 1)[-1]
                in digests[desired["image"]]
                and all(e in actual.get("env", []) for e in desired.get("env", [])),
                "Reader consumer image, environment or readiness differs",
            )
    return [{"name": p["metadata"]["name"], "uid": p["metadata"]["uid"]} for p in pods]


def apply_locked(installer, value, approved):
    reviewed(installer, value, approved)
    require(
        KEY not in installer.receipt,
        "Observe attempted reader enrollment; never replay",
    )
    require_lock(installer)
    installer.verify_deployment_identity()
    current, current_secrets = snapshots(installer)
    require(
        current == value["before"]
        and {k: secret_summary(v) for k, v in current_secrets.items()}
        == value["before_secrets"],
        "Reader enrollment targets changed after review",
    )
    before_source, source_receipt = source(installer, value["source"]["name"])
    auth, auth_receipt = source(installer, value["auth_source"]["name"])
    require(
        source_receipt == value["source"] and auth_receipt == value["auth_source"],
        "Reader sources changed after review",
    )
    require(
        all(installer.existing(doc) is None for doc in value["creates"]),
        "Reader resources appeared after review",
    )
    after_source = extend_observation(
        before_source,
        value["workspace_ids"],
        before_source.get("skypilot-health-token") or secrets.token_urlsafe(40),
    )
    targets = projected_secrets(
        installer, current_secrets, before_source, after_source, auth
    )
    require(
        {key: sorted(doc.get("data", {})) for key, doc in targets.items()}
        == value["after_secret_keys"],
        "Credential key delta differs from the reviewed plan",
    )
    installer.receipt[KEY] = {"plan_sha256": approved, "state": "source-pending"}
    installer.save()
    publish_source(installer, value, before_source, after_source)
    journal = installer.receipt[KEY]
    journal["after_secrets"] = {
        key: secret_summary(doc) for key, doc in targets.items()
    }
    journal["state"] = "kubernetes-pending"
    installer.save()
    for key, doc in targets.items():
        if key == "projection":
            continue  # Only the renewer may publish kubeconfigs into this UID.
        guard(installer, value)
        require(
            secret_summary(installer.existing(doc)) == value["before_secrets"][key],
            "Credential projection changed before its write",
        )
        installer.apply([doc])
    for key in ("skypilot", "api"):
        guard(installer, value)
        desired = value["after"][key]
        live = owned(installer, installer.existing(desired))
        require(
            payload(live) == value["before"][key],
            "Reader consumer changed before enrollment",
        )
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": live["metadata"]["uid"]},
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": live["metadata"]["resourceVersion"],
            },
            {
                "op": "replace",
                "path": "/spec/template/spec/containers",
                "value": desired["spec"]["template"]["spec"]["containers"],
            },
        ]
        installer.kube(
            "patch",
            "Deployment",
            desired["metadata"]["name"],
            "-n",
            desired["metadata"]["namespace"],
            "--type=json",
            "--patch-file=/dev/stdin",
            data=json.dumps(patch),
        )
    for doc in value["creates"]:
        guard(installer, value)
        require(
            installer.existing(doc) is None, "Reader resource appeared before creation"
        )
        installer.apply([doc])
    journal["state"] = "awaiting-verification"
    installer.save()
    return observe(installer, value, approved)


def observe(installer, value, approved):
    """Read actual completion after an attempt; never activate or replay effects."""
    reviewed(installer, value, approved)
    installer.verify_deployment_identity()
    current, current_secrets = snapshots(installer)
    require(
        current == value["after"], "Reader consumer rollout configuration is incomplete"
    )
    journal = installer.receipt[KEY]
    source_after, source_receipt = source(installer, value["source"]["name"])
    require(
        source_receipt == journal.get("source_after", value["source"]),
        "Observation source changed after reader enrollment",
    )
    _, auth_receipt = source(installer, value["auth_source"]["name"])
    require(
        auth_receipt == value["auth_source"],
        "Reader authentication source changed after enrollment",
    )
    for key, expected in journal["after_secrets"].items():
        actual = secret_summary(current_secrets[key])
        # Newly created Secrets gain a UID; existing Secret UIDs stay exact.
        if expected is not None and "uid" not in expected["metadata"]:
            actual = copy.deepcopy(actual)
            actual["metadata"].pop("uid", None)
        require(
            actual == expected,
            "Reader credential projection differs from its recorded result",
        )
    for doc in value["creates"]:
        actual = owned(installer, installer.existing(doc))
        recorded = [
            r
            for r in installer.receipt["objects"]
            if (r["kind"], r["name"], r.get("namespace"))
            == (doc["kind"], doc["metadata"]["name"], doc["metadata"]["namespace"])
        ]
        require(
            len(recorded) == 1
            and recorded[0]["uid"] == actual["metadata"]["uid"]
            and contains(actual, doc),
            "Created reader object changed identity or scope",
        )
    pods = {}
    for doc in [
        value["after"]["api"],
        value["after"]["skypilot"],
        *[d for d in value["creates"] if d["kind"] == "Deployment"],
    ]:
        installer.kube(
            "rollout",
            "status",
            "deployment/" + doc["metadata"]["name"],
            "-n",
            doc["metadata"]["namespace"],
            "--timeout=60s",
            timeout=65,
        )
        actual = owned(installer, installer.existing(doc))
        status = actual.get("status", {})
        desired = actual["spec"].get("replicas", 1)
        require(
            desired > 0
            and status.get("observedGeneration") == actual["metadata"]["generation"]
            and status.get("updatedReplicas") == status.get("readyReplicas") == desired,
            "Reader enrollment rollout is not ready",
        )
        pods[doc["metadata"]["name"]] = serving(
            installer, actual, doc, value["runtime_digests"]
        )
    health = installer.kube(
        "exec",
        "deployment/superplane-api",
        "-n",
        installer.env["namespace"],
        "-c",
        "superplane-api",
        "--",
        "python",
        "-c",
        "import asyncio; from app.services.provider_health import installed_skypilot_health; assert asyncio.run(installed_skypilot_health()), 'Installed provider health unavailable'",
    )
    require(health.returncode == 0, "Installed health-only provider read failed")
    guard(installer, value)
    journal["pods"] = pods
    journal["state"] = "installed-paused"
    installer.receipt["status"] = "dedicated-readers-enrolled-paused"
    installer.save()
    return {
        "state": "installed-paused",
        "workspace_execution_ready": False,
        "native_activation_required": True,
        "projection_uid": current_secrets["projection"]["metadata"]["uid"],
    }
