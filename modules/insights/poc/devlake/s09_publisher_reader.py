"""Read a publisher's protected job receipt without treating it as live acceptance."""

import hashlib
import io
import json
import re
import zipfile
from datetime import datetime

import source_reader

WORKFLOW = ".github/workflows/devlake-poc.yml"
RECEIPT = "publication-receipt.json"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
REVISION = re.compile(r"[0-9a-f]{40}\Z")


def instant(value):
    if not isinstance(value, str):
        raise ValueError("publisher preflight has no attributable timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("publisher preflight has no attributable timestamp") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("publisher preflight has no attributable timestamp")
    return result


def read(
    artifact_id, expected_sha256, revision, component, request=source_reader._github
):
    if (
        not isinstance(artifact_id, str)
        or not artifact_id.isdecimal()
        or artifact_id == "0"
        or not isinstance(expected_sha256, str)
        or not SHA256.fullmatch(expected_sha256)
        or not isinstance(revision, str)
        or not REVISION.fullmatch(revision)
        or component not in ("api", "worker")
    ):
        raise ValueError("pinned publisher artifact is required")
    api = f"repos/{source_reader.REPOSITORY}/actions"
    artifact = source_reader._metadata(f"{api}/artifacts/{artifact_id}", request)
    source_run = artifact.get("workflow_run")
    run_id = source_run.get("id") if isinstance(source_run, dict) else None
    if (
        type(artifact.get("id")) is not int
        or str(artifact["id"]) != artifact_id
        or type(run_id) is not int
        or run_id <= 0
        or source_run.get("head_sha") != revision
        or artifact.get("expired") is not False
        or type(artifact.get("size_in_bytes")) is not int
        or not 0 < artifact["size_in_bytes"] <= source_reader.MAX_ARCHIVE_BYTES
    ):
        raise ValueError("publisher artifact differs from protected run")
    run = source_reader._metadata(f"{api}/runs/{run_id}", request)
    attempt = run.get("run_attempt")
    if (
        type(run.get("id")) is not int
        or run["id"] != run_id
        or type(attempt) is not int
        or attempt <= 0
        or run.get("head_sha") != revision
        or run.get("event") != "workflow_dispatch"
        or run.get("conclusion") != "success"
        or str(run.get("path") or "").split("@", 1)[0]
        not in (WORKFLOW, f"{source_reader.REPOSITORY}/{WORKFLOW}")
        or artifact.get("name")
        != f"devlake-s09-publication-{component}-{run_id}-{attempt}"
    ):
        raise ValueError("publisher run differs from protected publication")
    jobs = source_reader._metadata(
        f"{api}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", request
    )
    observed_jobs = jobs.get("jobs")
    if (
        not isinstance(observed_jobs, list)
        or jobs.get("total_count") != len(observed_jobs)
        or not any(
            isinstance(job, dict)
            and job.get("name") == "publish"
            and job.get("conclusion") == "success"
            and job.get("run_id") == run_id
            and job.get("runner_name")
            for job in observed_jobs
        )
    ):
        raise ValueError("protected publisher job is missing or incomplete")
    archive = request(f"{api}/artifacts/{artifact_id}/zip")
    if not isinstance(archive, bytes) or len(archive) > source_reader.MAX_ARCHIVE_BYTES:
        raise ValueError("publisher artifact archive is missing or unbounded")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            if (
                bundle.namelist() != [RECEIPT]
                or bundle.getinfo(RECEIPT).file_size > source_reader.MAX_RECEIPT_BYTES
            ):
                raise ValueError("publisher artifact is not one bounded receipt")
            raw = bundle.read(RECEIPT)
    except (OSError, zipfile.BadZipFile) as error:
        raise ValueError("publisher artifact archive is invalid") from error
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("publisher receipt differs from approved digest")
    try:
        receipt = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("publisher receipt is invalid") from error
    if (
        not isinstance(receipt, dict)
        or receipt.get("component") != component
        or receipt.get("revision") != revision
    ):
        raise ValueError("publisher receipt differs from selected image")
    preflight = receipt.pop("preflight", None)
    post_readback = receipt.pop("post_readback", None)
    if preflight is not None or post_readback is not None:
        job = next(
            job for job in observed_jobs
            if isinstance(job, dict) and job.get("name") == "publish"
            and job.get("conclusion") == "success" and job.get("run_id") == run_id
            and job.get("runner_name")
        )
        for proof in (preflight, post_readback):
            if (not isinstance(proof, dict) or
                    set(proof) != {"pilot_id", "ledger_table", "ledger_sha256", "checked_at", "operator"} or
                    proof["pilot_id"] != "devlake-" + revision or
                    not isinstance(proof["ledger_table"], str) or not proof["ledger_table"] or
                    not isinstance(proof["ledger_sha256"], str) or
                    not SHA256.fullmatch(proof["ledger_sha256"]) or
                    not isinstance(proof["operator"], str) or
                    not isinstance(run.get("actor"), dict) or
                    run["actor"].get("login") != proof["operator"]):
                raise ValueError("publisher preflight differs from protected actor and ledger")
        if any(preflight[field] != post_readback[field] for field in
               ("pilot_id", "ledger_table", "ledger_sha256", "operator")):
            raise ValueError("publisher preflight differs from post-readback finalizer check")
        if not (instant(job.get("started_at")) <= instant(preflight["checked_at"]) <=
                instant(post_readback["checked_at"]) <= instant(artifact.get("created_at")) <=
                instant(job.get("completed_at"))):
            raise ValueError("publisher preflight was not checked before publication artifact")
    return receipt, {
        "artifact_id": artifact_id,
        "sha256": expected_sha256,
        "run_id": run_id,
        "run_attempt": attempt,
        **({"preflight": preflight, "post_readback": post_readback} if preflight is not None else {}),
    }
