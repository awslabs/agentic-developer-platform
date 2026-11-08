"""Bind protected finalizer observations to independently read native jobs."""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone


REPOSITORY = "aws-e/adp"
WORKFLOWS = {
    ".github/workflows/insights-poc-finalize.yml": "probe",
    ".github/workflows/devlake-poc.yml": "finalize-on-publish-failure",
}
SCOPE = "independent-finalizer-execution-readback"


def instant(value):
    if not isinstance(value, str):
        raise ValueError("finalizer execution time is invalid")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("finalizer execution time is invalid") from error
    if result.tzinfo is None:
        raise ValueError("finalizer execution time lacks timezone")
    return result


def validate_context(context, revision, mode):
    fields = {"repository", "workflow", "job", "source_revision", "dispatch_revision",
              "run_id", "run_attempt", "mode", "actor"}
    if (not isinstance(context, dict) or set(context) != fields or
            any(not isinstance(context[field], str) or not context[field] for field in fields) or
            context["repository"] != REPOSITORY or context["workflow"] not in WORKFLOWS or
            context["job"] != WORKFLOWS[context["workflow"]] or context["mode"] != mode or
            mode not in ("manual", "scheduled") or context["source_revision"] != revision or
            not re.fullmatch(r"[a-f0-9]{40}", revision) or
            not re.fullmatch(r"[a-f0-9]{40}", context["dispatch_revision"]) or
            any(not re.fullmatch(r"[1-9][0-9]{0,19}", context[field]) for field in ("run_id", "run_attempt")) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,100}(?:\[bot\])?", context["actor"]) or
            mode == "scheduled" and context["workflow"] != ".github/workflows/insights-poc-finalize.yml"):
        raise ValueError("finalizer execution identity differs from protected workflow")


def capture(revision, mode):
    if "ADP_DEVLAKE_RECORD_EXECUTION" not in os.environ:
        return None
    reference = os.environ.get("GITHUB_WORKFLOW_REF", "")
    prefix, suffix = REPOSITORY + "/", "@refs/heads/main"
    if (os.environ.get("ADP_DEVLAKE_RECORD_EXECUTION") != "true" or
            os.environ.get("GITHUB_ACTIONS") != "true" or
            os.environ.get("GITHUB_REF") != "refs/heads/main" or
            os.environ.get("GITHUB_EVENT_NAME") != ("schedule" if mode == "scheduled" else "workflow_dispatch") or
            os.environ.get("GITHUB_WORKFLOW_SHA") != os.environ.get("GITHUB_SHA") or
            not reference.startswith(prefix) or not reference.endswith(suffix)):
        raise ValueError("protected finalizer execution context is missing")
    context = {"repository": os.environ.get("GITHUB_REPOSITORY"),
               "workflow": reference[len(prefix):-len(suffix)], "job": os.environ.get("GITHUB_JOB"),
               "source_revision": revision, "dispatch_revision": os.environ.get("GITHUB_SHA"),
               "run_id": os.environ.get("GITHUB_RUN_ID"), "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
               "mode": mode, "actor": os.environ.get("GITHUB_ACTOR")}
    validate_context(context, revision, mode)
    return context


def start(progress, context, moment):
    if context is not None:
        progress.setdefault("executions", []).append({
            "attempt": progress["attempts"], "execution": context, "started_at": moment.isoformat(),
            "finished_at": None, "outcome": "unknown"})


def finish(progress, context, outcome, moment):
    if context is None:
        return
    entry = progress["executions"][-1]
    if (entry["attempt"] != progress["attempts"] or entry["execution"] != context or
            entry["outcome"] != "unknown" or entry["finished_at"] is not None):
        raise ValueError("finalizer execution changed before completion")
    entry.update(outcome=outcome, finished_at=moment.isoformat())


def observations(record, moment):
    entries, missing = [], 0
    revision = record["finalizer_revision"]
    for mode in ("manual", "scheduled"):
        probe = record.get("probes", {}).get(mode, {})
        if "execution" not in probe:
            missing += 1
            continue
        validate_context(probe["execution"], revision, mode)
        if instant(probe["at"]) > moment or probe.get("revision") != revision:
            raise ValueError("finalizer probe execution chronology differs")
        entries.append({"kind": "probe", "execution": probe["execution"],
                        "started_at": probe["at"], "finished_at": probe["at"], "outcome": "observed"})
    for component, artifact in record["artifacts"].items():
        progress = artifact.get("cleanup", {"attempts": 0})
        history = progress.get("executions", [])
        if (not isinstance(history, list) or len(history) > 3 or
                type(progress.get("attempts")) is not int or not 0 <= progress["attempts"] <= 3):
            raise ValueError("finalizer execution history exceeds its attempt bound")
        previous_attempt, previous_time = 0, None
        for entry in history:
            if (not isinstance(entry, dict) or set(entry) != {
                    "attempt", "execution", "started_at", "finished_at", "outcome"} or
                    type(entry["attempt"]) is not int or not previous_attempt < entry["attempt"] <= progress["attempts"] or
                    entry["outcome"] not in ("unknown", "error", "absent", "retained") or
                    not isinstance(entry["execution"], dict)):
                raise ValueError("finalizer execution history differs from cleanup attempts")
            context = entry["execution"]
            validate_context(context, revision, context.get("mode"))
            started = instant(entry["started_at"])
            finished = instant(entry["finished_at"]) if entry["finished_at"] is not None else None
            if (not instant(record["finalization_requested"]["at"]) <= started <= moment or
                    previous_time is not None and started < previous_time or
                    (finished is None) != (entry["outcome"] == "unknown") or
                    finished is not None and not started <= finished <= moment):
                raise ValueError("finalizer cleanup execution chronology differs")
            if entry["outcome"] in ("absent", "retained"):
                receipt = artifact.get("receipt", {})
                if (entry["attempt"] != progress["attempts"] or receipt.get("outcome") != entry["outcome"] or
                        not started <= instant(receipt.get("verified_at")) <= finished):
                    raise ValueError("finalizer execution differs from terminal artifact receipt")
            entries.append({**entry, "kind": "cleanup", "component": component})
            previous_attempt, previous_time = entry["attempt"], finished or started
        missing += max(1, progress["attempts"]) - len(history)
    return entries, missing


