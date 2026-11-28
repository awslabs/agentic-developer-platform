"""Execute selected Product Context contract producers on a shared repository snapshot."""

import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class ProducerReceipt:
    artifact_ref: str
    publication_id: str
    analyzed_revision: str
    producer_version: str
    source_hash: str
    verify: Callable[[], bool]
    dependencies: dict[str, str] | None = None


STAGES = {"structure": "scip_structural", "documentation": "deepwiki"}


def documentation_fingerprint():
    """Invalidate only guide reuse when the installed generator implementation changes."""
    digest = hashlib.sha256()
    for name in ("guide_sources.py", "guide_adapters.py", "wiki_store.py"):
        digest.update(name.encode() + b"\0" + Path(__file__).with_name(name).read_bytes())
    return digest.hexdigest()


def hash_source(snapshot: str) -> str:
    digest = hashlib.sha256()
    for root, directories, files in os.walk(snapshot, followlinks=False):
        directories[:] = sorted(name for name in directories if name != ".git" and not os.path.islink(os.path.join(root, name)))
        for name in sorted(files):
            path = os.path.join(root, name)
            if os.path.islink(path):
                continue
            relative = os.path.relpath(path, snapshot).replace(os.sep, "/")
            digest.update(relative.encode() + b"\0")
            with open(path, "rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            digest.update(b"\0")
    return digest.hexdigest()


def run_selected(snapshot: str, plan: dict, tracker, producers: dict | None = None, checkpoint_for=None):
    """Run contract adapters without silently claiming absent S2/S6 implementations."""
    if producers is None:
        from product_structure_producer import produce_structure

        producers = {"structure": produce_structure}
    configuration = plan["configuration"]
    selected = configuration["capabilities"]
    limits = configuration["limits"]
    deadline = time.monotonic() + min(int(limits["compute_seconds"]), 7200)
    source_hash = hash_source(snapshot)
    if checkpoint_for is None:
        import job_client

        checkpoint_for = (lambda **kwargs: job_client.call("catalog.checkpoint_stage", kwargs)) if job_client.enabled() else lambda **kwargs: None
    structure_publication = None
    for capability, stage in STAGES.items():
        if not (selected[capability] or capability == "structure" and selected["impact"]):
            continue
        version = configuration["engines"][capability]
        implementation = {"implementation_sha256": documentation_fingerprint()} if capability == "documentation" else {}
        dependencies = {"structure": structure_publication} if capability == "documentation" and structure_publication else {}
        try:
            checkpoint = checkpoint_for(
                stage=stage, producer=capability, producer_version=version,
                source_revision=plan["source_revision"], source_hash=source_hash,
                configuration_revision=plan["configuration_revision"],
                binding_generation=plan["binding_generation"],
                dependencies=dependencies, **implementation,
            )
        except Exception:
            with tracker.stage(stage) as current:
                current.fail("Product Context checkpoint unavailable")
            continue
        if checkpoint and checkpoint.get("publication_id") and checkpoint.get("artifacts"):
            tracker.reuse_verified(stage, checkpoint["publication_id"])
            if capability == "structure":
                structure_publication = checkpoint["publication_id"]
            continue
        with tracker.stage(stage) as current:
            producer = producers.get(capability)
            if producer is None:
                current.fail("Selected Product Context producer is not installed")
                continue
            if time.monotonic() >= deadline:
                current.fail("Product Context compute deadline exceeded")
                continue
            try:
                receipt = producer(
                    snapshot=snapshot,
                    configuration_revision=plan["configuration_revision"],
                    producer_version=version,
                    source_hash=source_hash,
                    dependencies=dependencies,
                    budget_seconds=max(0, deadline - time.monotonic()),
                    checkpoint=checkpoint,
                )
            except Exception:
                if capability != "documentation":
                    raise
                current.fail("Product documentation stage unavailable")
                continue
            if not isinstance(receipt, ProducerReceipt) or not receipt.publication_id or (
                receipt.analyzed_revision != plan["source_revision"]
                or receipt.producer_version != version
                or receipt.source_hash != source_hash
                or (receipt.dependencies or {}) != dependencies
            ):
                current.fail("Product Context producer returned incompatible work")
                continue
            current.set_artifact(receipt.artifact_ref)
            current.set_metrics({
                "source_revision": receipt.analyzed_revision,
                "producer_version": receipt.producer_version,
                "configuration_revision": plan["configuration_revision"],
                "publication_id": receipt.publication_id,
                "binding_generation": plan["binding_generation"],
                "source_hash": source_hash,
                **implementation,
                **({"structure_publication_id": dependencies["structure"]} if dependencies else {}),
            })
            if current.verify(receipt.verify) and capability == "structure":
                structure_publication = receipt.publication_id
