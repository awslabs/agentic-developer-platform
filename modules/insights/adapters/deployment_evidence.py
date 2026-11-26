"""Map source-owned observed receipts into immutable deployment attempt records."""

import base64
import hashlib
import json
import re

from .source import check, envelope, reference


OUTCOMES = {
    "pending": "pending", "running": "running", "succeeded": "succeeded",
    "success": "succeeded", "failed": "failed", "failure": "failed",
    "cancelled": "cancelled", "canceled": "cancelled",
}


def native_documents(item, *, source_connection_id, policy_revision):
    """Select an existing retained Gateway action, without treating a dispatch as an observation."""
    if item.get("record_type") != "action" or (item.get("payload") or {}).get("action_kind") != "deployment_verification":
        return []
    receipt = (item["payload"].get("detail") or {}).get("deployment_receipt")
    if not isinstance(receipt, dict) or not all(isinstance(item.get(key), str) and item[key]
                                               for key in ("tenant_id", "project_id", "product_id", "record_id", "event_time")):
        raise ValueError("retained deployment receipt or source identity missing")
    if not isinstance(receipt.get("operation_key"), str) or not receipt["operation_key"]:
        raise ValueError("native deployment operation identity missing")
    raw = json.dumps(item, sort_keys=True, separators=(",", ":")).encode()
    native_hash = hashlib.sha256(raw).hexdigest()
    receipt_hash = hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    targets = receipt.get("targets") or []
    target_fields = ("provider", "account_id", "region", "resource_kind", "resource_id")
    qualified_targets = (isinstance(targets, list) and bool(targets) and
                         all(isinstance(target, dict) and all(target.get(field) for field in target_fields)
                             for target in targets))
    environment = (json.dumps([dict(zip(target_fields, identity)) for identity in sorted({
        tuple(target[field] for field in target_fields) for target in targets
    })], sort_keys=True, separators=(",", ":")) if qualified_targets else None)
    components = receipt.get("components") or [None]
    if not isinstance(components, list) or len(components) > 32:
        raise ValueError("invalid native deployment components")
    documents = []
    for component in components:
        if component is not None and not isinstance(component, dict):
            raise ValueError("invalid native deployment component")
        service = component.get("component") if component else None
        observed_at = (component.get("observed_at") if component else None) or receipt.get("observed_at")
        observed = (receipt.get("delivery_complete") is True and receipt.get("docs_only") is False
                    and qualified_targets and component is not None and isinstance(service, str) and service
                    and component.get("healthy") is True
                    and component.get("actual_revision") == receipt.get("actual_revision")
                    and isinstance(observed_at, str) and observed_at.endswith("Z"))
        artifact_digest = component.get("image_digest") if observed else None
        if artifact_digest is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest):
            artifact_digest = None
        classification = {"dev": "development", "staging": "staging", "prod": "production"}.get(
            component.get("environment") if component else None)
        payload = {"status": "succeeded" if observed else "unknown", "observed_at": observed_at
                   if isinstance(observed_at, str) and observed_at.endswith("Z") else None,
                   "artifact_digest": artifact_digest}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        documents.append({
            "schema_version": "deployment-evidence-v1", "kind": "deployment",
            "tenant_id": item["tenant_id"], "project_id": item["project_id"],
            "product_id": item["product_id"],
            "source_connection_id": source_connection_id, "policy_revision": policy_revision,
            "source_revision": native_hash, "produced_at": item["event_time"],
            "deployment_id": receipt["operation_key"],
            "attempt_id": item["record_id"] + (":" + service if service else ""),
            "service": service, "environment": environment,
            "classification": classification, "started_at": None, "finished_at": None,
            "actual_revision": receipt.get("actual_revision"),
            "native_item_b64": base64.b64encode(raw).decode(), "native_sha256": native_hash,
            "native_kind": "gateway",
            "receipt": {"version_id": receipt_hash, "sha256": digest, "observer": "adp.delivery",
                        "payload": payload},
        })
    return documents


