"""Reconcile supported same-version SkyPilot state; never migrate an old store."""

from .config import LABEL, image, require
from .image_provenance import SKYPILOT_BUILD_CONTRACT
from .skypilot_state import preflight, validate


def check(installer, *, deployed_candidate=False):
    require(
        installer.lock["image_sources"]["skypilot-api"].get("build_contract")
        == SKYPILOT_BUILD_CONTRACT,
        "SkyPilot release needs a verified retained-state candidate",
    )
    validate(installer.env)
    require(
        installer.env.get("skypilot_request_state"),
        "SkyPilot upgrade requires retained request state",
    )
    state = preflight(installer)
    deployment = installer.json(
        installer.kube(
            "get",
            "deployment",
            "skypilot-api",
            "-n",
            installer.env["skypilot_namespace"],
            "-o",
            "json",
        )
    )
    spec = deployment.get("spec", {})
    pod = spec.get("template", {}).get("spec", {})
    backend = next(
        (
            container
            for container in pod.get("containers", [])
            if container["name"] == "skypilot-api"
        ),
        {},
    )
    variables = {item["name"]: item.get("value") for item in backend.get("env", [])}
    require(
        deployment.get("metadata", {}).get("labels", {}).get(LABEL) == installer.owner
        and spec.get("replicas") == 1
        and spec.get("strategy", {}).get("type") == "Recreate"
        and variables.get("ADP_SKYPILOT_STATE_CLAIM") == state["uid"]
        and variables.get("HOME") == "/home/sky"
        and any(
            volume.get("name") == "sky-state"
            and volume.get("persistentVolumeClaim", {}).get("claimName")
            == state["claim"]
            for volume in pod.get("volumes", [])
        )
        and any(
            mount.get("name") == "sky-state" and mount.get("mountPath") == "/home/sky"
            for mount in backend.get("volumeMounts", [])
        )
        and (
            not deployed_candidate
            or backend.get("image") == image(installer.lock, "skypilot-api")
        ),
        "Installed SkyPilot is not the owned single-writer retained-state runtime",
    )
    prefix = (
        "exec",
        "deployment/skypilot-api",
        "-n",
        installer.env["skypilot_namespace"],
        "-c",
        "skypilot-api",
        "--",
        "python3",
    )
    version = installer.kube(
        *prefix,
        "-c",
        "from importlib.metadata import version; print(version('skypilot'))",
    ).stdout.strip()
    require(
        version == "0.14.3",
        "Unsupported old SkyPilot state requires explicit recovery, not automatic migration",
    )
    database = installer.json(
        installer.kube(*prefix, "/skypilot-bootstrap/bootstrap.py", "--check-database")
    )
    require(
        database.get("dialect") == "postgresql"
        and database.get("tls") is True
        and database.get("database") == installer.env["database"]["database"]
        and database.get("schema") == installer.env["database"]["skypilot_schema"]
        and database.get("config_matches") is True,
        "SkyPilot database and retained volume are not a compatible initialized pair",
    )
    return {
        "version": version,
        "state": state,
        "schema": database["schema"],
        "candidate": image(installer.lock, "skypilot-api"),
    }
