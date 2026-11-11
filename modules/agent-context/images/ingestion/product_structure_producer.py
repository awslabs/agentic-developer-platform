"""Publish isolated structural facts under the current Product ingestion grant."""

from __future__ import annotations

import hashlib
import os
import time
import uuid

from capability_plan import ProducerReceipt, hash_source
from isolated_runner import DockerBackend, IsolatedParserRunner
from parser_capability import Authorizer, FetchCapability, ParseCapability, PublishCapability
from product_structure import source_bundle, structure_records
from scip_ingester import decode_scip_file
from scope import asset_storage_prefix, parse_scope_from_env


class ProductJobAuthorizer(Authorizer):
    """Grant only local parsing of the source frozen by the active callback job."""

    def __init__(self, job):
        self.asset = job["registry_asset_id"]
        self.attempt = job["ingestion_attempt_id"]
        self.invocation = str(uuid.uuid4())
        self.expires = time.time() + 600

    def _bind(self, asset_id, attempt_id):
        if (asset_id, attempt_id) != (self.asset, self.attempt):
            raise ValueError("Parser grant is not bound to this Product attempt")
        return dict(invocation_id=self.invocation, asset_id=asset_id, attempt_id=attempt_id)

    def issue_fetch(self, asset_id, attempt_id, **kwargs):
        return FetchCapability(**self._bind(asset_id, attempt_id),
                               approved_registries=["https://registry.npmjs.org"], expires_at=self.expires)

    def issue_parse(self, asset_id, attempt_id, *, source_dir="", output_dir="", allowed_languages=None):
        return ParseCapability(**self._bind(asset_id, attempt_id), source_dir=source_dir,
                               output_dir=output_dir, allowed_languages=allowed_languages or [])

    def issue_publish(self, asset_id, attempt_id, **kwargs):
        return PublishCapability(**self._bind(asset_id, attempt_id),
                                 allowed_prefixes=[f"scip/{asset_id}/"], expires_at=self.expires)


def produce_structure(*, snapshot, configuration_revision, producer_version, source_hash,
                      dependencies, budget_seconds, checkpoint):
    import job_client
    from config import settings

    job = job_client.job()
    plan = job["context_plan"]
    scope = parse_scope_from_env()
    if (not scope.is_product or not scope.tenant_id
            or not job.get("callback_grant") or dependencies
            or hash_source(snapshot) != source_hash):
        raise ValueError("Product structural source is not the admitted snapshot")
    if budget_seconds <= 0:
        raise ValueError("Product structural budget exhausted")
    backend = DockerBackend(image=os.environ.get("PRODUCT_STRUCTURE_PARSER_IMAGE", ""),
                            timeout=min(int(budget_seconds), 600))
    runner = IsolatedParserRunner(backend=backend, authorizer=ProductJobAuthorizer(job))
    parsed = runner.run(snapshot, job["source"], allowed_languages=["python", "typescript", "javascript"],
                        asset_id=job["registry_asset_id"], attempt_id=job["ingestion_attempt_id"])
    try:
        if parsed.status != "complete" or not parsed.scip_files:
            raise ValueError("Isolated Product structural parsing unavailable: " + parsed.status)
        indexes = [decode_scip_file(path) for path in parsed.scip_files.values()]
        bundle, offsets = source_bundle(snapshot, indexes)
        if hash_source(snapshot) != source_hash:
            raise ValueError("Product source changed during structural parsing")
        asset = job["registry_asset_id"]
        attempt = job["ingestion_attempt_id"]
        key = f"{asset_storage_prefix(scope, 'content', asset)}/attempts/{attempt}/structure/{source_hash}.bin"
        bucket = settings.s3_bucket_name
        client = job_client.ObjectClient()
        client.put_object(Bucket=bucket, Key=key, Body=bundle)
        head = client.head_object(Bucket=bucket, Key=key)
        if head.get("ContentLength") != len(bundle) or not head.get("VersionId"):
            raise ValueError("Structural artifact must have a verified object version")
        artifact = {"bucket": bucket, "object_key": key, "version_id": head["VersionId"],
                    "sha256": hashlib.sha256(bundle).hexdigest()}
        records = structure_records(indexes, offsets, tenant_id=scope.tenant_id, product_id=scope.product_id,
                                    asset_id=asset, source_revision=plan["source_revision"], artifact=artifact)
        if not records:
            raise ValueError("No supported Product structural records")
        admitted = job_client.call("understanding.admit", {
            "source_revision": plan["source_revision"], "source_hash": source_hash,
            "binding_generation": plan["binding_generation"], "producer": "structure",
            "producer_version": producer_version, "configuration_revision": configuration_revision,
            "artifacts": [artifact], "records": records,
        })
        publication = admitted["publication_id"]
        return ProducerReceipt(
            artifact_ref=f"s3://{bucket}/{key}?versionId={artifact['version_id']}",
            publication_id=publication, analyzed_revision=plan["source_revision"],
            producer_version=producer_version, source_hash=source_hash, dependencies=dependencies,
            verify=lambda: client.head_object(Bucket=bucket, Key=key).get("VersionId") == artifact["version_id"],
        )
    finally:
        parsed.cleanup()
