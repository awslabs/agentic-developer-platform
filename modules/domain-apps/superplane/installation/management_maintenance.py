"""Management credential setup composed into the existing paused maintenance."""

from copy import deepcopy
import json

from .config import require
from .credential_controller import NAME, registration_job


def matches(actual, expected):
    if isinstance(expected, dict):
        if expected.get("kind") == "NetworkPolicy" and isinstance(actual, dict):
            # Kubernetes omits empty rule lists in readback. Keep policyTypes
            # exact: the omitted list still denies traffic in that direction.
            actual, expected = (
                {**doc, "spec": {"ingress": [], "egress": [], **doc["spec"]}}
                if isinstance(doc.get("spec"), dict)
                else doc
                for doc in (actual, expected)
            )
        return isinstance(actual, dict) and all(
            key in actual and matches(actual[key], value)
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(matches(a, b) for a, b in zip(actual, expected, strict=True))
        )
    return actual == expected


def key(doc):
    return (doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"])


def replace_named(current, desired, names):
    require(
        len({v["name"] for v in current}) == len(current), "Duplicate API projection"
    )
    return [v for v in current if v["name"] not in names] + [
        deepcopy(v) for v in desired if v["name"] in names
    ]


def documents(installer, pod):
    """Select maintained renderer outputs; never touch worker or Secret objects."""
    from .manifests import render

    env = installer.network_environment
    require(
        env.get("management_workspace") and env.get("credential_controller"),
        "Management setup requires installed authority configuration",
    )
    docs = render(env, installer.lock, control_plane_only=installer.control_plane_only)
    desired = next(
        d
        for d in docs
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "superplane-api"
    )["spec"]["template"]["spec"]
    api = next(c for c in pod["containers"] if c["name"] == "superplane-api")
    expected_api = next(
        c for c in desired["containers"] if c["name"] == "superplane-api"
    )
    volumes = {"management-workspace", "management-members", "controller-profiles"}
    variables = {
        "SUPERPLANE_MANAGEMENT_WORKSPACE_CONFIG_FILE",
        "SUPERPLANE_WORKSPACE_CREDENTIALS_DIR",
        "SUPERPLANE_CONTROLLER_PROFILES_FILE",
    }
    pod["volumes"] = replace_named(pod["volumes"], desired["volumes"], volumes)
    api["volumeMounts"] = replace_named(
        api["volumeMounts"], expected_api["volumeMounts"], volumes
    )
    api["env"] = replace_named(api["env"], expected_api["env"], variables)
    configmaps = {
        v["configMap"]["name"]
        for v in desired["volumes"]
        if v["name"] in volumes and "configMap" in v
    }
    selected = [
        d
        for d in docs
        if d["metadata"]["name"] == NAME
        or d["kind"] == "ConfigMap"
        and (
            d["metadata"]["name"] in configmaps
            or d["metadata"]["name"].startswith(NAME + "-")
        )
        or d["kind"] in {"ClusterRole", "ClusterRoleBinding"}
        and d["metadata"]["name"] == "superplane-management-allocation-nodes"
    ]
    require(
        all(d["kind"] != "Secret" for d in selected),
        "Setup cannot replace credential Secrets",
    )
    return selected


def projection_identities(installer):
    """Read only Secret identities; never persist or replace credential values."""
    account = installer.existing(
        {
            "kind": "ServiceAccount",
            "metadata": {
                "name": "superplane-api",
                "namespace": installer.env["namespace"],
            },
        }
    )
    require(
        account is not None
        and account["metadata"].get("annotations", {}).get("eks.amazonaws.com/role-arn")
        == installer.env["management_workspace"]["bootstrap_role_arn"],
        "Installed API role differs from management setup",
    )
    for authority in installer.env["credential_controller"]["authorities"]:
        projection = authority["document"]["projection"]
        for name, uid in [
            ("namespace", "namespace_uid"),
            ("reader_secret", "reader_secret_uid"),
            ("mutator_secret", "mutator_secret_uid"),
        ]:
            args = [
                "get",
                "namespace" if name == "namespace" else "secret",
                projection[name],
            ]
            if name != "namespace":
                args += ["-n", projection["namespace"]]
            result = installer.kube(*args, "-o", "jsonpath={.metadata.uid}")
            require(
                result.stdout.strip() == projection[uid],
                "Installed credential projection identity changed",
            )


def preserve_profiles(installer, api):
    """A setup may add profiles, never remove or rewrite dedicated ones."""
    from .controller_profiles import FILENAME

    volumes = api["spec"]["template"]["spec"].get("volumes", [])
    old = [v for v in volumes if v["name"] == "controller-profiles"]
    if not old:
        return
    doc = {
        "kind": "ConfigMap",
        "metadata": {
            "name": old[0]["configMap"]["name"],
            "namespace": installer.env["namespace"],
        },
    }
    current = installer.existing(doc)
    require(current is not None, "Existing dedicated profiles are unavailable")
    prior = json.loads(current["data"][FILENAME])
    candidate = installer.env["controller_profiles"]
    require(
        set(prior) == set(candidate) and prior["version"] == candidate["version"],
        "Profile document contract changed",
    )
    for tenant, config in prior["tenants"].items():
        next_config = candidate["tenants"].get(tenant, {})
        require(
            {k: v for k, v in config.items() if k != "registered_profiles"}
            == {k: v for k, v in next_config.items() if k != "registered_profiles"},
            "Existing workspace profile configuration changed",
        )
        require(
            all(
                next_config.get("registered_profiles", {}).get(k) == v
                for k, v in config.get("registered_profiles", {}).items()
            ),
            "Existing dedicated profile changed",
        )


def plan(installer, api, pod, previous=None):
    from .runtime_maintenance import payload, runtime_digests

    selected = documents(installer, pod)
    projection_identities(installer)
    preserve_profiles(installer, api)
    if previous is None:
        previous = [
            payload(v) if (v := installer.existing(d)) is not None else None
            for d in selected
        ]
    require(len(previous) == len(selected), "Management setup roster changed")
    for before, desired in zip(previous, selected, strict=True):
        require(
            before is None or key(before) == key(desired) and matches(before, desired),
            "Existing management foundation differs from reviewed setup",
        )
    deployment = next(d for d in selected if d["kind"] == "Deployment")
    reference = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
    return {
        "before": previous,
        "documents": selected,
        "registration_job": registration_job(
            installer.network_environment, installer.lock, installer.run_id
        ),
        "runtime_image_digests": runtime_digests(installer, reference),
    }


def observe(installer, value):
    from .runtime_maintenance import payload

    projection_identities(installer)
    saved = installer.receipt.get("management_setup_objects", {})
    states = []
    for before, desired in zip(value["before"], value["documents"], strict=True):
        actual = installer.existing(desired)
        token = "|".join(x or "" for x in key(desired))
        if actual is None:
            require(
                before is None and token not in saved,
                "Management foundation disappeared",
            )
            states.append("absent")
            continue
        require(matches(actual, desired), "Management foundation drifted")
        if before is not None:
            require(payload(actual) == before, "Existing management foundation changed")
        else:
            require(
                saved.get(token) == actual["metadata"]["uid"],
                "Unconfirmed management create; inspect original receipt before replay",
            )
        states.append("present")
    return states


def apply(installer, value, check):
    """Existing conditional writes, registration Job and rollout in one lock."""
    stages = [d for d in value["documents"] if d["kind"] != "Deployment"]
    stages += [value["registration_job"]]
    stages += [d for d in value["documents"] if d["kind"] == "Deployment"]
    for doc in stages:
        check()
        if doc["kind"] != "Job":
            states = observe(installer, value)
            if states[value["documents"].index(doc)] == "present":
                continue
        current = installer.existing(doc)
        token = "|".join(x or "" for x in key(doc))
        if current is None:
            installer.apply([doc])
            current = installer.existing(doc)
            require(
                current is not None and matches(current, doc),
                "Management object write not observed",
            )
            installer.receipt.setdefault("management_setup_objects", {})[token] = (
                current["metadata"]["uid"]
            )
            installer.save()
        else:
            require(
                current["metadata"].get("uid")
                == installer.receipt.get("management_setup_objects", {}).get(token)
                and matches(current, doc),
                "Registration Job identity changed",
            )
        if doc["kind"] == "Job":
            installer.wait_job(doc)
            installer.receipt["credential_authority_registration"] = {
                "job": doc["metadata"]["name"],
                "authority_ids": [
                    a["authority_id"]
                    for a in installer.env["credential_controller"]["authorities"]
                ],
                "live_workspace_execution_verified": False,
            }
            installer.save()
    deployment = next(d for d in value["documents"] if d["kind"] == "Deployment")
    installer.kube(
        "rollout",
        "status",
        "deployment/" + deployment["metadata"]["name"],
        "-n",
        installer.env["namespace"],
        f"--timeout={installer.env['timeout_seconds']}s",
        timeout=installer.env["timeout_seconds"] + 30,
    )
    observe(installer, value)
    from .runtime_maintenance import api_pods

    current = installer.existing(deployment)
    pods = api_pods(installer, current)
    active = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    require(bool(active), "Credential controller has no actual owned pod")
    for pod in active:
        state = next(
            (
                s
                for s in pod.get("status", {}).get("containerStatuses", [])
                if s["name"] == NAME
            ),
            {},
        )
        require(
            state.get("ready") is True
            and state.get("imageID", "").rsplit("@", 1)[-1]
            in value["runtime_image_digests"],
            "Actual credential controller image or readiness differs",
        )
