"""Validate exact Product Context release inputs before a grouped rollout."""

import argparse
import ast
import hashlib
import json
import os
import re
import runpy
import subprocess
import tempfile
from pathlib import Path


COMPONENTS = {"gateway", "door", "ingestion", "task-runtime", "cli", "frontend"}
CONTAINERS = {"gateway", "door", "ingestion", "task-runtime"}
CONTEXT_BUILDS = {"context-mcp": "door", "ingestion": "ingestion"}
SOURCE = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE = re.compile(r"[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+@sha256:[0-9a-f]{64}")
HEAD = re.compile(r"[a-z0-9_]+")
RETAINED_STATE = {"native_sources", "prior_evidence", "tombstones", "encryption_state"}
S3_URI = re.compile(r"s3://([a-z0-9.-]+)/([a-zA-Z0-9/_-]+\.json)")
ETAG = re.compile(r'"[0-9a-f]{32}(?:-[0-9]+)?"')


def rehearse_recovery(active, recovery, before, after, activation_count):
    """Refuse rollback unless a prior compatible receipt preserves retained data."""
    if type(activation_count) is not int or activation_count != 1:
        raise ValueError("Recovery must be the second and final activation")
    if not isinstance(active, dict) or not isinstance(recovery, dict) or any(
        not isinstance(receipt.get("components"), dict)
        or set(receipt["components"]) != COMPONENTS
        or not SOURCE.fullmatch(str(receipt.get("build_revision", "")))
        for receipt in (active, recovery)
    ):
        raise ValueError("Recovery requires exact release receipts")
    if (active.get("schema_heads") != recovery.get("schema_heads")
            or not isinstance(active.get("schema_heads"), dict)
            or set(active["schema_heads"]) != {"context", "gateway"}):
        raise ValueError("Rollback would downgrade required schema")
    if active["build_revision"] == recovery["build_revision"]:
        raise ValueError("Recovery must name a distinct reviewed release")
    for receipt in (active, recovery):
        for component in CONTAINERS:
            image = receipt["components"][component].get("image", "")
            if not isinstance(image, str) or not IMAGE.fullmatch(image):
                raise ValueError("Recovery image must be immutable")
    if (not isinstance(before, dict) or set(before) != RETAINED_STATE
            or not isinstance(after, dict) or set(after) != RETAINED_STATE
            or any(not isinstance(value, str) or not DIGEST.fullmatch(value)
                   for value in before.values()) or before != after):
        raise ValueError("Recovery changed retained state")
    return {"activation": 2, "source_revision": recovery["build_revision"],
            "schema_heads": recovery["schema_heads"], "retained_state": after}


def ingestion_schedule_only(before, after):
    """Compare source text without executing shell; unknown syntax fails closed."""
    def retained(text):
        lines, schedules = [], set()
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            # Accept only standalone assignments. In particular, never strip a
            # schedule-looking line from a multiline string or shell command.
            if "$(" in line or not re.fullmatch(
                r'[A-Z][A-Z0-9_]*=(?:"[^"\\`]*"|[a-zA-Z0-9_./:-]+)(?:\s+#.*)?', line,
            ):
                raise ValueError("Unsupported configuration syntax")
            schedule = re.fullmatch(
                r'(INGESTION_(?:REFRESH|MAINTENANCE)_SCHEDULE)="\$\{\1:-'
                r'[0-9*/,-]+(?: [0-9*/,-]+){4}\}"', line,
            )
            if schedule:
                if schedule[1] in schedules:
                    raise ValueError("Duplicate ingestion schedule")
                schedules.add(schedule[1])
            else:
                lines.append(line)
        return lines

    try:
        return isinstance(before, str) and isinstance(after, str) and retained(before) == retained(after)
    except ValueError:
        return False


