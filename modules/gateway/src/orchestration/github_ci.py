"""Resolve expected Actions workflows before observing their runs.

No repository names or job names are platform policy. Immutable target/head
configuration and the complete PR diff determine applicability. Unsupported
filters refuse resolution rather than interpreting missing runs as success.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections import OrderedDict

import yaml

from .merge_evidence import CheckEvidence, EligibilityReason, EvidenceUnavailableError, SourceEvidence

_BLOBS = OrderedDict()  # Verified immutable Git objects; bounded across polling calls.


def unresolved():
    raise EvidenceUnavailableError(EligibilityReason.CI_REQUIREMENTS_UNRESOLVED)


def matches(pattern, value):
    """Bounded common Actions filter syntax; never approximate unknown syntax."""
    if not isinstance(pattern, str) or not pattern or len(pattern) > 512:
        unresolved()
    if any(c in pattern for c in "{}()"):
        unresolved()
    parts = []
    index = 0
    while index < len(pattern):
        if pattern[index : index + 3] == "**/":
            parts.append("(?:.*/)?")
            index += 3
        elif pattern[index : index + 2] == "**":
            parts.append(".*")
            index += 2
        elif pattern[index] == "\\":
            index += 1
            if index >= len(pattern):
                unresolved()
            parts.append(re.escape(pattern[index]))
            index += 1
        elif pattern[index] == "[":
            end = pattern.find("]", index + 1)
            if end < 0 or not re.fullmatch(r"[a-zA-Z0-9-]+", pattern[index + 1 : end]):
                unresolved()
            parts.append(pattern[index : end + 1])
            index = end + 1
        elif pattern[index] in "?+":
            if not parts or pattern[index - 1] in "*?+":
                unresolved()
            parts[-1] = f"(?:{parts[-1]}){pattern[index]}"
            index += 1
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    try:
        return re.fullmatch("".join(parts), value) is not None
    except re.error:
        unresolved()


def selected(patterns, value):
    if not isinstance(patterns, list) or not patterns or len(patterns) > 512:
        unresolved()
    result = False
    for pattern in patterns:
        if not isinstance(pattern, str):
            unresolved()
        negative = pattern.startswith("!")
        if matches(pattern[1:] if negative else pattern, value):
            result = not negative
    return result


def parse_workflow(document):
    try:
        # Both BaseLoaders preserve `on` and scalar strings without constructing
        # YAML objects. LibYAML avoids spending the engine observation deadline
        # repeatedly parsing a repository's complete workflow directory.
        workflow = yaml.load(document, Loader=getattr(yaml, "CBaseLoader", yaml.BaseLoader))
    except yaml.YAMLError:
        unresolved()
    if not isinstance(workflow, dict) or "on" not in workflow:
        unresolved()
    return workflow


def applies(document, *, event, branch, paths):
    return workflow_applies(parse_workflow(document), event=event, branch=branch, paths=paths)


def workflow_applies(workflow, *, event, branch, paths):
    triggers = workflow["on"]
    if isinstance(triggers, str):
        return triggers == event
    if isinstance(triggers, list):
        return event in triggers
    if not isinstance(triggers, dict):
        unresolved()
    if event not in triggers:
        return False
    filters = triggers[event] or {}
    if not isinstance(filters, dict):
        unresolved()
    if set(filters) - {"branches", "branches-ignore", "paths", "paths-ignore", "tags", "tags-ignore", "types"}:
        unresolved()
    # A lifecycle-only workflow is not a validation workflow for new revisions.
    if "types" in filters:
        if not isinstance(filters["types"], list):
            unresolved()
        if not set(filters["types"]) & {"opened", "synchronize", "reopened", "ready_for_review"}:
            return False
    if "branches" in filters and "branches-ignore" in filters or "paths" in filters and "paths-ignore" in filters:
        unresolved()
    if "branches" in filters and not selected(filters["branches"], branch):
        return False
    if "branches-ignore" in filters and selected(filters["branches-ignore"], branch):
        return False
    if event == "push" and ("tags" in filters or "tags-ignore" in filters) and not ({"branches", "branches-ignore"} & filters.keys()):
        return False
    if "paths" in filters and not any(selected(filters["paths"], path) for path in paths):
        return False
    if "paths-ignore" in filters and all(selected(filters["paths-ignore"], path) for path in paths):
        return False
    return True


async def expected_workflows(observer, binding, pr, head, base, base_ref):
    root = f"/repos/{binding.repo}"
    paths = set()
    files = await observer.pages(f"{root}/pulls/{binding.pr_number}/files", kind="ci_changed_files")
    if type(pr.get("changed_files")) is not int or len(files) != pr["changed_files"]:
        unresolved()
    for file in files:
        if not isinstance(file, dict) or not isinstance(file.get("filename"), str):
            unresolved()
        paths.add(file["filename"])
        if file.get("previous_filename"):
            paths.add(file["previous_filename"])
    expected = set()
    parsed = {}  # One parse per distinct immutable document across both revisions.
    source_branch = pr.get("head", {}).get("ref")
    if not isinstance(source_branch, str) or not source_branch:
        unresolved()
    semaphore = asyncio.Semaphore(8)

    async def read(entry):
        async with semaphore:
            sha = entry.get("sha")
            if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha):
                unresolved()
            cache_key = (binding.repo, sha)
            if cache_key in _BLOBS:
                document, source = _BLOBS[cache_key]
                _BLOBS.move_to_end(cache_key)
                observer.sources.append(source)
                return entry["path"], document
            blob = await observer.get(f"{root}/git/blobs/{sha}", kind="ci_workflow_blob")
            if blob.get("encoding") != "base64" or blob.get("sha") != sha:
                unresolved()
            try:
                raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
                if len(raw) > 256 * 1024:
                    unresolved()
                if hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest() != sha:
                    unresolved()
                document = raw.decode("utf-8")
                source = next((s for s in reversed(observer.sources) if s.url.endswith(f"/git/blobs/{sha}")), None)
                if source is not None:
                    _BLOBS[cache_key] = (document, source)
                    if len(_BLOBS) > 512:
                        _BLOBS.popitem(last=False)
                return entry["path"], document
            except (ValueError, KeyError, UnicodeError):
                unresolved()

    # Include the target definition so a PR cannot waive checks by deleting or
    # narrowing its own workflow. A deliberate policy removal needs owner action.
    for revision in dict.fromkeys((base, head)):
        entries = await observer.get(f"{root}/contents/.github/workflows", kind="ci_workflows", params={"ref": revision}, absent=True)
        if entries is None:
            continue
        if not isinstance(entries, list) or len(entries) > 256:
            unresolved()
        workflows = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                unresolved()
            if entry["path"].endswith((".yml", ".yaml")):
                if entry.get("type") != "file" or not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", entry["path"]):
                    unresolved()
                workflows.append(entry)
        for path, document in await asyncio.gather(*(read(entry) for entry in workflows)):
            if document not in parsed:
                parsed[document] = parse_workflow(document)
            workflow = parsed[document]
            for event, branch in (("pull_request", base_ref), ("push", source_branch)):
                if workflow_applies(workflow, event=event, branch=branch, paths=paths):
                    expected.add((path, event))
            # These workflows run in the target context; a head-only run cannot
            # prove which PR revision they validated. Do not invent an attestation.
            if workflow_applies(workflow, event="pull_request_target", branch=base_ref, paths=paths):
                unresolved()
    return expected


async def workflow_checks(observer, binding, pr, head, base, base_ref):
    start = len(observer.sources)
    expected = await expected_workflows(observer, binding, pr, head, base, base_ref)
    runs = (
        await observer.pages(f"/repos/{binding.repo}/actions/runs", kind="ci_workflow_runs", key="workflow_runs", params={"head_sha": head})
        if expected
        else []
    )
    result = []
    for path, event in sorted(expected):
        candidates = []
        for run in runs:
            if not isinstance(run, dict):
                unresolved()
            if run.get("head_sha") != head or run.get("path") != path or run.get("event") != event:
                continue
            if run.get("head_branch") != pr["head"]["ref"]:
                continue
            pulls = run.get("pull_requests")
            if not isinstance(pulls, list):
                unresolved()
            if event == "pull_request":
                # Retargeting a PR can keep the same source SHA and workflow
                # path. Evidence associated with the old target cannot pass.
                if pulls and not any(
                    p.get("number") == binding.pr_number and (p.get("base") or {}).get("ref") == base_ref and (p.get("head") or {}).get("sha") == head
                    for p in pulls
                ):
                    continue
                if not pulls and not pr.get("merged"):
                    unresolved()
            if type(run.get("id")) is not int or run["id"] <= 0:
                unresolved()
            candidates.append(run)
        run = max(candidates, key=lambda r: r["id"]) if candidates else None
        if run is None:
            state, identifier = "pending", 0
        else:
            identifier = run["id"]
            status = run.get("status")
            if status == "completed":
                state = "success" if run.get("conclusion") == "success" else "failure"
            elif status in {"queued", "in_progress", "waiting", "pending", "requested"}:
                state = "pending"
            else:
                unresolved()
        result.append(CheckEvidence(f"{path} ({event})", None, state, identifier, "github_workflow"))
    # Bound the stored projection without dropping provenance: commit all read
    # digests (including file selection/config) into one deterministic digest.
    sources = observer.sources[start:]
    digest = hashlib.sha256(json.dumps(sorted((s.kind, s.url, s.payload_sha256) for s in sources), separators=(",", ":")).encode()).hexdigest()
    observer.sources[start:] = [
        SourceEvidence(
            "ci_requirements",
            f"https://api.github.com/repos/{binding.repo}/pulls/{binding.pr_number}",
            observer.clock(),
            digest,
            hashlib.sha256(json.dumps(sorted((s.kind, s.url, s.semantic_sha256) for s in sources), separators=(",", ":")).encode()).hexdigest(),
        )
    ]
    return tuple(result)
