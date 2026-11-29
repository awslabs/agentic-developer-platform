"""Translate selected provider evidence into an ordinary immutable Task board.

The original proposals and finding descriptions remain evidence. This producer
does not grant tools, change scan authority, or mark a vulnerability resolved.
"""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import re
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from l5_services.continuum_review_context import encoded
from l5_services.models.security_remediation import SecurityRemediation

ARTIFACT_ID = re.compile(r"art_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
MAX_ARTIFACT = 262144
MAX_BOARD = 32768


def evidence_parts(patches, context, checkpoint=None):
    """Pack complete JSON documents, reserving the fourth input for the board."""
    issues = {item["issue_id"]: item for item in context["issues"]}
    documents, current = [], []
    for patch in patches:
        item = {"patch": patch, "issue": issues[patch["issue_id"]]}
        candidate = {"schema_version": "1.0", "items": [*current, item], "owner_constraints": context["owner_constraints"]}
        if len(encoded(candidate)) > MAX_ARTIFACT:
            if not current:
                return None
            documents.append({**candidate, "items": current})
            current = [item]
            if len(encoded({**candidate, "items": current})) > MAX_ARTIFACT:
                return None
        else:
            current.append(item)
    if current:
        documents.append({"schema_version": "1.0", "items": current, "owner_constraints": context["owner_constraints"]})
    if checkpoint is not None:
        if not documents:
            return None
        candidate = {**documents[0], "retained_checkpoint": checkpoint}
        if len(encoded(candidate)) <= MAX_ARTIFACT:
            documents[0] = candidate
        else:
            documents.append({"schema_version": "1.0", "items": [], "owner_constraints": context["owner_constraints"], "retained_checkpoint": checkpoint})
    return documents if len(documents) <= 3 and all(len(encoded(doc)) <= MAX_ARTIFACT for doc in documents) else None


def board_definition(documents, artifact_ids, acceptance_criteria):
    items, item_files = [], {}
    descriptions = {}
    checkpoints = [
        {"artifact_id": identifier, "content_sha256": sha256(encoded(document)).hexdigest(), "pointer": "/retained_checkpoint/" + part}
        for document, identifier in zip(documents, artifact_ids, strict=True) if "retained_checkpoint" in document
        for part in ("board", "validation", *(["uncommitted_work"] if document["retained_checkpoint"].get("uncommitted_work") else []),
                     *(["ci"] if document["retained_checkpoint"].get("ci") else []))
    ]
    for document, artifact_id in zip(documents, artifact_ids, strict=True):
        digest = sha256(encoded(document)).hexdigest()
        for index, entry in enumerate(document["items"]):
            patch, issue = entry["patch"], entry["issue"]
            item_id = "finding-" + sha256(issue["issue_id"].encode()).hexdigest()[:24]
            files = set()
            for line in patch["patch"].splitlines():
                if line.startswith(("+++ ", "--- ")):
                    path = line[4:].split("\t", 1)[0]
                    if path != "/dev/null":
                        files.add(path[2:] if path.startswith(("a/", "b/")) else path)
            title = issue["findings"][0]["claim"].splitlines()[0][:200]
            items.append({
                "id": item_id, "title": title or "Review selected finding",
                "description": "Review this finding and its original proposal, reconcile related changes, and implement a compatible fix within the Task scope. Record any unresolved issue honestly.",
                "dependencies": [],
                "input_refs": [
                    {"artifact_id": artifact_id, "content_sha256": digest, "pointer": f"/items/{index}"},
                    {"artifact_id": artifact_id, "content_sha256": digest, "pointer": "/owner_constraints"},
                    *checkpoints,
                ],
                "acceptance_criteria": ["Address the linked finding without weakening the shared acceptance checks.",
                                        "Provide change and validation evidence; report an incompatible proposal as blocked."],
            })
            item_files[item_id] = files
            descriptions[item_id] = items[-1]["description"]
    # Shared files require coordinated review, not an invented prerequisite that
    # forces one vulnerability to pass combined checks before another is edited.
    for item in items:
        related = [other["id"] for other in items if other["id"] != item["id"]
                   and item_files[item["id"]] & item_files[other["id"]]]
        if related:
            item["description"] += " The proposed changes share files with these items; review them together: " + ", ".join(related) + "."
    board = {"schema_version": "1.0", "kind": "task_board", "title": "Review and repair selected security findings",
             "acceptance_criteria": acceptance_criteria, "items": items}
    if len(encoded(board)) > MAX_BOARD:
        # Repeated lists of related item IDs grow quadratically. Name their
        # shared files instead, keeping every finding and evidence reference.
        # Boards that already fit remain byte-identical for prepared uploads.
        counts = Counter(path for files in item_files.values() for path in files)
        for item in items:
            shared = sorted(path for path in item_files[item["id"]] if counts[path] > 1)
            if not shared:
                continue
            compact = (descriptions[item["id"]] + " The proposed changes share these files with other board items; "
                       "review their edits together: " + ", ".join(shared) + ".")
            if len(encoded(compact)) < len(encoded(item["description"])):
                item["description"] = compact
    if len(encoded(board)) > MAX_BOARD and checkpoints:
        # Board, validation and uncommitted-work pointers share one immutable
        # checkpoint. Link its parent once per item instead of repeating the
        # artifact identity and digest for each child. All evidence remains
        # selectable through ordinary JSON-pointer reads; existing boards that
        # fit keep their original bytes and prepared upload identities.
        parents = {}
        for ref in checkpoints:
            parents[(ref["artifact_id"], ref["content_sha256"])] = {**ref, "pointer": "/retained_checkpoint"}
        for item in items:
            item["input_refs"] = [ref for ref in item["input_refs"] if ref not in checkpoints] + list(parents.values())
    return board


def board_plan(request, patches, context, *, checkpoint=None):
    """Construct immutable transport from supplied, already sealed evidence."""
    documents = evidence_parts(patches, context, checkpoint)
    request = deepcopy(request)
    payload = request["inputs"]["continuum_remediation"]
    payload.pop("patch", None)
    payload.pop("review_context", None)
    payload["patches"] = [{key: value for key, value in patch.items() if key != "patch"} for patch in patches]
    payload["patch_set_sha256"] = sha256(encoded(patches)).hexdigest()
    payload["patch_payload_format"] = "CONTINUUM_BOARD_EVIDENCE_JSON_V1"
    request["instructions"] += (
        " Begin with the attached task board. Read the referenced evidence for each item through the admitted artifact tools; "
        "handle related findings together and maintain the board as work proceeds. Each evidence part is a complete JSON document. "
        "Preserve and verify original proposal digests, review every linked finding and all owner_constraints, and retain the original "
        "patch_set_sha256 and review_context_sha256 when reconstructing their canonical collections. Board progress does not certify "
        "vulnerability resolution. Run all shared checks on the combined final change before publication."
    )
    if payload.get("recovery_note"):
        request["instructions"] += (
            " Read continuum_remediation.recovery_note for the owner's diagnosis of the previous attempt. "
            "It is recovery guidance; the original source scope, owner constraints and acceptance checks remain controlling."
        )
    if checkpoint is not None:
        request["instructions"] += (
            " The host restores the retained checkpoint tree before you start. Continue that existing repair; do not reapply original proposals "
            "or restart the work. Read retained_checkpoint for the previous board and validation results, fix the outstanding failures, "
            "then run every enrolled check on your final tree. Prior checks are historical evidence, not validation of new edits."
        )
        if checkpoint.get("uncommitted_work"):
            request["instructions"] += (
                " The restored tree is the last committed checkpoint. Later confirmed but uncommitted edits are retained separately "
                "in retained_checkpoint.uncommitted_work and have NOT been applied. Review every retained edit against the findings "
                "and original constraints; record whether you keep, correct or reject it on the board with evidence. Apply any selected "
                "change through the ordinary repository tools and validate the resulting committed tree. Do not silently drop this work "
                "or treat its successful write receipt as validation."
            )
    parts, raw = [], b""
    for document in documents or []:
        content = encoded(document)
        parts.append({"offset": len(raw), "content_length": len(content), "content_sha256": sha256(content).hexdigest()})
        raw += content
    payload["patch_parts"] = parts
    request_hash = sha256(encoded(request)).hexdigest()
    return request, documents, parts, raw, request_hash


async def prepare_board(store, run, result_id, artifact_id, body, prior, request, patches, context, constraints, *, preferences_reader, public):
    checkpoint = prior.receipt.get("retained_checkpoint") if prior else None
    request["inputs"].pop("repository_checkpoint", None)
    request, documents, parts, raw, request_hash = board_plan(request, patches, context, checkpoint=checkpoint)
    if prior and (prior.actor_id != store.actor_id or prior.receipt.get("task_board_request_sha256") != request_hash):
        raise HTTPException(409, detail={"code": "remediation_already_prepared"})
    receipt = deepcopy(prior.receipt) if prior else {
        "state": "awaiting_artifacts" if documents else "delivery_limit_exceeded",
        "task_request": request, "task_board_enabled": True, "task_board_request_sha256": request_hash,
        "idempotency_key": str(uuid5(NAMESPACE_URL, ":".join((run.tenant_id, result_id, artifact_id)))),
        "fixed": False, "review_constraints": constraints,
        **({"initiation_operation_id": store.security_remediation_initiation_id}
           if getattr(store, "security_remediation_initiation_id", None) else {}),
        **({"patch_artifact_ids": sorted(patch["artifact_id"] for patch in patches)} if len(patches) > 1 else {}),
        **({"patch_upload": {"patch": raw.decode(), "parts": parts, "content_type": "application/json"}} if documents else {}),
    }
    if prior:
        if body.get("delivery_mode", receipt.get("delivery_mode", "pull_request")) != receipt.get("delivery_mode", "pull_request"):
            raise HTTPException(409, detail={"code": "remediation_delivery_intent_changed"})
        if "auto_rescan" in body:
            if ((receipt.get("merge_workflow") and body["auto_rescan"] != receipt.get("auto_rescan", False))
                    or receipt.get("auto_rescan") is True and body["auto_rescan"] is not True):
                raise HTTPException(409, detail={"code": "remediation_rescan_intent_changed"})
            receipt["auto_rescan"] = body["auto_rescan"]
            if body["auto_rescan"] and receipt["state"] == "pr_ready_unverified":
                receipt["state"] = "awaiting_rescan"
    else:
        preferences = await preferences_reader(store, run) if not {"auto_rescan", "delivery_mode"}.issubset(body) else {}
        delivery = body.get("delivery_mode", preferences.get("delivery_mode", "pull_request"))
        if delivery == "auto_merge":
            reader = getattr(store, "security_remediation_defaults", None)
            if not callable(reader) or (await reader(run)).get("auto_merge_allowed") is not True:
                raise HTTPException(409, detail={"code": "remediation_merge_not_enrolled"})
        receipt.update(delivery_mode=delivery, auto_rescan=body.get("auto_rescan", preferences.get("auto_rescan", False)))
    ids = body.get("artifact_ids", receipt.get("evidence_artifact_ids"))
    board_id = body.get("board_artifact_id")
    if ids is not None:
        if (documents is None or not isinstance(ids, list) or len(ids) != len(parts)
                or any(not isinstance(value, str) or not ARTIFACT_ID.fullmatch(value) for value in ids) or len(set(ids)) != len(ids)):
            raise HTTPException(422, detail={"code": "remediation_artifacts_invalid"})
        if receipt.get("evidence_artifact_ids", ids) != ids:
            raise HTTPException(409, detail={"code": "remediation_artifacts_changed"})
        definition = encoded(board_definition(documents, ids, request["acceptance_criteria"]))
        if len(definition) > MAX_BOARD:
            raise HTTPException(422, detail={"code": "remediation_board_too_large"})
        board_upload = {"content": definition.decode(), "content_length": len(definition), "content_sha256": sha256(definition).hexdigest()}
        receipt.update(evidence_artifact_ids=ids, board_upload=board_upload)
        if "artifact_ids" not in receipt["task_request"]:
            receipt["task_request"]["artifact_ids"] = ids
            receipt["state"] = "awaiting_board"
        if checkpoint is not None:
            index = next(index for index, document in enumerate(documents) if "retained_checkpoint" in document)
            receipt["task_request"]["inputs"]["repository_checkpoint"] = {
                "schema_version": "1.0", "artifact_id": ids[index], "content_sha256": parts[index]["content_sha256"],
                "pointer": "/retained_checkpoint/manifest", "tree": checkpoint["manifest"]["tree"],
            }
        if board_id is not None:
            if not isinstance(board_id, str) or not ARTIFACT_ID.fullmatch(board_id) or board_id in ids:
                raise HTTPException(422, detail={"code": "remediation_artifacts_invalid"})
            marker = {"artifact_id": board_id, "version": 1, "content_sha256": board_upload["content_sha256"]}
            existing = receipt["task_request"]["inputs"].get("task_board")
            if existing is not None and existing != marker:
                raise HTTPException(409, detail={"code": "remediation_artifacts_changed"})
            if existing is None:
                receipt["task_request"]["inputs"]["task_board"] = marker
                receipt["task_request"]["artifact_ids"] = [*ids, board_id]
                receipt["state"] = "reviewed"
    elif board_id is not None:
        raise HTTPException(422, detail={"code": "remediation_artifacts_invalid"})
    if prior:
        if receipt != prior.receipt:
            prior.receipt, prior.updated_at = receipt, store.clock()
            await store.session.commit()
    else:
        store.session.add(SecurityRemediation(tenant_id=run.tenant_id, result_id=result_id, artifact_id=artifact_id,
                          actor_id=store.actor_id, receipt=receipt, updated_at=store.clock()))
        try:
            await store.session.commit()
        except IntegrityError:
            await store.session.rollback()
            from l5_services.security_remediation import prepare
            return await prepare(store, result_id, artifact_id, body)
    return public(receipt)