def validate_candidate(receipt, *, approved_sources, source_heads, changed_paths, observed_builds,
                       configuration_sources=None):
    """Compare a proposed receipt with independently selected sources and build readback."""
    if not isinstance(receipt, dict) or set(receipt) != {
        "schema_version", "baseline_revision", "build_revision", "components", "schema_heads",
    } or receipt["schema_version"] != 1 or not isinstance(receipt["build_revision"], str) \
            or not SOURCE.fullmatch(receipt["build_revision"]) \
            or not isinstance(receipt["baseline_revision"], str) \
            or not SOURCE.fullmatch(receipt["baseline_revision"]):
        raise ValueError("Invalid release receipt")
    components = receipt["components"]
    if not isinstance(components, dict) or set(components) != COMPONENTS \
            or not isinstance(approved_sources, dict) or set(approved_sources) != COMPONENTS:
        raise ValueError("Missing release component or approved source")
    for name, component in components.items():
        expected_fields = {"source_revision", "digest", "image"} if name in CONTAINERS else {
            "source_revision", "digest",
        }
        if not isinstance(component, dict) or set(component) != expected_fields \
                or not isinstance(component["source_revision"], str) \
                or not SOURCE.fullmatch(component["source_revision"]) \
                or component["source_revision"] != approved_sources[name] \
                or not isinstance(component["digest"], str) or not DIGEST.fullmatch(component["digest"]):
            raise ValueError(f"Unapproved or unpinned {name} component")
        if name in CONTAINERS and (not isinstance(component["image"], str)
                                   or not IMAGE.fullmatch(component["image"])
                                   or not component["image"].endswith("@" + component["digest"])):
            raise ValueError(f"Image digest differs from {name} receipt")
    heads = receipt["schema_heads"]
    if not isinstance(heads, dict) or set(heads) != {"context", "gateway"} \
            or not isinstance(source_heads, dict) or set(source_heads) != set(heads):
        raise ValueError("Both schema heads are required")
    for name, revisions in heads.items():
        if not isinstance(revisions, list) or not revisions or any(
            not isinstance(head, str) or not HEAD.fullmatch(head) for head in revisions
        ) or revisions != source_heads[name]:
            raise ValueError(f"{name} schema heads differ from selected source")
    if not isinstance(changed_paths, list) or any(not isinstance(path, str) for path in changed_paths) \
            or not isinstance(observed_builds, dict):
        raise ValueError("Build selection requires changed paths and observed builds")
    selector = runpy.run_path(str(Path(__file__).with_name("select-build-images.py")))["select_images"]
    if set(selector(changed_paths)) & {"litellm-proxy", "deepwiki"} or any(
        path.startswith("modules/agent-context/manifests/") and path.rsplit("/", 1)[-1].startswith(
            ("zoekt", "litellm", "deepwiki")
        ) or path in {"modules/agent-context/scripts/resolve-deepwiki-image.sh",
                      "modules/agent-context/scripts/ensure-zoekt-auth.py"}
        or (path == "modules/agent-context/config.env" and not (
            isinstance(configuration_sources, tuple) and len(configuration_sources) == 2
            and ingestion_schedule_only(*configuration_sources)
        ))
        for path in changed_paths
    ):
        raise ValueError("Retained component changes require a separate approved promotion")
    for image in selector(changed_paths):
        build = observed_builds.get(image)
        if not isinstance(build, dict) or set(build) != {"source_revision", "digest"} \
                or build["source_revision"] != receipt["build_revision"] \
                or not isinstance(build["digest"], str) or not DIGEST.fullmatch(build["digest"]):
            raise ValueError(f"Missing exact build for {image}")
        component = CONTEXT_BUILDS.get(image)
        if component and (build["digest"] != components[component]["digest"]
                          or build["source_revision"] != components[component]["source_revision"]):
            raise ValueError(f"{image} build differs from release receipt")
    return receipt


def migration_heads(directory):
    revisions = {}
    for path in (directory / "versions").glob("*.py"):
        values = {}
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in {"revision", "down_revision"}:
                        values[target.id] = ast.literal_eval(node.value)
        if "revision" not in values or "down_revision" not in values:
            raise ValueError("Migration lacks revision lineage")
        revisions[values["revision"]] = values["down_revision"]
    ancestors = {ancestor for parents in revisions.values() for ancestor in (
        parents if isinstance(parents, tuple) else (parents,)
    ) if ancestor is not None}
    heads = sorted(set(revisions) - ancestors)
    if not heads:
        raise ValueError("No migration head")
    return heads