def argocd_documents(record, *, tenant_id, project_id, product_id, source_connection_id,
                     policy_revision, observed_at):
    """Adapt an already selected retained Argo sync snapshot; never resolve provider URLs."""
    if record.get("Kind") != "sync_operation":
        return []
    try:
        raw_application = base64.b64decode(record["Raw"], validate=True)
        if hashlib.sha256(raw_application).hexdigest() != record["Revision"]:
            raise ValueError("Argo snapshot revision differs from retained bytes")
        application = json.loads(raw_application)
        service = application["metadata"]["name"]
        if record["ID"] != service or not application["spec"]["project"]:
            raise ValueError("Argo application differs from selected scope")
        operation = application["status"].get("operationState")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("invalid retained Argo sync snapshot") from error
    if not isinstance(operation, dict):
        return []
    phase = operation.get("phase")
    finished_at = operation.get("finishedAt")
    observed_time = finished_at if isinstance(finished_at, str) and finished_at.endswith("Z") else None
    revision = (operation.get("syncResult") or {}).get("revision")
    gitops_revision = revision if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) else None
    payload = {"status": phase if isinstance(phase, str) and phase else "unknown",
               "observed_at": observed_time, "artifact_digest": None}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    raw_record = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    return [{
        "schema_version": "deployment-evidence-v1", "kind": "deployment",
        "tenant_id": tenant_id, "project_id": project_id, "product_id": product_id,
        "source_connection_id": source_connection_id, "policy_revision": policy_revision,
        "source_revision": record["Revision"], "produced_at": observed_at,
        "deployment_id": service, "attempt_id": str(operation.get("id") or record["Revision"]),
        "service": service, "environment": None, "classification": None,
        "started_at": operation.get("startedAt"), "finished_at": observed_time,
        "gitops_revision": gitops_revision,
        "native_item_b64": base64.b64encode(raw_record).decode(),
        "native_sha256": hashlib.sha256(raw_record).hexdigest(), "native_kind": "argocd",
        "receipt": {"version_id": record["Revision"], "sha256": digest, "observer": "argocd",
                    "payload": payload},
    }]


