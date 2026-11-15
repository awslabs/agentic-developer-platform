"""Publish a retained, independently validated candidate under new Product authority.

This reader never grants live authority to the failed Task. The Product service
must claim a separate, bounded operation before calling publish, and must check
its current owner, source policy and operation lease in every reauthorization.
Neither an unknown old write nor an unknown new write may be replayed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from types import SimpleNamespace

import rfc8785

from src.agentauth.task_completion_service import completion_policy, required_acceptance
from src.agentauth.task_publication_recovery import _basis, _read, publication_closure
from src.agentauth.task_repository_policy import TaskValidationCheck
from src.agentauth.task_repository_publication import TaskChangeManifest, observe_task_change, publish_task_change, task_publication_branch
from src.agentauth.task_repository_scope import selected
from src.agentauth.task_turns import TaskTurnStore
from src.agentauth.task_validation_evidence import TaskValidationEvidence
from src.agentauth.task_validation_selection import latest_validation_results
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError
from src.tasks.task_commands import TaskCommands

PLAN = "task-retained-publication-plan/v1"
RECEIPT = "task-retained-publication-completion/v1"


def require(value, message):
    if not value:
        raise TaskStoreError(message)


def prepare(repository, *, artifacts, task_id, tenant, principal, product_id, project_id, audit_snapshot, validation_table=None):
    """Read and seal original evidence; performs no Task, validation or provider IO writes.

    The caller authorizes the current Product owner independently, both before
    this read and when admitting the separate publication operation. An expired
    Task grant is used only as immutable historical evidence.
    """
    validation_table = os.environ.get("ADP_VALIDATION_TABLE", "") if validation_table is None else validation_table
    require(bool(validation_table), "Publication continuation requires the native validation inventory")
    context = _read(repository, task_id, validation_table)
    task, grant, operations, validation, _events, _artifact = context
    basis = _basis(*context)
    require(
        task["scope"] == {"tenant": tenant, "canonical_principal": principal}
        and principal.startswith("human:")
        and task.get("product_id") == product_id
        and task.get("project_id") == project_id,
        "Publication continuation Product ownership differs",
    )
    audit = publication_closure(repository=repository, task=task, grant=grant, operations=operations, validation=validation, tool=basis["tool"])
    require(audit is not None and audit.get("snapshot") == audit_snapshot, "Exact stopped-publication audit is required")
    require(completion_policy(repository, task) == "validated-change", "Original validated-change policy is required")
    commands = TaskCommands(repository).commands(task_id)
    require(not any(row.get("kind") == "input" for row in commands), "Amended Task requirements cannot reuse original acceptance evidence")
    frozen = grant["repository_binding"]
    binding = frozen["binding"]
    requirements = required_acceptance(binding, task["input_payload"]["acceptance_criteria"])
    intent = basis["publication"]["binding"]
    record = artifacts.load_artifact(artifact_id=intent["artifact_id"])
    require(
        record is not None
        and record.task_id == task_id
        and record.tenant_id == tenant
        and record.owner_principal_id == principal
        and record.version == 1
        and record.content_type == "application/json"
        and record.content_sha256 == intent["artifact_digest"],
        "Retained publication artifact ownership differs",
    )
    raw = artifacts.read_artifact(record=record)
    require(len(raw) <= 262144 and hashlib.sha256(raw).hexdigest() == intent["artifact_digest"], "Retained manifest bytes differ")
    manifest = TaskChangeManifest.model_validate(json.loads(raw))
    changes = manifest.file_changes()
    require(
        manifest.local_head == intent["commit"]
        and all(getattr(manifest, key) == binding[key] for key in ("provider", "repository", "repository_id", "source_revision"))
        and (not binding.get("path_prefixes") or all(selected(change.path, binding["path_prefixes"]) for change in changes)),
        "Retained candidate differs from the original frozen source scope",
    )
    require(
        isinstance(intent["title"], str)
        and 0 < len(intent["title"].strip()) <= 255
        and isinstance(intent["body"], str)
        and len(intent["body"].encode()) <= 16384,
        "Retained publication description exceeds bound",
    )
    identity = SimpleNamespace(**basis["identity"])
    turns = TaskTurnStore(repository).list_turns(task_id)
    # verify_row is the existing pure cryptographic/native receipt reader. Its
    # live-authority entrypoints are deliberately not called for this old Task.
    reader = TaskValidationEvidence(repository, artifacts=artifacts, authorize=None)
    entries = []
    jobs = [row for row in validation if row.get("arrived_at", "").startswith("VALIDATION#")]
    for row in operations:
        if row.get("tool") != "validation.run":
            continue
        verified = reader.verify_row(row=row, identity=identity)
        if verified is None:
            continue
        result, artifact = verified
        require(any(job.get("result") == result for job in jobs), "Validation tool lacks its exact closed service result")
        if result["commit"] == manifest.local_head:
            require(result.get("tree") == manifest.tree, "Retained validation tree differs from candidate")
            require(result.get("sourceRevision") == manifest.source_revision, "Retained validation source differs")
            entries.append((row, result, artifact))
    latest = latest_validation_results(repository, identity=identity, entries=entries)
    evidence = []
    for raw_check in binding.get("validation_checks", []):
        check = TaskValidationCheck.model_validate(raw_check).model_dump()
        specification = hashlib.sha256(rfc8785.dumps(check)).hexdigest()
        matching = [entry for entry in latest if entry[1]["check"] == check["name"] and entry[1]["specificationDigest"] == specification]
        require(len(matching) == 1 and matching[0][1]["status"] == "passed", "Retained candidate lacks its latest passed configured check")
        row, result, artifact = matching[0]
        evidence.append(
            {
                "check": check["name"],
                "specification_digest": specification,
                "environment_digest": result["environmentDigest"],
                "archive_sha256": result["archiveSha256"],
                "artifact_id": artifact["artifact_id"],
                "artifact_sha256": artifact["content_sha256"],
                "tool_request_digest": row["request_digest"],
                "tool_sha256": payload_digest(row),
                "result_sha256": payload_digest(result),
                "commit": result["commit"],
                "tree": result["tree"],
            }
        )
    require(bool(evidence), "Retained publication requires configured independent checks")
    require(
        _read(repository, task_id, validation_table) == context
        and TaskTurnStore(repository).list_turns(task_id) == turns
        and TaskCommands(repository).commands(task_id) == commands,
        "Native candidate or validation inventory changed while preparing publication",
    )
    return {
        "schema": PLAN,
        "source_task_id": task_id,
        "identity": basis["identity"],
        "scope": task["scope"],
        "product_id": product_id,
        "project_id": project_id,
        "audit_snapshot": audit_snapshot,
        "native_basis_sha256": payload_digest(basis),
        "turns_sha256": payload_digest(turns),
        "frozen": frozen,
        "manifest": manifest.model_dump(),
        "manifest_artifact_id": intent["artifact_id"],
        "manifest_sha256": intent["artifact_digest"],
        "requirements": requirements,
        "validation_receipts": evidence,
        "title": intent["title"],
        "body": intent["body"],
    }


def _publication(plan, operation_id, publication):
    manifest = plan["manifest"]
    expected = {
        "schema_version": "1.0",
        "task_id": plan["source_task_id"],
        "provider": "github",
        "repository_id": manifest["repository_id"],
        "source_revision": manifest["source_revision"],
        "local_head": manifest["local_head"],
        "tree": manifest["tree"],
        "state": "open",
        "draft": False,
        "publication_operation_id": operation_id,
        "branch": task_publication_branch(plan["source_task_id"], operation_id),
    }
    require(
        isinstance(publication, dict)
        and all(type(publication.get(key)) is type(value) and publication.get(key) == value for key, value in expected.items())
        and type(publication.get("number")) is int
        and publication["number"] > 0
        and publication.get("url") == f"https://github.com/{manifest['repository']}/pull/{publication['number']}"
        and re.fullmatch(r"[a-f0-9]{40}", str(publication.get("provider_head", "")))
        and (not plan["frozen"]["binding"].get("path_prefixes") or re.fullmatch(r"[a-f0-9]{40}", str(publication.get("provider_tree", "")))),
        "Publication phase result differs from the retained validated candidate",
    )


def _receipt(plan, operation_id, publication):
    _publication(plan, operation_id, publication)
    return {
        "schema": RECEIPT,
        "operation_id": operation_id,
        "source_task_id": plan["source_task_id"],
        "status": "verified",
        "plan_sha256": payload_digest(plan),
        "audit_snapshot": plan["audit_snapshot"],
        "manifest_sha256": plan["manifest_sha256"],
        "validation_receipts_sha256": payload_digest(plan["validation_receipts"]),
        "requirements": plan["requirements"],
        "publication": publication,
        "task_state": "failed",
        "task_resumed": False,
        "validation_reexecuted": False,
    }


async def publish(*, db, tenant, operation_id, plan, reauthorize, provider_client=None):
    """Called exactly once after a durable Product operation claim; never a retry API."""
    require(plan.get("schema") == PLAN and plan["scope"]["tenant"] == tenant, "Publication plan tenant or schema differs")
    task_publication_branch(plan["source_task_id"], operation_id)
    await reauthorize()
    publication = await publish_task_change(
        db=db,
        tenant=tenant,
        task_id=plan["source_task_id"],
        frozen=plan["frozen"],
        manifest=plan["manifest"],
        title=plan["title"],
        body=plan["body"],
        reauthorize=reauthorize,
        provider_client=provider_client,
        publication_operation_id=operation_id,
    )
    receipt = _receipt(plan, operation_id, publication)
    await observe(
        db=db, tenant=tenant, operation_id=operation_id, plan=plan, receipt=receipt, reauthorize=reauthorize, provider_client=provider_client
    )
    return receipt


async def observe(*, db, tenant, operation_id, plan, receipt, reauthorize, provider_client=None):
    """Verify the separate phase receipt and current provider head without Task writes."""
    require(plan.get("schema") == PLAN and plan["scope"]["tenant"] == tenant, "Publication plan tenant or schema differs")
    require(isinstance(receipt, dict), "Publication phase completion is unavailable")
    published = receipt.get("publication")
    require(receipt == _receipt(plan, operation_id, published), "Publication phase completion differs from its admitted plan")
    fresh = await observe_task_change(
        db=db,
        tenant=tenant,
        task_id=plan["source_task_id"],
        frozen=plan["frozen"],
        receipt=published,
        reauthorize=reauthorize,
        provider_client=provider_client,
        publication_operation_id=operation_id,
    )
    require(fresh == published, "Publication phase provider state changed")
    await reauthorize()
    return completion_evidence(plan=plan, operation_id=operation_id, receipt=receipt)


async def recover(*, db, tenant, operation_id, recovery_operation_id, plan, reauthorize, pre_ref, provider_client=None):
    """Separate once-only ref recovery, invoked after its durable service claim."""
    from src.agentauth.task_repository_ref_recovery import recover_ref

    require(plan.get("schema") == PLAN and plan["scope"]["tenant"] == tenant, "Publication plan tenant or schema differs")
    publication = await recover_ref(
        db=db,
        tenant=tenant,
        task_id=plan["source_task_id"],
        frozen=plan["frozen"],
        manifest=plan["manifest"],
        title=plan["title"],
        body=plan["body"],
        reauthorize=reauthorize,
        provider_client=provider_client,
        publication_operation_id=operation_id,
        recovery_operation_id=recovery_operation_id,
        pre_ref=pre_ref,
    )
    receipt = _receipt(plan, operation_id, publication)
    await observe(
        db=db, tenant=tenant, operation_id=operation_id, plan=plan, receipt=receipt, reauthorize=reauthorize, provider_client=provider_client
    )
    return receipt


def completion_evidence(*, plan, operation_id, receipt):
    """Check persisted service evidence without provider IO or new authority.

    Callers must establish the confirmed operation's ownership and exact plan.
    This validates the receipt shape and candidate bindings; only observe()
    establishes fresh provider state before the service confirms an operation.
    """
    require(plan.get("schema") == PLAN and isinstance(receipt, dict), "Publication phase completion is unavailable")
    published = receipt.get("publication")
    require(receipt == _receipt(plan, operation_id, published), "Publication phase completion differs from its admitted plan")
    return {
        "frozen": plan["frozen"],
        "observed": {
            "task_id": plan["source_task_id"],
            "state": "failed",
            "publication_phase": "completed",
            "publication_operation_id": operation_id,
            "phase_completion_receipt": payload_digest(receipt),
            "validated_commit": published["provider_head"],
            "validated_local_commit": published["local_head"],
            "source_revision": published["source_revision"],
            "requirements": plan["requirements"],
            "publication_url": published["url"],
            "publication": {
                "provider": "github",
                "url": published["url"],
                "number": published["number"],
                "branch": published["branch"],
                "head_revision": published["provider_head"],
                "validation_status": "passed",
                "publication_operation_id": operation_id,
            },
        },
    }