def preflight(receipt_bytes, approved_digest, repository, environment, read):
    if not isinstance(approved_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", approved_digest) \
            or hashlib.sha256(receipt_bytes).hexdigest() != approved_digest:
        raise ValueError("Release receipt does not match approved digest")
    receipt = json.loads(receipt_bytes)
    source = read(["git", "rev-parse", "HEAD"]).strip()
    if source != receipt["build_revision"]:
        raise ValueError("Build source differs from selected checkout")
    baseline = receipt["baseline_revision"]
    if not SOURCE.fullmatch(baseline) or subprocess.run(
        ["git", "merge-base", "--is-ancestor", baseline, source], cwd=repository, check=False,
    ).returncode:
        raise ValueError("Release baseline is not an ancestor of selected source")
    changed = read(["git", "diff", "--no-renames", "--name-only", "-z", baseline, source, "--"])
    changed_paths = changed.split("\0")[:-1]
    selected = runpy.run_path(str(Path(__file__).with_name("select-build-images.py")))["select_images"]
    builds = {}
    for image in sorted(set(selected(changed_paths)) | set(CONTEXT_BUILDS)):
        component = CONTEXT_BUILDS.get(image)
        image_source = receipt["components"][component]["source_revision"] if component else source
        repo_name = f"adp-{environment}-agent-context-{image}"
        details = json.loads(read(["aws", "ecr", "describe-images", "--repository-name", repo_name,
                                   "--image-ids", f"imageTag={image_source}", "--output", "json"]))["imageDetails"]
        if len(details) != 1 or image_source not in details[0].get("imageTags", []):
            raise ValueError(f"Exact {image} build unavailable")
        digest = details[0]["imageDigest"]
        if component:
            expected = f"{os.environ['ECR_REGISTRY']}/{repo_name}@{digest}"
            if receipt["components"][component]["image"] != expected:
                raise ValueError(f"{image} repository or digest differs from receipt")
        if image in selected(changed_paths):
            builds[image] = {"source_revision": image_source, "digest": digest}
    source_heads = {
        "context": migration_heads(repository / "modules/agent-context/alembic"),
        "gateway": migration_heads(repository / "modules/gateway/alembic"),
    }
    config = "modules/agent-context/config.env"
    configuration_sources = tuple(read(["git", "show", f"{revision}:{config}"])
                                  for revision in (baseline, source)) if config in changed_paths else None
    validate_candidate(receipt, approved_sources={
        name: component["source_revision"] for name, component in receipt["components"].items()
    }, source_heads=source_heads, changed_paths=changed_paths, observed_builds=builds,
        configuration_sources=configuration_sources)
    return {"ADP_RELEASE_DOOR_IMAGE": receipt["components"]["door"]["image"],
            "ADP_RELEASE_INGESTION_IMAGE": receipt["components"]["ingestion"]["image"]}


def read_ledger(bucket, key):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "activation.json"
        response = json.loads(subprocess.check_output(
            ["aws", "s3api", "get-object", "--bucket", bucket, "--key", key, str(path)], text=True))
        return json.loads(path.read_text()), response["ETag"]


def write_ledger(bucket, key, ledger, etag):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "activation.json"
        path.write_text(json.dumps(ledger, sort_keys=True))
        subprocess.run(["aws", "s3api", "put-object", "--bucket", bucket, "--key", key,
                        "--body", str(path), "--content-type", "application/json",
                        "--server-side-encryption", "AES256",
                        "--if-match", etag], check=True, capture_output=True)


def reserve_activation(receipt_bytes, receipt_digest, ledger_uri, receipt_uri, namespace, run_id):
    """Reserve each grouped attempt in a pre-existing, conditionally updated private ledger."""
    selected = S3_URI.fullmatch(ledger_uri or "")
    approved = S3_URI.fullmatch(receipt_uri or "")
    if (not selected or not approved or selected[1] != approved[1]
            or selected[2] == approved[2] or not re.fullmatch(r"[a-z0-9-]+", namespace or "")
            or not re.fullmatch(r"[0-9]+/[0-9]+", run_id or "")
            or not re.fullmatch(r"[0-9a-f]{64}", receipt_digest or "")
            or hashlib.sha256(receipt_bytes).hexdigest() != receipt_digest):
        raise ValueError("Activation requires a private pre-existing ledger and approved receipt")
    receipt = json.loads(receipt_bytes)
    if (not isinstance(receipt, dict) or not SOURCE.fullmatch(str(receipt.get("baseline_revision", "")))
            or not SOURCE.fullmatch(str(receipt.get("build_revision", "")))):
        raise ValueError("Activation requires an exact source and baseline")
    bucket, key = selected.groups()
    ledger, etag = read_ledger(bucket, key)
    if (not isinstance(ledger, dict) or set(ledger) != {
        "schema_version", "baseline_revision", "namespace", "activations",
    } or ledger["schema_version"] != 1 or ledger["baseline_revision"] != receipt["baseline_revision"]
            or ledger["namespace"] != namespace or not isinstance(ledger["activations"], list)
            or len(ledger["activations"]) > 2 or not ETAG.fullmatch(etag or "")
            or any(not isinstance(entry, dict) or set(entry) != {
                "run_id", "receipt_sha256", "source_revision",
            } or not re.fullmatch(r"[0-9]+/[0-9]+", str(entry["run_id"]))
                or not re.fullmatch(r"[0-9a-f]{64}", str(entry["receipt_sha256"]))
                or not SOURCE.fullmatch(str(entry["source_revision"]))
                for entry in ledger["activations"])):
        raise ValueError("Activation ledger is missing or invalid")
    if len(ledger["activations"]) == 2 or any(
        entry["run_id"] == run_id for entry in ledger["activations"]
    ):
        raise ValueError("Grouped activation budget exhausted or run already reserved")
    ledger["activations"].append({"run_id": run_id, "receipt_sha256": receipt_digest,
                                  "source_revision": receipt["build_revision"]})
    write_ledger(bucket, key, ledger, etag)
    observed, _ = read_ledger(bucket, key)
    if observed != ledger:
        raise ValueError("Activation ledger write was not verified")
    return len(ledger["activations"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--reserve-ledger-uri")
    parser.add_argument("--receipt-uri")
    parser.add_argument("--namespace")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    if args.reserve_ledger_uri is not None:
        reserve_activation(args.receipt.read_bytes(), args.sha256, args.reserve_ledger_uri,
                           args.receipt_uri, args.namespace, args.run_id)
        return
    repository = Path(__file__).resolve().parents[3]

    def read(command):
        return subprocess.check_output(command, cwd=repository, text=True)

    result = preflight(args.receipt.read_bytes(), args.sha256, repository,
                       os.environ["ENVIRONMENT"], read)
    with Path(os.environ["GITHUB_ENV"]).open("a") as output:
        for key, value in result.items():
            output.write(f"{key}={value}\n")


if __name__ == "__main__":
    main()
