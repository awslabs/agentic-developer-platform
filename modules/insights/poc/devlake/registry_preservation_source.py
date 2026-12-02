"""Compare unrelated ECR tags without treating registry retention as full cleanup."""

import hashlib
import json
import re
from datetime import datetime


KEY = "foreign_registry_baseline"
MEASUREMENT = "foreign_registry_tags"
SCOPE = "independent-unowned-ecr-tag-preservation"
MAX_TAGS = 256
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
IMAGE_DIGEST = re.compile(r"sha256:[a-f0-9]{64}\Z")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def instant(value):
    if not isinstance(value, str):
        raise ValueError("registry baseline time is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("registry baseline time is invalid") from error
    if parsed.tzinfo is None:
        raise ValueError("registry baseline time must include a timezone")
    return parsed


def identity(record):
    request = record.get("finalization_requested")
    if not isinstance(request, dict):
        raise ValueError("registry baseline requires terminal cleanup")
    return {"pilot_id": record["pilot_id"], "account_id": record["account"], "region": record["region"],
            "source_revision": record["finalizer_revision"],
            "request_sha256": digest({field: request[field] for field in ("reason", "at")}),
            "intents_sha256": digest({component: {field: artifact[field] for field in ("repository_uri", "tag", "digest")}
                                      for component, artifact in record["artifacts"].items()})}


def tags(document, owned_tag):
    rows = document.get("imageIds") if isinstance(document, dict) else None
    if (not isinstance(rows, list) or len(rows) > MAX_TAGS or document.get("nextToken") or
            any(not isinstance(row, dict) or set(row) != {"imageTag", "imageDigest"} or
                not isinstance(row["imageTag"], str) or not 1 <= len(row["imageTag"]) <= 300 or
                not isinstance(row["imageDigest"], str) or not IMAGE_DIGEST.fullmatch(row["imageDigest"])
                for row in rows)):
        raise ValueError("unrelated registry inventory is missing, malformed or truncated")
    inventory = {row["imageTag"]: row["imageDigest"] for row in rows}
    if len(inventory) != len(rows):
        raise ValueError("unrelated registry inventory repeats an image tag")
    return {tag: value for tag, value in inventory.items() if tag != owned_tag}


def inspect(scope, component, artifact, read):
    first = tags(read(scope, component), artifact["tag"])
    if tags(read(scope, component), artifact["tag"]) != first:
        raise ValueError("unrelated registry inventory changed during observation")
    return first


def capture(scope, record, moment, read):
    repositories = None
    try:
        repositories = {component: inspect(scope, component, artifact, read)
                        for component, artifact in record["artifacts"].items()}
    except (ValueError, OSError):
        pass
    return {"identity": identity(record), "observed_at": moment.isoformat(),
            "status": "observed" if repositories is not None else "unavailable", "repositories": repositories}


def validate(record, moment):
    baseline = record.get(KEY)
    if baseline is None:
        return
    if (not isinstance(baseline, dict) or set(baseline) != {"identity", "observed_at", "status", "repositories"} or
            baseline["identity"] != identity(record) or baseline["status"] not in ("observed", "unavailable")):
        raise ValueError("registry baseline differs from protected cleanup")
    captured = instant(baseline["observed_at"])
    if not instant(record["finalization_requested"]["at"]) <= captured <= moment:
        raise ValueError("registry baseline chronology differs from cleanup")
    repositories = baseline["repositories"]
    if baseline["status"] == "unavailable":
        if repositories is not None:
            raise ValueError("unavailable registry baseline contains observations")
    elif not isinstance(repositories, dict) or set(repositories) != set(record["artifacts"]):
        raise ValueError("registry baseline repository population differs")
    for component, artifact in record["artifacts"].items():
        if repositories is not None:
            inventory = repositories[component]
            if (not isinstance(inventory, dict) or artifact["tag"] in inventory or
                    tags({"imageIds": [{"imageTag": tag, "imageDigest": value} for tag, value in inventory.items()]},
                         artifact["tag"]) != inventory):
                raise ValueError("registry baseline contains owned or invalid tags")
        for execution in artifact.get("cleanup", {}).get("executions", []):
            if instant(execution["started_at"]) < captured:
                raise ValueError("registry baseline was observed after cleanup began")
        if artifact.get("receipt") and instant(artifact["receipt"]["verified_at"]) < captured:
            raise ValueError("registry baseline was observed after cleanup receipt")


def observe(scope, record, moment, read):
    validate(record, moment)
    if not record.get("finalization_complete"):
        raise ValueError("registry preservation requires terminal cleanup")
    baseline = record.get(KEY)
    if baseline is None:
        return None
    observations = {}
    for component, artifact in record["artifacts"].items():
        observed = None
        expected = baseline["repositories"][component] if baseline["status"] == "observed" else None
        if expected is not None:
            try:
                observed = inspect(scope, component, artifact, read)
            except (ValueError, OSError):
                pass
        state = "unavailable" if observed is None else (
            "unchanged" if all(observed.get(tag) == value for tag, value in expected.items()) and
            artifact["digest"] not in observed.values() else "changed")
        observations[component] = {"status": state, "baseline_count": len(expected) if expected is not None else None,
                                   "readback_sha256": digest(observed) if observed is not None else None}
    return {"scope": SCOPE, "pilot_id": scope[0], "account_id": scope[2], "region": scope[3],
            "baseline_sha256": digest(baseline), "repositories": observations}


def untagged_digests(scope, record, read):
    observations = {}
    for component, artifact in record["artifacts"].items():
        status, readback_sha256 = "unavailable", None
        try:
            def inventory():
                document = read(scope, component)
                rows = document.get("imageIds") if isinstance(document, dict) else None
                if (not isinstance(rows, list) or len(rows) > MAX_TAGS or document.get("nextToken") or
                        any(not isinstance(row, dict) or set(row) != {"imageDigest"} or
                            not isinstance(row["imageDigest"], str) or
                            not IMAGE_DIGEST.fullmatch(row["imageDigest"]) for row in rows)):
                    raise ValueError("untagged registry inventory is missing or truncated")
                return rows

            rows = inventory()
            if inventory() != rows:
                raise ValueError("untagged registry inventory changed during observation")
            status = "present" if any(row["imageDigest"] == artifact["digest"] for row in rows) else "absent"
            readback_sha256 = digest(rows)
        except (ValueError, OSError):
            pass
        observations[component] = {"status": status, "readback_sha256": readback_sha256}
    return {"scope": "independent-owned-untagged-digest-absence", "pilot_id": scope[0],
            "account_id": scope[2], "region": scope[3], "repositories": observations}


def untagged_outcome(cleanup):
    proof = cleanup.get("untagged_digests")
    if proof is None:
        return "not-run"
    if (not isinstance(proof, dict) or set(proof) != {"scope", "pilot_id", "account_id", "region", "repositories"} or
            proof["scope"] != "independent-owned-untagged-digest-absence" or
            any(proof.get(field) != cleanup.get(field) for field in ("pilot_id", "account_id", "region")) or
            not isinstance(proof["repositories"], dict) or
            set(proof["repositories"]) != set(cleanup.get("states", {}))):
        raise ValueError("untagged digest readback differs from owned inventory")
    statuses = []
    for measured in proof["repositories"].values():
        if (not isinstance(measured, dict) or set(measured) != {"status", "readback_sha256"} or
                measured["status"] not in ("present", "absent", "unavailable") or
                (measured["status"] == "unavailable") != (measured["readback_sha256"] is None) or
                measured["readback_sha256"] is not None and (
                    not isinstance(measured["readback_sha256"], str) or
                    not DIGEST.fullmatch(measured["readback_sha256"]))):
            raise ValueError("untagged digest readback is invalid")
        statuses.append(measured["status"])
    return "fail" if "present" in statuses else "pass" if all(status == "absent" for status in statuses) else "not-run"


def outcome(cleanup):
    proof = cleanup.get(MEASUREMENT)
    if proof is None:
        return "not-run"
    if (not isinstance(proof, dict) or set(proof) != {
            "scope", "pilot_id", "account_id", "region", "baseline_sha256", "repositories"} or
            proof["scope"] != SCOPE or any(not isinstance(proof[field], str) or not proof[field] or
                proof[field] != cleanup.get(field) for field in ("pilot_id", "account_id", "region")) or
            not isinstance(proof["baseline_sha256"], str) or not DIGEST.fullmatch(proof["baseline_sha256"]) or
            not isinstance(proof["repositories"], dict) or not proof["repositories"] or
            set(proof["repositories"]) != set(cleanup.get("states", {}))):
        raise ValueError("registry preservation measurement differs from cleanup")
    for measured in proof["repositories"].values():
        if (not isinstance(measured, dict) or set(measured) != {"status", "baseline_count", "readback_sha256"} or
                measured["status"] not in ("unchanged", "changed", "unavailable") or
                not (type(measured["baseline_count"]) is int and 0 <= measured["baseline_count"] <= MAX_TAGS or
                     measured["status"] == "unavailable" and measured["baseline_count"] is None) or
                not (measured["status"] == "unavailable" and measured["readback_sha256"] is None or
                     measured["status"] != "unavailable" and isinstance(measured["readback_sha256"], str) and
                     DIGEST.fullmatch(measured["readback_sha256"]))):
            raise ValueError("registry preservation observation is invalid")
    return "fail" if any(item["status"] == "changed" for item in proof["repositories"].values()) else "not-run"