def identity_key(document, revision=None):
    receipt = document["receipt"]
    version = revision if revision is not None else receipt["version_id"] if receipt else document["source_revision"]
    identity = ["deployment", document["source_connection_id"], document["source_revision"],
                document["deployment_id"], document["attempt_id"], version]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def normalize(document, *, tenant_id, project_id, source_connection_id):
    check(document, "deployment", tenant_id=tenant_id, project_id=project_id,
          source_connection_id=source_connection_id)
    for name in ("build_ref", "commit_ref"):
        qualified = document.get(name)
        if qualified is not None and any(qualified[field] != value for field, value in (
                ("tenant_id", tenant_id), ("project_id", project_id),
                ("source_connection_id", source_connection_id))):
            raise ValueError("unverified cross-source deployment reference")
        if qualified is not None and qualified["record_type"] != name.removesuffix("_ref"):
            raise ValueError("deployment reference has the wrong record type")
    if "native_item_b64" in document or "native_sha256" in document:
        try:
            raw = base64.b64decode(document["native_item_b64"], validate=True)
            item = json.loads(raw)
            if not isinstance(item, dict):
                raise ValueError("native deployment source must be an object")
            if document.get("native_kind") == "argocd":
                expected = argocd_documents(item, tenant_id=tenant_id, project_id=project_id,
                                            product_id=document["product_id"],
                                            source_connection_id=source_connection_id,
                                            policy_revision=document["policy_revision"],
                                            observed_at=document["produced_at"])
            elif document.get("native_kind") in ("github", "gitlab"):
                from .repository_deployments import repository_documents
                expected = repository_documents(
                    item["deployment"], item["status"], provider=item["provider"],
                    source_native_id=item["source_native_id"], tenant_id=tenant_id, project_id=project_id,
                    product_id=document["product_id"], source_connection_id=source_connection_id,
                    policy_revision=document["policy_revision"], observed_at=document["produced_at"],
                    source_repository_url=item["source_repository_url"], native_commit=item.get("commit"),
                )
            else:
                expected = native_documents(item, source_connection_id=source_connection_id,
                                            policy_revision=document["policy_revision"])
            if hashlib.sha256(raw).hexdigest() != document["native_sha256"] or document not in expected:
                raise ValueError("native deployment source differs from receipt projection")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ValueError("invalid retained deployment source") from error
    receipt = document["receipt"]
    payload = receipt["payload"] if receipt is not None else None
    digest = None
    if payload is not None:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if digest != receipt["sha256"]:
            raise ValueError("deployment receipt digest mismatch")
    revision = receipt["version_id"] if receipt else document["source_revision"]
    if document.get("predecessor_revision") == revision:
        raise ValueError("deployment correction cannot reference itself")
    gaps = []
    if payload is None:
        gaps.append("observed_receipt_missing")
    if payload is not None and payload["observed_at"] is None:
        gaps.append("observation_time_missing")
    if payload is not None and document.get("claimed_status") not in (None, payload["status"]):
        gaps.append("receipt_status_conflict")
    if payload is not None and document.get("claimed_artifact_digest") not in (None, payload.get("artifact_digest")):
        gaps.append("receipt_artifact_conflict")
    if payload is not None and payload.get("artifact_digest") is None:
        gaps.append("artifact_digest_missing")
    if document.get("classification") is None:
        gaps.append("classification_missing")
    if document.get("started_at") is None:
        gaps.append("start_time_missing")
    if document.get("finished_at") is None:
        gaps.append("finish_time_missing")
    if "native_sha256" in document:
        gaps.append("historical_membership_unknown")
    if document.get("native_kind") == "argocd":
        gaps.append("environment_unclassified")
        gaps.append("application_digest_unobserved")
        if document.get("gitops_revision") is None:
            gaps.append("gitops_revision_unverified")
    if document.get("native_kind") in ("github", "gitlab"):
        gaps.append("target_verification_missing")
        if payload is None:
            gaps.append("source_status_missing")
    for name in ("build_ref", "commit_ref"):
        if document.get(name) is None:
            gaps.append(name + "_missing")
    status = payload["status"] if payload else None
    record = {
        **envelope(document, "deployment_attempt",
                   f'{document["deployment_id"]}/{document["attempt_id"]}', revision),
        "mapping_version": "deployment-evidence/1",
        "deployment_id": document["deployment_id"], "attempt_id": document["attempt_id"],
        "source_revision": document["source_revision"],
        "started_at": document.get("started_at"), "finished_at": document.get("finished_at"),
        "observed_at": payload["observed_at"] if payload else None, "original_status": status,
        "outcome": (OUTCOMES.get(status.lower(), "unknown") if status and payload["observed_at"] and
                    "receipt_status_conflict" not in gaps else "unknown"),
        "service": document["service"], "environment": document["environment"],
        "actual_revision": document.get("actual_revision"),
        "native_sha256": document.get("native_sha256"),
        "classification": document.get("classification"),
        "artifact_digest": (payload.get("artifact_digest") if payload and
                            "receipt_artifact_conflict" not in gaps else None),
        "build_ref": document.get("build_ref"), "commit_ref": document.get("commit_ref"),
        "gitops_revision": document.get("gitops_revision"),
        "requested_image_tag": document.get("requested_image_tag"),
        "receipt_version_id": receipt["version_id"] if receipt else None,
        "receipt_sha256": digest, "observer": receipt["observer"] if receipt else None,
        "predecessor_revision": document.get("predecessor_revision"),
        "gaps": gaps,
        "source_document": document,
    }
    if document.get("native_kind") in ("github", "gitlab"):
        if payload and payload["observed_at"] and "receipt_status_conflict" not in gaps:
            record["outcome"] = {"in_progress": "running", "queued": "pending", "error": "failed"}.get(
                status.lower(), record["outcome"])
        record.update(
            observation_basis="source_reported" if payload else "source_unobserved",
            target_verified_outcome="unknown",
            native_status_id=document.get("native_status_id"), native_job_id=document.get("native_job_id"),
            source_commit=document.get("source_commit"),
            source_native_id=document.get("source_native_id"), source_repository_url=document.get("source_repository_url"),
            source_scope=document["source_native_id"],
        )
    record["lineage_ref"] = reference(record)
    return [record]
