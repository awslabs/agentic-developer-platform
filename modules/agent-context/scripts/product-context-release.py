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
from copy import deepcopy
from datetime import datetime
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
SHA256 = re.compile(r"[0-9a-f]{64}")
LEDGER_FIELDS = {"schema_version", "baseline_revision", "namespace", "activations"}


def document_digest(document):
    """Canonical digest used by the private approval and preview contracts."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def read_approval(ledger_uri, approval_uri, approval_sha256):
    ledger = S3_URI.fullmatch(ledger_uri or "")
    approval = S3_URI.fullmatch(approval_uri or "")
    if (not ledger or not approval or ledger[1] != approval[1] or ledger[2] == approval[2]
            or not SHA256.fullmatch(approval_sha256 or "")):
        raise ValueError("Approval must be a distinct private object in the ledger bucket")
    document, _ = read_ledger(*approval.groups())
    if document_digest(document) != approval_sha256:
        raise ValueError("Owner approval digest changed")
    return document


def validate_approval(approval, ledger, ledger_uri, *, _depth=0):
    """An operator records actual owner authority; text alone is not authentication.

    The existing protected evidence-store IAM boundary controls publication and
    acceptance. No public issue text or release input can increase this limit.
    """
    if isinstance(approval, dict) and approval.get("schema_version") == "product-context-activation-amendment/v2":
        return validate_followup_approval(approval, ledger, ledger_uri, _depth=_depth)
    if (not isinstance(approval, dict) or set(approval) != {
        "schema_version", "amendment_id", "ledger_uri", "baseline_revision", "namespace",
        "original_ledger_sha256", "activations_used", "prior_limit", "additional_attempts",
        "owner_approval",
    } or approval["schema_version"] != "product-context-activation-amendment/v1"
            or not isinstance(approval["amendment_id"], str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", approval["amendment_id"])
            or approval["ledger_uri"] != ledger_uri
            or approval["baseline_revision"] != ledger["baseline_revision"]
            or approval["namespace"] != ledger["namespace"]
            or type(approval["prior_limit"]) is not int or approval["prior_limit"] != 2
            or type(approval["activations_used"]) is not int
            or not 0 <= approval["activations_used"] <= 2
            or approval["activations_used"] > len(ledger["activations"])
            or type(approval["additional_attempts"]) is not int
            or approval["additional_attempts"] <= 0):
        raise ValueError("Invalid or differently scoped owner activation approval")
    validate_owner_approval(approval["owner_approval"])
    original = {key: deepcopy(ledger[key]) for key in LEDGER_FIELDS}
    original.update(schema_version=1, activations=original["activations"][:approval["activations_used"]])
    if document_digest(original) != approval["original_ledger_sha256"]:
        raise ValueError("Owner approval does not preserve the original activation history")
    return 2 + approval["additional_attempts"]


def validate_owner_approval(owner):
    if (not isinstance(owner, dict) or set(owner) != {"actor", "reference", "approved_at"}
            or any(not isinstance(value, str) or not value.strip() for value in owner.values())):
        raise ValueError("Owner identity, decision reference and time are required")
    try:
        timestamp = datetime.fromisoformat(owner["approved_at"])
        if timestamp.utcoffset() is None:
            raise ValueError("Missing timezone")
    except ValueError as error:
        raise ValueError("Owner approval time must have a timezone") from error


def validate_followup_approval(approval, ledger, ledger_uri, *, _depth):
    """A later approval retains the exact prior ledger and its protected approval chain."""
    if (set(approval) != {
        "schema_version", "amendment_id", "ledger_uri", "baseline_revision", "namespace",
        "original_ledger_sha256", "activations_used", "prior_limit", "additional_attempts",
        "owner_approval", "previous_ledger",
    } or not isinstance(approval["amendment_id"], str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", approval["amendment_id"])
            or approval["ledger_uri"] != ledger_uri
            or approval["baseline_revision"] != ledger["baseline_revision"]
            or approval["namespace"] != ledger["namespace"]
            or type(approval["prior_limit"]) is not int
            or type(approval["activations_used"]) is not int
            or type(approval["additional_attempts"]) is not int
            or approval["additional_attempts"] <= 0):
        raise ValueError("Invalid or differently scoped follow-up activation approval")
    validate_owner_approval(approval["owner_approval"])
    previous = approval["previous_ledger"]
    if not isinstance(previous, dict) or previous.get("schema_version") not in (2, 3):
        raise ValueError("Follow-up approval requires the previously amended ledger")
    prior_limit = activation_limit(previous, ledger_uri, ledger["baseline_revision"], ledger["namespace"], _depth=_depth + 1)
    used = approval["activations_used"]
    if (approval["prior_limit"] != prior_limit or used != len(previous["activations"])
            or not 0 <= used <= len(ledger["activations"])
            or previous["activations"] != ledger["activations"][:used]
            or document_digest(previous) != approval["original_ledger_sha256"]):
        raise ValueError("Follow-up approval changed the prior limit or activation history")
    cursor = previous
    while cursor["schema_version"] in (2, 3):
        previous_ref = cursor["amendment"]
        previous_approval = read_approval(ledger_uri, previous_ref["approval_uri"], previous_ref["approval_sha256"])
        if (approval["amendment_id"] == previous_approval["amendment_id"]
                or approval["owner_approval"]["reference"] == previous_approval["owner_approval"]["reference"]):
            raise ValueError("Follow-up amendment requires a distinct owner decision")
        if (datetime.fromisoformat(approval["owner_approval"]["approved_at"])
                < datetime.fromisoformat(previous_approval["owner_approval"]["approved_at"])):
            raise ValueError("Follow-up owner decision predates existing authority")
        if cursor["schema_version"] == 2:
            break
        cursor = previous_approval["previous_ledger"]
    return prior_limit + approval["additional_attempts"]


def activation_limit(ledger, ledger_uri, baseline, namespace, *, _depth=0):
    """Default to two; every amendment retains and validates prior owner authority."""
    if _depth >= 16:
        raise ValueError("Activation approval chain exceeds its verification bound")
    if (not isinstance(ledger, dict) or type(ledger.get("schema_version")) is not int
            or ledger["schema_version"] not in (1, 2, 3)
            or set(ledger) != (LEDGER_FIELDS | ({"amendment"} if ledger["schema_version"] in (2, 3) else set()))
            or not S3_URI.fullmatch(ledger_uri or "") or not SOURCE.fullmatch(baseline or "")
            or not re.fullmatch(r"[a-z0-9-]+", namespace or "")
            or ledger["baseline_revision"] != baseline or ledger["namespace"] != namespace
            or not isinstance(ledger["activations"], list)
            or any(not isinstance(entry, dict) or set(entry) != {
                "run_id", "receipt_sha256", "source_revision",
            } or not re.fullmatch(r"[0-9]+/[0-9]+", str(entry["run_id"]))
                or not SHA256.fullmatch(str(entry["receipt_sha256"]))
                or not SOURCE.fullmatch(str(entry["source_revision"]))
                for entry in ledger["activations"])
            or len({entry["run_id"] for entry in ledger["activations"]}) != len(ledger["activations"])):
        raise ValueError("Activation ledger is missing or invalid")
    limit = 2
    if ledger["schema_version"] in (2, 3):
        amendment = ledger["amendment"]
        if (not isinstance(amendment, dict) or set(amendment) != {
            "approval_uri", "approval_sha256", "preview_sha256",
        } or not isinstance(amendment["preview_sha256"], str)
                or not SHA256.fullmatch(amendment["preview_sha256"])):
            raise ValueError("Activation amendment is invalid")
        approval = read_approval(ledger_uri, amendment["approval_uri"], amendment["approval_sha256"])
        expected = "product-context-activation-amendment/v" + ("1" if ledger["schema_version"] == 2 else "2")
        if approval.get("schema_version") != expected:
            raise ValueError("Activation ledger and approval versions differ")
        limit = validate_approval(approval, ledger, ledger_uri, _depth=_depth)
    if len(ledger["activations"]) > limit:
        raise ValueError("Activation ledger exceeds its approved limit")
    return limit


def amend_activation_limit(ledger_uri, approval_uri, approval_sha256, accept_preview_sha256=None):
    """Preview or accept an explicit extension; never reset existing attempts.

    Acceptance uses the existing conditional S3 writer. A duplicate acceptance
    is read-only; stale previews and conflicting approvals fail closed.
    """
    selected = S3_URI.fullmatch(ledger_uri or "")
    if not selected:
        raise ValueError("A private activation ledger is required")
    approval = read_approval(ledger_uri, approval_uri, approval_sha256)
    ledger, etag = read_ledger(*selected.groups())
    if not isinstance(ledger, dict) or not ETAG.fullmatch(etag or ""):
        raise ValueError("Activation ledger is missing or invalid")
    prior_limit = activation_limit(ledger, ledger_uri, ledger.get("baseline_revision"), ledger.get("namespace"))
    if ledger["schema_version"] == 1 and approval.get("schema_version") != "product-context-activation-amendment/v1":
        raise ValueError("Initial activation amendment requires its original approval contract")
    limit = validate_approval(approval, ledger, ledger_uri)
    if ledger["schema_version"] in (2, 3):
        existing = ledger["amendment"]
        if (existing["approval_uri"] == approval_uri and existing["approval_sha256"] == approval_sha256
                and accept_preview_sha256 == existing["preview_sha256"]):
            return {"status": "already_accepted", "limit": limit,
                    "activations_used": len(ledger["activations"])}
        if approval["schema_version"] != "product-context-activation-amendment/v2":
            raise ValueError("Ledger already amended; reconcile the existing acceptance")
        if approval["previous_ledger"] != ledger:
            raise ValueError("Follow-up approval does not match the current ledger")
    if approval["activations_used"] != len(ledger["activations"]):
        raise ValueError("Activation history changed since owner approval")
    preview_version = "product-context-activation-preview/v1" if ledger["schema_version"] == 1 else "product-context-activation-preview/v2"
    preview = {"schema_version": preview_version, "ledger_uri": ledger_uri,
               "ledger_etag": etag, "original_ledger_sha256": document_digest(ledger),
               "approval_uri": approval_uri, "approval_sha256": approval_sha256,
               "prior_limit": prior_limit, "new_limit": limit, "activations_used": len(ledger["activations"])}
    digest = document_digest(preview)
    if accept_preview_sha256 is None:
        return {"status": "preview", "preview": preview, "preview_sha256": digest}
    if accept_preview_sha256 != digest:
        raise ValueError("Activation amendment preview is stale or mismatched")
    amended = deepcopy(ledger)
    amended.update(schema_version=2 if ledger["schema_version"] == 1 else 3, amendment={"approval_uri": approval_uri,
                   "approval_sha256": approval_sha256, "preview_sha256": digest})
    write_ledger(*selected.groups(), amended, etag)
    observed, _ = read_ledger(*selected.groups())
    if observed != amended:
        raise ValueError("Activation amendment write was not verified; reconcile before retry")
    return {"status": "accepted", "limit": limit, "activations_used": len(ledger["activations"]),
            "preview_sha256": digest, "ledger_sha256": document_digest(observed)}


def rehearse_recovery(active, recovery, before, after, activation_count, *, ledger=None, ledger_uri=None):
    """Refuse rollback unless a prior compatible receipt preserves retained data."""
    limit = 2
    if ledger is not None:
        if not isinstance(active, dict) or not isinstance(ledger, dict):
            raise ValueError("Recovery requires an exact ledger and receipt")
        limit = activation_limit(ledger, ledger_uri, active.get("baseline_revision"),
                                 ledger.get("namespace"))
        if activation_count != len(ledger["activations"]):
            raise ValueError("Recovery count differs from the activation ledger")
    elif ledger_uri is not None:
        raise ValueError("Recovery ledger URI requires its observed ledger")
    if type(activation_count) is not int or not 1 <= activation_count < limit:
        if ledger is None:
            raise ValueError("Recovery must be the second and final activation")
        raise ValueError("Recovery exceeds the approved activation limit")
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
    return {"activation": activation_count + 1, "source_revision": recovery["build_revision"],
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
    if not ETAG.fullmatch(etag or ""):
        raise ValueError("Activation ledger is missing or invalid")
    limit = activation_limit(ledger, ledger_uri, receipt["baseline_revision"], namespace)
    if len(ledger["activations"]) >= limit or any(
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
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--reserve-ledger-uri")
    parser.add_argument("--receipt-uri")
    parser.add_argument("--namespace")
    parser.add_argument("--run-id")
    parser.add_argument("--amend-ledger-uri")
    parser.add_argument("--approval-uri")
    parser.add_argument("--approval-sha256")
    parser.add_argument("--accept-preview-sha256")
    args = parser.parse_args()
    if args.amend_ledger_uri is not None:
        if any((args.receipt, args.sha256, args.reserve_ledger_uri, args.receipt_uri,
                args.namespace, args.run_id)) or not args.approval_uri or not args.approval_sha256:
            parser.error("Amendment mode requires only ledger and approval inputs")
        print(json.dumps(amend_activation_limit(args.amend_ledger_uri, args.approval_uri,
                         args.approval_sha256, args.accept_preview_sha256), sort_keys=True))
        return
    if any((args.approval_uri, args.approval_sha256, args.accept_preview_sha256)):
        parser.error("Approval inputs require --amend-ledger-uri")
    if args.receipt is None or args.sha256 is None:
        parser.error("Release mode requires --receipt and --sha256")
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
