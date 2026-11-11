"""Read bounded observation artifacts from separately approved source workflows."""

import hashlib
import io
import json
import os
import re
import subprocess
import zipfile


REPOSITORY = "aws-e/adp"
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024
MAX_RECEIPT_BYTES = 1024 * 1024
SCENARIO_PROOFS = {
    "S06": ("independent-result-projection-source", "result_projection"),
    "S13": ("independent-current-policy-source", "current_policy"),
}


def _github(path):
    if not os.environ.get("GH_TOKEN"):
        raise ValueError("GitHub source readback requires protected job credentials")
    try:
        result = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github+json", path],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("GitHub source readback is unavailable") from error
    if result.returncode or len(result.stdout) > MAX_ARCHIVE_BYTES:
        raise ValueError("GitHub source readback failed or exceeded size limit")
    return result.stdout


def _metadata(path, request):
    try:
        result = json.loads(request(path))
    except (UnicodeError, json.JSONDecodeError, TypeError) as error:
        raise ValueError("source workflow metadata is invalid") from error
    if not isinstance(result, dict):
        raise ValueError("source workflow metadata is invalid")
    return result


def approved_reader(manifest, plan, bindings, request=_github, *, phase="pilot"):
    """Read approved criterion sources or the pinned pilot predecessor for cleanup.

    Bindings come from the protected workflow environment, never the campaign manifest.
    An authorized GitHub read proves provenance, not that a source job ran a real probe;
    approved source workflows must implement their own live assertions.
    """
    if phase not in ("pilot", "closure", "cleanup", "s02"):
        raise ValueError("unknown source reader phase")
    required = {row["criterion_id"] for row in plan["criteria"]
                if phase == "closure" or row["story"] != "S08"} | {"native", "providers"}
    if phase == "s02":
        required = set()
    sources = manifest.get("s02_sources")
    if sources is not None:
        if not isinstance(sources, dict) or set(sources) != {
                "before", "after", "off", "connector-only", "collection"}:
            raise ValueError("S02 source receipt inventory is incomplete")
        required.update(f"s02-{key}" for key in sources)
    elif phase == "s02":
        raise ValueError("S02 source receipt inventory is missing")
    if phase == "cleanup":
        required = {"pilot"}
    if phase == "closure" or phase == "pilot" and "delivery_cleanup_receipt" in manifest:
        required.add("delivery_cleanup")
    if phase == "closure" and not isinstance(manifest.get("delivery_cleanup_receipt"), dict):
        raise ValueError("independent S08 cleanup receipt is missing")
    if phase == "closure" and "pilot_receipt" in manifest:
        required.add("pilot")
    if not isinstance(bindings, dict) or set(bindings) != required:
        raise ValueError("approved independent source workflow inventory is incomplete")
    for criterion_id, binding in bindings.items():
        if (not isinstance(binding, dict) or not isinstance(binding.get("workflow"), str) or
                not binding["workflow"].startswith(".github/workflows/") or
                not isinstance(binding.get("job"), str) or not binding["job"] or
                not isinstance(binding.get("artifact"), str) or
                not binding["artifact"].endswith("-{run_id}-{run_attempt}") or
                not isinstance(binding.get("dispatch_revision"), str) or
                not re.fullmatch(r"[0-9a-f]{40}", binding["dispatch_revision"]) or
                (binding["workflow"] == ".github/workflows/devlake-poc-qualify.yml" and
                 criterion_id != "pilot")):
            raise ValueError(f"criterion {criterion_id} has no separately approved source workflow")
        if criterion_id.startswith("s02-"):
            selected = criterion_id.removeprefix("s02-")
            artifact = "devlake-infrastructure-" + ("active" if selected in ("before", "after") else "s02-mode")
            if {key: value for key, value in binding.items() if key != "dispatch_revision"} != {
                    "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
                    "job": "observe", "artifact": artifact + "-{run_id}-{run_attempt}"}:
                raise ValueError("S02 measurements require the protected infrastructure workflow")
    if "pilot" in required:
        pilot = manifest.get("pilot")
        if (not isinstance(pilot, dict) or not isinstance(manifest["pilot_receipt"], dict) or
                bindings["pilot"] != {
                    "workflow": ".github/workflows/devlake-poc-qualify.yml", "job": "qualify",
                    "artifact": "devlake-pilot-{run_id}-{run_attempt}",
                    "dispatch_revision": pilot.get("dispatch_revision")}):
            raise ValueError("pilot predecessor requires its pinned native qualification workflow")
    if "S09-AC-01" in required and {key: value for key, value in bindings["S09-AC-01"].items()
                                      if key != "dispatch_revision"} not in ({
            "workflow": ".github/workflows/devlake-poc-s09-build-source.yml",
            "job": "observe", "artifact": "devlake-s09-ac01-{run_id}-{run_attempt}"}, {
            "workflow": ".github/workflows/devlake-poc-scenario-source.yml",
            "job": "observe", "artifact": "devlake-offline-S09-AC-01-{run_id}-{run_attempt}"}):
        raise ValueError("S09 clean-build criterion requires a qualified source workflow")
    if "delivery_cleanup" in required and {key: value for key, value in bindings["delivery_cleanup"].items()
                                               if key != "dispatch_revision"} != {
            "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
            "job": "observe", "artifact": "devlake-infrastructure-finalized-{run_id}-{run_attempt}"}:
        raise ValueError("delivery cleanup requires the finalized infrastructure source")
    if "providers" in required and {key: value for key, value in bindings["providers"].items()
                                    if key != "dispatch_revision"} != {
            "workflow": ".github/workflows/devlake-poc-provider-profile.yml",
            "job": "observe", "artifact": "devlake-provider-profile-{run_id}-{run_attempt}"}:
        raise ValueError("provider evidence requires the independent provider/Profile source")

    def read(artifact_id):
        if not isinstance(artifact_id, str) or not artifact_id.isdecimal() or artifact_id == "0":
            raise ValueError("independent source requires an actual GitHub artifact ID")
        url = f"repos/{REPOSITORY}/actions"
        artifact = _metadata(f"{url}/artifacts/{artifact_id}", request)
        source_run = artifact.get("workflow_run")
        run_id = source_run.get("id") if isinstance(source_run, dict) else None
        references = {**manifest.get("criteria", {}), "native": manifest.get("native_receipt"),
                      "providers": manifest.get("provider_receipt"),
                      "delivery_cleanup": manifest.get("delivery_cleanup_receipt"),
                      "pilot": manifest.get("pilot_receipt") if phase in ("closure", "cleanup") else None}
        if sources is not None:
            references.update({f"s02-{key}": value for key, value in sources.items()})
        matching = [criterion_id for criterion_id, reference in references.items()
                    if isinstance(reference, dict) and reference.get("ref") == artifact_id]
        if any(criterion_id.startswith("s02-") for criterion_id in matching) and len(matching) != 1:
            raise ValueError("S02 source artifact identity is ambiguous")
        if "pilot" in matching and (matching != ["pilot"] or artifact.get("id") != int(artifact_id) or
                                     str(run_id) != manifest["pilot"].get("run_id")):
            raise ValueError("pilot predecessor artifact identity is ambiguous or changed")
        if (not matching or type(run_id) is not int or run_id <= 0 or
                artifact.get("expired") is not False or
                any(source_run.get("head_sha") != bindings[criterion_id]["dispatch_revision"]
                    for criterion_id in matching)):
            raise ValueError("independent artifact is missing, expired or from a different release")
        run = _metadata(f"{url}/runs/{run_id}", request)
        attempt = run.get("run_attempt")
        if type(attempt) is not int or attempt <= 0:
            raise ValueError("independent source workflow is missing or incomplete")
        if "pilot" in matching and (str(run_id) != manifest["pilot"].get("run_id") or
                                     str(attempt) != manifest["pilot"].get("run_attempt")):
            raise ValueError("pilot predecessor workflow run or attempt differs")
        jobs = _metadata(f"{url}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", request)
        if (run.get("id") != run_id or
                any(run.get("head_sha") != bindings[criterion_id]["dispatch_revision"]
                    for criterion_id in matching) or
                run.get("conclusion") != "success" or run.get("event") != "workflow_dispatch" or
                run_id == int(manifest["run_id"]) or
                not isinstance(jobs.get("jobs"), list) or
                jobs.get("total_count", 0) != len(jobs["jobs"])):
            raise ValueError("independent source workflow is missing or incomplete")
        run_path = str(run.get("path") or "").split("@", 1)[0]
        if any(
                artifact.get("name") != bindings[criterion_id]["artifact"].format(
                    run_id=run_id, run_attempt=run["run_attempt"]) or
                run_path not in (bindings[criterion_id]["workflow"],
                                 f"{REPOSITORY}/" + bindings[criterion_id]["workflow"]) or
                not any(isinstance(job, dict) and job.get("name") == bindings[criterion_id]["job"] and
                        job.get("conclusion") == "success" and job.get("run_id") == run_id and
                        job.get("runner_name") for job in jobs["jobs"])
                for criterion_id in matching):
            raise ValueError("independent source job or artifact differs from approved bindings")
        archive = request(f"{url}/artifacts/{artifact_id}/zip")
        if not isinstance(archive, bytes) or len(archive) > MAX_ARCHIVE_BYTES:
            raise ValueError("independent source archive is invalid")
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                filename = "summary.json" if matching == ["pilot"] else "observation.json"
                if bundle.namelist() != [filename] or bundle.getinfo(filename).file_size > MAX_RECEIPT_BYTES:
                    raise ValueError("independent source archive must contain one bounded observation")
                raw = bundle.read(filename)
                try:
                    document = json.loads(raw)
                except (UnicodeError, json.JSONDecodeError) as error:
                    raise ValueError("independent source observation is invalid") from error
                if matching == ["pilot"]:
                    if not isinstance(document, dict):
                        raise ValueError("pilot predecessor summary is invalid")
                    return raw
                if (not isinstance(document, dict) or not isinstance(document.get("observations"), dict) or
                        not document["observations"]):
                    raise ValueError("independent source has no observed measurements")
                for criterion_id in matching:
                    proof = SCENARIO_PROOFS.get(criterion_id.split("-", 1)[0])
                    if proof and (document.get("observer") == proof[0] or
                                  proof[1] in document["observations"]):
                        if (len(matching) != 1 or document.get("criterion_id") != criterion_id or
                                document.get("evidence_ref") != next(
                                    (row.get("scenario_reference") for row in plan["criteria"]
                                     if row["criterion_id"] == criterion_id), None) or
                                {key: value for key, value in bindings[criterion_id].items()
                                 if key != "dispatch_revision"} != {
                                    "workflow": ".github/workflows/devlake-poc-native-source.yml",
                                    "job": "observe", "artifact": "devlake-criterion-" + criterion_id +
                                    "-{run_id}-{run_attempt}"}):
                            raise ValueError("S05/S06/S13 proof requires its protected criterion source")
                if "S09-AC-03" in matching and document.get("observer") == "independent-failed-build-retry-source" and (
                        len(matching) != 1 or
                        {key: value for key, value in bindings["S09-AC-03"].items()
                         if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-s09-build-source.yml",
                            "job": "observe", "artifact": "devlake-s09-ac03-{run_id}-{run_attempt}"}):
                    raise ValueError("S09 failed-build criterion requires its protected source workflow")
                if any(criterion_id in ("S07-AC-02", "S07-AC-03", "S07-AC-04") for criterion_id in matching) and (
                        document.get("observer") == "independent-native-recovery-source" or
                        "native_recovery" in document["observations"]):
                    criterion_id = matching[0]
                    if (len(matching) != 1 or criterion_id not in ("S07-AC-02", "S07-AC-03", "S07-AC-04") or
                            {key: value for key, value in bindings[criterion_id].items()
                             if key != "dispatch_revision"} != {
                                "workflow": ".github/workflows/devlake-poc-native-source.yml",
                                "job": "observe", "artifact": "devlake-criterion-" + criterion_id +
                                "-{run_id}-{run_attempt}"}):
                        raise ValueError("S07 recovery requires its protected native source workflow")
                if matching[0].startswith("s02-"):
                    selected = matching[0].removeprefix("s02-")
                    expected_phase = "active" if selected in ("before", "after") else "s02-mode"
                    if (document.get("scope") != "live-source-measurement" or
                            document.get("phase") != expected_phase or
                            document.get("source_revision") != manifest.get("source_revision") or
                            (selected not in ("before", "after") and
                             document["observations"].get("s02_mode", {}).get("mode") != selected)):
                        raise ValueError("S02 source measurement differs from pinned selection")
                if any(criterion_id.startswith("S02-AC-") for criterion_id in matching) and (
                        document.get("observer") == "independent-cell-iam-source" or
                        "s02_sources" in document["observations"]):
                    if (len(matching) != 1 or
                            {key: value for key, value in bindings[matching[0]].items()
                             if key != "dispatch_revision"} != {
                                 "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
                                 "job": "observe", "artifact": "devlake-infrastructure-" + matching[0] +
                                 "-{run_id}-{run_attempt}"}):
                        raise ValueError("S02 criterion requires its protected infrastructure workflow")
                if "S01-AC-03" in matching and document.get("observer") == "independent-measurement-plan-source" and (
                        {key: value for key, value in bindings["S01-AC-03"].items() if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-measurement-plan-source.yml", "job": "observe",
                            "artifact": "devlake-s01-ac03-{run_id}-{run_attempt}"}):
                    raise ValueError("S01 measurement definition requires its protected native source workflow")
                if "S01-AC-01" in matching and document.get("observer") == "independent-evaluation-contract-source" and (
                        {key: value for key, value in bindings["S01-AC-01"].items() if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-evaluation-contract-source.yml", "job": "observe",
                            "artifact": "devlake-s01-ac01-{run_id}-{run_attempt}"}):
                    raise ValueError("S01 evaluation definition requires its protected native source workflow")
                if "S01-AC-02" in matching and (
                        document.get("observer") == "independent-baseline-provider-fixture-source" or
                        "provider_profile" in document["observations"]) and (
                        {key: value for key, value in bindings["S01-AC-02"].items() if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml", "job": "observe",
                            "artifact": "devlake-s01-ac02-{run_id}-{run_attempt}"}):
                    raise ValueError("S01 baseline provider fixtures require their protected native source workflow")
                if "S10-AC-01" in matching and (
                        document.get("observer") in ("independent-jenkins-execution-source",
                                                     "independent-two-provider-execution-source") or
                        "discovery_execution" in document["observations"]) and (
                        {key: value for key, value in bindings["S10-AC-01"].items() if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml", "job": "observe",
                            "artifact": "devlake-s10-ac01-{run_id}-{run_attempt}"}):
                    raise ValueError("S10 execution prerequisite requires its protected source workflow")
                if "S14-AC-01" in matching and (
                        document.get("observer") == "independent-seven-provider-profile-source" or
                        "provider_profile" in document["observations"]) and (
                        {key: value for key, value in bindings["S14-AC-01"].items() if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml", "job": "observe",
                            "artifact": "devlake-s14-ac01-{run_id}-{run_attempt}"}):
                    raise ValueError("S14 provider/Profile result requires its protected source workflow")
                if "S14-AC-05" in matching and (
                        document.get("observer") == "independent-seven-provider-supplement-source" or
                        "provider_profile" in document["observations"]) and (
                        len(matching) != 1 or
                        {key: value for key, value in bindings["S14-AC-05"].items()
                         if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml",
                            "job": "observe", "artifact": "devlake-s14-ac05-{run_id}-{run_attempt}"}):
                    raise ValueError("S14 supplement requires its protected provider source workflow")
                if "S14-AC-03" in matching and (document.get("observer") ==
                        "independent-normalized-collection-source" or
                        "normalized_collection" in document["observations"]) and (
                        len(matching) != 1 or
                        {key: value for key, value in bindings["S14-AC-03"].items()
                         if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-collection-source.yml",
                            "job": "observe", "artifact": "devlake-collection-S14-AC-03-{run_id}-{run_attempt}"}):
                    raise ValueError("S14 normalized collection requires its protected source workflow")
                for criterion_id in (f"{story}-AC-{number:02}" for story in ("S03", "S04")
                                     for number in range(1, 4)):
                    if criterion_id in matching and (document.get("observer") ==
                            "independent-normalized-collection-source" or
                            "normalized_collection" in document["observations"]) and (
                            len(matching) != 1 or
                            {key: value for key, value in bindings[criterion_id].items()
                             if key != "dispatch_revision"} != {
                                "workflow": ".github/workflows/devlake-poc-collection-source.yml",
                                "job": "observe", "artifact": "devlake-collection-" + criterion_id +
                                "-{run_id}-{run_attempt}"}):
                        raise ValueError("S03/S04 collection requires its protected source workflow")
                if "S08-AC-03" in matching and document.get("observer") == "independent-cleanup-source" and (
                        {key: value for key, value in bindings["S08-AC-03"].items()
                         if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
                            "job": "observe",
                            "artifact": "devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}"}):
                    raise ValueError("S08 cleanup criterion requires a dedicated finalized source artifact")
                if "S14-AC-04" in matching and document.get("observer") == "independent-tool-cleanup-source" and (
                        len(matching) != 1 or
                        {key: value for key, value in bindings["S14-AC-04"].items()
                         if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
                            "job": "observe", "artifact": "devlake-infrastructure-S14-AC-04-{run_id}-{run_attempt}"}):
                    raise ValueError("S14 tool cleanup requires a dedicated finalized source artifact")
                if any(criterion_id in ("S08-AC-01", "S08-AC-02") for criterion_id in matching) and (
                        document.get("observer") == "independent-recommendation-review-source" or
                        "recommendations" in document["observations"]):
                    criterion_id = matching[0]
                    if (len(matching) != 1 or criterion_id not in ("S08-AC-01", "S08-AC-02") or
                            {key: value for key, value in bindings[criterion_id].items()
                             if key != "dispatch_revision"} != {
                                "workflow": ".github/workflows/devlake-poc-native-source.yml",
                                "job": "observe", "artifact": "devlake-criterion-" + criterion_id +
                                "-{run_id}-{run_attempt}"}):
                        raise ValueError("S08 recommendations require a dedicated native source artifact")
                if "S07-AC-01" in matching and document.get("observer") == "independent-operating-criterion-source" and (
                        {key: value for key, value in bindings["S07-AC-01"].items() if key != "dispatch_revision"} != {
                            "workflow": ".github/workflows/devlake-poc-operating-source.yml", "job": "observe",
                            "artifact": "devlake-s07-ac01-{run_id}-{run_attempt}"}):
                    raise ValueError("S07 operating criterion requires its protected read-only source workflow")
                for criterion_id in ("S12-AC-01", "S12-AC-02", "S12-AC-03"):
                    if criterion_id in matching and document.get("observer") == "independent-policy-realm-source" and (
                            {key: value for key, value in bindings[criterion_id].items() if key != "dispatch_revision"} != {
                                "workflow": ".github/workflows/devlake-poc-policy-realm-source.yml", "job": "observe",
                                "artifact": "devlake-policy-" + criterion_id + "-{run_id}-{run_attempt}"}):
                        raise ValueError("S12 policy-realm criterion requires its protected controlled source workflow")
                if any(bindings[criterion_id]["workflow"] ==
                       ".github/workflows/devlake-poc-scenario-source.yml" for criterion_id in matching):
                    execution = document["observations"].get("scenario_execution")
                    if (len(matching) != 1 or
                            not re.fullmatch(r"S(?:02|03|04|05|06|07|09|13)-AC-0[1-9]", matching[0]) or
                            document.get("observer") != "controlled-scenario-runner" or
                            not isinstance(execution, dict) or execution.get("scope") != "offline-contract" or
                            execution.get("status") not in ("pass", "fail", "skipped", "not-run") or
                            document.get("outcome") != (
                                "not-run" if execution["status"] == "pass" else execution["status"])):
                        raise ValueError("controlled offline scenario source differs from approved workflow")
                return raw
        except (OSError, zipfile.BadZipFile) as error:
            raise ValueError("independent source archive is invalid") from error

    return read


