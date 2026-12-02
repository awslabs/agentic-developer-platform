"""Publish isolated structural facts under the current Product ingestion grant."""

from __future__ import annotations

import hashlib
import logging
import time

from capability_plan import ProducerReceipt, hash_source
from isolated_runner import IsolatedParserRunner
from parser_manifest import ResourceLimits
from parser_transport import MAX_OUTPUT_BYTES
from parser_capability import Authorizer, FetchCapability, ParseCapability, PublishCapability
from product_structure import MAX_RECORDS, source_bundles, structure_records
from product_publication_pages import MAX_RECORDS as MAX_PAGED_RECORDS, publish
from product_parser_backend import ProductParserBackend
from scip_structure_wire import StructuralSCIPReader
from scip_indexer import _consolidate_languages, detect_languages
from scope import asset_storage_prefix, parse_scope_from_env
from source_snapshot import regular_source_snapshot

log = logging.getLogger(__name__)


class ProductJobAuthorizer(Authorizer):
    """Grant only local parsing of the source frozen by the active callback job."""

    def __init__(self, job, budget_seconds=600):
        self.asset = job["registry_asset_id"]
        self.attempt = job["ingestion_attempt_id"]
        self.invocation = self.attempt
        self.deadline = min(int(budget_seconds), 7200)
        self.expires = time.time() + self.deadline

    def _bind(self, asset_id, attempt_id):
        if (asset_id, attempt_id) != (self.asset, self.attempt):
            raise ValueError("Parser grant is not bound to this Product attempt")
        return dict(invocation_id=self.invocation, asset_id=asset_id, attempt_id=attempt_id)

    def issue_fetch(self, asset_id, attempt_id, **kwargs):
        return FetchCapability(**self._bind(asset_id, attempt_id),
                               approved_registries=["https://registry.npmjs.org"], expires_at=self.expires)

    def issue_parse(self, asset_id, attempt_id, *, source_dir="", output_dir="", allowed_languages=None):
        return ParseCapability(**self._bind(asset_id, attempt_id), source_dir=source_dir,
                               output_dir=output_dir, allowed_languages=allowed_languages or [], deadline_seconds=self.deadline,
                               output_bytes_max=MAX_OUTPUT_BYTES)

    def issue_publish(self, asset_id, attempt_id, **kwargs):
        return PublishCapability(**self._bind(asset_id, attempt_id),
                                 allowed_prefixes=[f"scip/{asset_id}/"], expires_at=self.expires,
                                 max_publish_bytes=MAX_OUTPUT_BYTES)


def produce_structure(
    *,
    snapshot,
    configuration_revision,
    producer_version,
    source_hash,
    dependencies,
    budget_seconds,
    checkpoint,
):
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
    backend = ProductParserBackend(timeout=min(int(budget_seconds), 7200))
    runner = IsolatedParserRunner(backend=backend, authorizer=ProductJobAuthorizer(job, budget_seconds))
    with regular_source_snapshot(snapshot) as (parser_source, omitted_links):
        if hash_source(parser_source) != source_hash:
            raise ValueError("Product parser source differs from admitted regular files")
        expected = set(_consolidate_languages([
            language for language in detect_languages(parser_source)
            if language in {"python", "typescript", "javascript"}
        ]))
        log.info("Product structure: parsing regular source files; omitted %d symlink aliases", len(omitted_links))
        parsed = runner.run(parser_source, job["source"], allowed_languages=["python", "typescript", "javascript"],
                            asset_id=job["registry_asset_id"], attempt_id=job["ingestion_attempt_id"],
                            resource_limits=ResourceLimits(deadline_seconds=min(int(budget_seconds), 7200),
                                                           output_bytes_max=MAX_OUTPUT_BYTES))
    try:
        if parsed.status != "complete" or not parsed.scip_files:
            raise ValueError("Isolated Product structural parsing unavailable: " + parsed.status)
        # Recompute expected families from the admitted source. An old parser's
        # overall status can incorrectly report complete after one indexer dies.
        manifest = parsed.output_manifest
        if (not expected or manifest is None or manifest.status != "complete"
                or len(manifest.languages) != len(expected)
                or {result.language for result in manifest.languages} != expected
                or set(parsed.scip_files) != expected
                or not all(result.success and result.scip_path for result in manifest.languages)):
            raise ValueError("Incomplete Product structural language coverage")
        indexes = [StructuralSCIPReader(path) for path in parsed.scip_files.values()]
        log.info("Product structure: parser complete; collecting source evidence")
        bundles, offsets = source_bundles(snapshot, indexes)
        if hash_source(snapshot) != source_hash:
            raise ValueError("Product source changed during structural parsing")
        asset = job["registry_asset_id"]
        attempt = job["ingestion_attempt_id"]
        prefix = f"{asset_storage_prefix(scope, 'content', asset)}/attempts/{attempt}/structure"
        bucket = settings.s3_bucket_name
        client = job_client.ObjectClient()
        artifacts, segments, base = [], [], 0
        for index, bundle in enumerate(bundles):
            key = (
                f"{prefix}/{source_hash}.bin"
                if len(bundles) == 1
                else f"{prefix}/{source_hash}/{index:04}.bin"
            )
            client.put_object(Bucket=bucket, Key=key, Body=bundle)
            head = client.head_object(Bucket=bucket, Key=key)
            if head.get("ContentLength") != len(bundle) or not head.get("VersionId"):
                raise ValueError("Structural artifact must have a verified object version")
            artifact = {
                "bucket": bucket,
                "object_key": key,
                "version_id": head["VersionId"],
                "sha256": hashlib.sha256(bundle).hexdigest(),
            }
            artifacts.append(artifact)
            segments.append((artifact, base, base + len(bundle)))
            base += len(bundle)
        log.info("Product structure: %d evidence objects uploaded; extracting records from %d files", len(artifacts), len(offsets))
        records = structure_records(
            indexes,
            offsets,
            tenant_id=scope.tenant_id,
            product_id=scope.product_id,
            asset_id=asset,
            source_revision=plan["source_revision"],
            artifact=segments,
            max_records=MAX_PAGED_RECORDS,
        )
        if not records:
            raise ValueError("No supported Product structural records")
        if omitted_links:
            for record in records:
                record["coverage"].update(status="partial", omitted_source_symlinks=len(omitted_links))
        log.info("Product structure: publishing %d records", len(records))
        header = {
            "source_revision": plan["source_revision"],
            "source_hash": source_hash,
            "binding_generation": plan["binding_generation"],
            "producer": "structure",
            "producer_version": producer_version,
            "configuration_revision": configuration_revision,
        }
        if len(artifacts) == 1 and len(records) <= MAX_RECORDS:
            publication = job_client.call(
                "understanding.admit", {**header, "artifacts": artifacts, "records": records}
            )["publication_id"]
        else:
            publication = publish(job_client.call, header, artifacts, records)
        log.info("Product structure: publication committed")
        artifact = artifacts[0]
        key = artifact["object_key"]
        return ProducerReceipt(
            artifact_ref=f"s3://{bucket}/{key}?versionId={artifact['version_id']}",
            publication_id=publication,
            analyzed_revision=plan["source_revision"],
            producer_version=producer_version,
            source_hash=source_hash,
            dependencies=dependencies,
            verify=lambda: all(
                client.head_object(Bucket=bucket, Key=ref["object_key"]).get("VersionId")
                == ref["version_id"]
                for ref in artifacts
            ),
        )
    finally:
        parsed.cleanup()