def native_job(context, started, finished, request, moment):
    import native_source

    base = f"repos/{REPOSITORY}/actions/runs/{context['run_id']}/attempts/{context['run_attempt']}"
    run, run_digest = native_source.github_read(base, request)
    jobs, jobs_digest = native_source.github_read(base + "/jobs?per_page=100", request)
    rows = jobs.get("jobs")
    repository, actor = run.get("repository"), run.get("actor")
    if (type(run.get("id")) is not int or type(run.get("run_attempt")) is not int or
            run["id"] != int(context["run_id"]) or run["run_attempt"] != int(context["run_attempt"]) or
            run.get("head_sha") != context["dispatch_revision"] or run.get("status") != "completed" or
            not isinstance(repository, dict) or repository.get("full_name") != REPOSITORY or
            run.get("event") != ("schedule" if context["mode"] == "scheduled" else "workflow_dispatch") or
            not isinstance(actor, dict) or actor.get("login") != context["actor"] or
            str(run.get("path", "")).split("@", 1)[0] not in (context["workflow"], REPOSITORY + "/" + context["workflow"]) or
            not isinstance(rows, list) or not 1 <= len(rows) <= 100 or
            type(jobs.get("total_count")) is not int or jobs["total_count"] != len(rows)):
        raise ValueError("native finalizer workflow differs from recorded execution")
    matching = [job for job in rows if isinstance(job, dict) and job.get("name") == context["job"]]
    if len(matching) != 1:
        raise ValueError("native finalizer job is missing or ambiguous")
    job = matching[0]
    completed = instant(job.get("completed_at"))
    terminal = finished or started
    after_completion = (terminal >= completed + timedelta(seconds=1) if "." not in job["completed_at"]
                        else terminal > completed)
    if (type(job.get("id")) is not int or job["id"] <= 0 or job.get("run_id") != int(context["run_id"]) or
            job.get("head_sha") != context["dispatch_revision"] or job.get("status") != "completed" or
            job.get("conclusion") not in ("success", "failure", "cancelled", "timed_out") or
            not isinstance(job.get("runner_name"), str) or not job["runner_name"] or
            not instant(job.get("started_at")) <= started <= (finished or started) or
            after_completion or completed > moment):
        raise ValueError("native finalizer job or execution interval differs")
    if (native_source.github_read(base, request) != (run, run_digest) or
            native_source.github_read(base + "/jobs?per_page=100", request) != (jobs, jobs_digest)):
        raise ValueError("native finalizer execution changed during readback")
    return {"run_sha256": run_digest, "jobs_sha256": jobs_digest,
            "job_id": str(job["id"]), "job_conclusion": job["conclusion"]}


def observe(record, request=None, clock=lambda: datetime.now(timezone.utc)):
    import source_reader

    moment = clock()
    entries, missing = observations(record, moment)
    if not entries:
        return None
    request = source_reader._github if request is None else request
    evidence = [{"record": entry, "native": native_job(
        entry["execution"], instant(entry["started_at"]),
        instant(entry["finished_at"]) if entry["finished_at"] else None, request, moment)} for entry in entries]
    unknown = sum(entry["outcome"] == "unknown" for entry in entries)
    return {"scope": SCOPE, "pilot_id": record["pilot_id"], "account_id": record["account"], "region": record["region"],
            "status": "incomplete" if missing or unknown else "complete", "missing_count": missing,
            "unknown_count": unknown, "operation_count": len(entries),
            "probe_modes": sorted(entry["execution"]["mode"] for entry in entries if entry["kind"] == "probe"),
            "cleanup_modes": sorted({entry["execution"]["mode"] for entry in entries
                                     if entry["kind"] == "cleanup" and entry["outcome"] in ("absent", "retained")}),
            "evidence_sha256": hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def validate_measurement(cleanup):
    if "finalizer_execution" not in cleanup:
        return
    proof = cleanup["finalizer_execution"]
    modes = ([], ["manual"], ["scheduled"], ["manual", "scheduled"])
    if (not isinstance(proof, dict) or set(proof) != {
            "scope", "pilot_id", "account_id", "region", "status", "missing_count", "unknown_count",
            "operation_count", "probe_modes", "cleanup_modes", "evidence_sha256"} or proof["scope"] != SCOPE or
            any(not isinstance(proof[field], str) or not proof[field] or proof[field] != cleanup.get(field)
                for field in ("pilot_id", "account_id", "region")) or
            any(type(proof[field]) is not int or not 0 <= proof[field] <= 8
                for field in ("operation_count", "missing_count", "unknown_count")) or
            proof["operation_count"] < 1 or proof["unknown_count"] > proof["operation_count"] or
            proof["status"] != ("incomplete" if proof["missing_count"] or proof["unknown_count"] else "complete") or
            proof["probe_modes"] not in modes or proof["cleanup_modes"] not in modes or
            proof["status"] == "complete" and (proof["probe_modes"] != ["manual", "scheduled"] or not proof["cleanup_modes"]) or
            not isinstance(proof["evidence_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", proof["evidence_sha256"])):
        raise ValueError("finalizer execution measurement is invalid")
