"""Bounded page assembly over immutable evidence; commit only after every receipt."""

import hashlib
import json
import logging

log = logging.getLogger(__name__)

MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_PAGES = 512
MAX_RECORDS = 1_000_000
MAX_PUBLICATION_BYTES = 2 * 1024 * 1024 * 1024


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def record_pages(records):
    if not records or len(records) > MAX_RECORDS:
        raise ValueError("Structural publication exceeds record bounds")
    pages, selected, keys, size = [], [], set(), 2
    total = 0
    for record in records:
        raw = encode(record)
        refs = {
            (ref["bucket"], ref["object_key"], ref["version_id"], ref["sha256"])
            for ref in record["evidence_refs"]
        }
        if len(raw) + 2 > MAX_PAGE_BYTES or len(refs) > 4:
            raise ValueError("One structural record exceeds page bounds")
        if selected and (
            len(selected) == 2048 or size + len(raw) + 1 > MAX_PAGE_BYTES or len(keys | refs) > 4
        ):
            pages.append(selected)
            total += size
            selected, keys, size = [], set(), 2
        size += len(raw) + int(bool(selected))
        selected.append(record)
        keys.update(refs)
    pages.append(selected)
    total += size
    if len(pages) > MAX_PAGES or total > MAX_PUBLICATION_BYTES:
        raise ValueError("Structural publication exceeds page bounds")
    return pages


def publish(call, header, artifacts, records):
    pages = record_pages(records)
    manifest = []
    for page in pages:
        raw = encode(page)
        manifest.append(
            {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "record_count": len(page),
                "byte_count": len(raw),
            }
        )
    opened = call("understanding.begin", {**header, "artifacts": artifacts, "pages": manifest})
    publication = opened["publication_id"]
    if opened["state"] not in {"staging", "current"}:
        raise ValueError("Structural publication is no longer writable")
    for index, page in enumerate(pages):
        receipt = call(
            "understanding.page",
            {**header, "publication_id": publication, "page_index": index, "records": page},
        )
        if receipt != {"publication_id": publication, "page_index": index, "state": "admitted"}:
            raise ValueError("Structural page receipt differs")
        if index == 0 or (index + 1) % 16 == 0 or index + 1 == len(pages):
            log.info("Product structure: %d/%d publication pages admitted", index + 1, len(pages))
    receipt = call("understanding.commit", {**header, "publication_id": publication})
    if receipt != {"publication_id": publication, "state": "admitted"}:
        raise ValueError("Structural publication was not committed")
    return publication