def completed_pilot(manifest, plan, current_run_id, request=None):
    from verify_campaign import _pilot_pins, native_pilot_artifact, required_closure_criteria

    request = request or _github
    required_closure_criteria(plan)
    selected = {**_pilot_pins(manifest), "dispatch_revision": manifest.get("dispatch_revision"),
                "provider_selection": manifest.get("provider_selection")}
    if (any(not isinstance(selected[field], str) or not re.fullmatch(r"[a-f0-9]{40}", selected[field])
            for field in ("source_revision", "definition_revision", "dispatch_revision")) or
            not isinstance(current_run_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", current_run_id) or
            current_run_id == selected["run_id"]):
        raise ValueError("normal completion requires pinned independent pilot workflow revisions")
    artifact_name = f"devlake-pilot-{selected['run_id']}-{selected['run_attempt']}"
    inventory = _metadata(f"repos/{REPOSITORY}/actions/runs/{selected['run_id']}/artifacts?per_page=100", request)
    artifacts = inventory.get("artifacts")
    if (not isinstance(artifacts, list) or len(artifacts) > 100 or
            inventory.get("total_count") != len(artifacts) or
            any(not isinstance(artifact, dict) for artifact in artifacts)):
        raise ValueError("pilot artifact inventory is incomplete")
    matching = [artifact for artifact in artifacts if artifact.get("name") == artifact_name]
    if not matching:
        return None
    if len(matching) != 1 or type(matching[0].get("id")) is not int or matching[0]["id"] <= 0:
        raise ValueError("pilot qualification artifact is ambiguous or invalid")
    artifact_id = str(matching[0]["id"])
    binding = {"workflow": ".github/workflows/devlake-poc-qualify.yml", "job": "qualify",
               "artifact": "devlake-pilot-{run_id}-{run_attempt}",
               "dispatch_revision": selected["dispatch_revision"]}
    reader = approved_reader({"run_id": current_run_id, "criteria": {}, "pilot": selected,
                              "pilot_receipt": {"ref": artifact_id}}, plan, {"pilot": binding},
                             request, phase="cleanup")
    raw = reader(artifact_id)
    summary = json.loads(raw)
    if _pilot_pins(summary) != _pilot_pins(selected):
        raise ValueError("normal completion pilot differs from sealed campaign")
    native_pilot_artifact(summary, selected, artifact_name, plan)
    return {**{field: selected[field] for field in
               ("source_revision", "definition_revision", "dispatch_revision", "run_id", "run_attempt")},
            "artifact_id": artifact_id, "sha256": hashlib.sha256(raw).hexdigest()}
