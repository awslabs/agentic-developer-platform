"""Independently match the bound job's redacted receipt to protected campaign pins."""

import io
import hashlib
import json
import re
import zipfile

import authority_job
import source_reader


def _document(path, request):
    raw = request(path)
    if not isinstance(raw, bytes) or len(raw) > source_reader.MAX_ARCHIVE_BYTES:
        raise ValueError("authority provider readback is unavailable")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("authority provider readback is invalid") from error
    if not isinstance(document, dict):
        raise ValueError("authority provider readback is invalid")
    return document


def observe(pins, config, request=source_reader._github, *, phase="pilot"):
    workflow, job_name, artifact_prefix = authority_job.authority_source(phase)
    required = ("correlation", "contract_digest", "role_arn", "mutation_role_arn", "target", "source_revision", "definition_revision")
    if (not isinstance(config, dict) or any(not config.get(field) for field in required) or
            not isinstance(config["target"], dict) or
            set(config["target"]) != set(authority_job.TARGET_FIELDS) or
            any(not config["target"].get(field) for field in authority_job.TARGET_FIELDS) or
            any(not isinstance(config[field], str) or not authority_job.SHA.fullmatch(config[field])
                for field in ("source_revision", "definition_revision")) or
            not isinstance(config["correlation"], str) or
            not authority_job.CORRELATION.fullmatch(config["correlation"]) or
            not isinstance(config["contract_digest"], str) or
            not authority_job.DIGEST.fullmatch(config["contract_digest"]) or
            any(not isinstance(config[field], str) or not re.fullmatch(
                r"arn:(?:aws|aws-us-gov|aws-cn):iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+", config[field])
                for field in ("role_arn", "mutation_role_arn"))):
        raise ValueError("protected authority readback configuration is incomplete")
    if (not isinstance(pins, dict) or not isinstance(pins.get("run_attempt"), str) or
            not re.fullmatch(r"[1-9][0-9]{0,18}", pins["run_attempt"]) or
            not isinstance(pins.get("run_id"), str) or not pins["run_id"].isdecimal() or
            any(not isinstance(pins.get(field), str) or not authority_job.SHA.fullmatch(pins[field])
                for field in ("source_revision", "definition_revision", "dispatch_revision")) or
            any(config[field] != pins[field] for field in ("source_revision", "definition_revision"))):
        raise ValueError("authority run and revision pins differ")
    base = f"repos/{source_reader.REPOSITORY}/actions"
    run_id = pins["run_id"]
    attempt = pins["run_attempt"]
    run = _document(f"{base}/runs/{run_id}", request)
    jobs = _document(f"{base}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", request)
    inventory = _document(f"{base}/runs/{run_id}/artifacts?per_page=100", request)
    if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt) or
            run.get("head_sha") != pins["dispatch_revision"] or
            run.get("event") != "workflow_dispatch" or
            run.get("display_title") != "ADP deployment " + config["correlation"] or
            str(run.get("path", "")).split("@", 1)[0] not in (
                ".github/workflows/" + workflow,
                source_reader.REPOSITORY + "/.github/workflows/" + workflow) or
            run.get("conclusion") not in (None, "success") or
            not isinstance(jobs.get("jobs"), list) or jobs.get("total_count") != len(jobs["jobs"]) or
            not any(job.get("name") == job_name and job.get("run_id") == int(run_id) and
                    job.get("conclusion") == "success" and job.get("runner_name")
                    for job in jobs["jobs"] if isinstance(job, dict))):
        raise ValueError("bound authority job provenance differs")
    artifacts = inventory.get("artifacts")
    if not isinstance(artifacts, list) or inventory.get("total_count") != len(artifacts):
        raise ValueError("bound authority artifact inventory is incomplete")
    matching = [artifact for artifact in artifacts if isinstance(artifact, dict) and artifact.get("name") ==
                f"{artifact_prefix}-{run_id}-{attempt}"]
    if (len(matching) != 1 or type(matching[0].get("id")) is not int or matching[0]["id"] <= 0 or
            matching[0].get("expired") is not False or
            not isinstance(matching[0].get("workflow_run"), dict) or
            matching[0]["workflow_run"].get("id") != int(run_id) or
            matching[0]["workflow_run"].get("head_sha") != pins["dispatch_revision"]):
        raise ValueError("bound authority artifact provenance differs")
    raw = request(f"{base}/artifacts/{matching[0]['id']}/zip")
    if not isinstance(raw, bytes) or len(raw) > source_reader.MAX_ARCHIVE_BYTES:
        raise ValueError("bound authority archive is unavailable")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if archive.namelist() != ["observation.json"] or archive.getinfo("observation.json").file_size > 65536:
                raise ValueError("bound authority archive has unexpected contents")
            receipt = json.loads(archive.read("observation.json"))
    except (zipfile.BadZipFile, KeyError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("bound authority archive is invalid") from error
    expected_request = {"correlation": config["correlation"], "source_revision": pins["source_revision"],
                        "dispatch_revision": pins["dispatch_revision"],
                        "workflow": workflow, "role_arn": config["role_arn"],
                        "mutation_role_arn": config["mutation_role_arn"],
                        "contract_digest": config["contract_digest"]}
    expected_response = {"authorized": True, "target": config["target"],
                         "source_revision": pins["source_revision"],
                         "contract_digest": config["contract_digest"],
                         "run_id": run_id, "run_attempt": attempt}
    expected = authority_job.public_receipt({"scope": "bound-campaign-target-authorization",
                                              "run_id": run_id, "run_attempt": attempt,
                                              "request": expected_request, "response": expected_response})
    if receipt != expected:
        raise ValueError("bound authority response or protected pins differ")
    observation = {"scope": "independent-authority-readback", "artifact_id": str(matching[0]["id"]),
                   "dispatch_revision": pins["dispatch_revision"],
                   "receipt_sha256": hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()}
    if phase == "closure":
        observation.update(workflow=workflow, **{field: pins[field] for field in (
            "source_revision", "definition_revision", "run_id", "run_attempt")})
    return observation
