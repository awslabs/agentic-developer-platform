"""Bounded recovery and publication of committed admission generations."""

import time
from concurrent.futures import ThreadPoolExecutor

from insights.datasets import catalog, publisher, story_trace


PAGE_SIZE = 100
# Repair advances its saved cursor across refreshes; leave time for new publications.
REPAIR_PAGE_SIZE = 10
REPAIR_PAGES = 1
MAX_SECONDS = 30


def refresh(sink, *, tenant_id, project_id, product_id, authorized, clock=time.monotonic):
    deadline = clock() + MAX_SECONDS

    def within_budget():
        if clock() >= deadline:
            raise publisher.CapacityError("dataset refresh exceeded time budget")

    storage, bucket = sink.client, sink.bucket
    base = publisher.prefix(sink, tenant_id, project_id, product_id)
    before, _ = publisher.document(storage, bucket, base + "published.json")
    recovered = publisher.reconcile(storage, bucket, sink, tenant_id=tenant_id, project_id=project_id,
                                    product_id=product_id, authorize=authorized)
    if recovered is not None and recovered != before:
        # Recovery has verified and published a generation. Do not spend this
        # request's remaining budget building a second generation as well.
        return recovered
    pointer, _ = publisher.document(storage, bucket, base + "published.json")
    previous = []
    if pointer:
        current_manifest = publisher.verified_manifest(
            storage, bucket, sink, tenant_id, project_id, product_id,
            pointer["dataset_version"])
        previous = [item["admission_id"] for item in current_manifest["inputs"]]
        if len(previous) > catalog.MAX_ADMISSIONS:
            raise publisher.CapacityError("dataset history exceeds admission limit")

    for _ in range(REPAIR_PAGES):
        within_budget()
        cursor = sink.repair_pending_admissions(tenant_id, project_id, product_id, limit=REPAIR_PAGE_SIZE)
        if cursor is None:
            break

    indexed = []
    cursor = None
    while True:
        within_budget()
        page, cursor = sink.list_committed_admissions(tenant_id, project_id, product_id,
                                                      cursor=cursor, limit=PAGE_SIZE)
        indexed.extend(page)
        if len(indexed) > catalog.MAX_ADMISSIONS or len(indexed) == catalog.MAX_ADMISSIONS and cursor:
            raise publisher.CapacityError("dataset exceeds admission limit")
        if not cursor:
            break

    additions = set(indexed) - set(previous)
    if not additions:
        if pointer and not authorized(current_manifest):
            raise PermissionError("current dataset authority required")
        return pointer or {"state": "empty"}
    def admission_order(admission_id):
        return (sink.upload_session(tenant_id, project_id, admission_id)[0]["expires_at"], admission_id)
    with ThreadPoolExecutor(max_workers=8) as executor:
        admissions = [admission_id for _, admission_id in sorted(executor.map(admission_order, set(previous) | additions))]
    if len(admissions) > catalog.MAX_ADMISSIONS:
        raise publisher.CapacityError("dataset history exceeds admission limit")
    if not authorized({"tenant_id": tenant_id, "project_id": project_id,
                       "product_id": product_id,
                       "inputs": [{"admission_id": admission_id} for admission_id in admissions]}):
        raise PermissionError("current dataset authority required")
    generation = pointer["generation"] + 1 if pointer else 1
    content, manifest = story_trace.build(storage, bucket, sink, tenant_id=tenant_id,
                                          project_id=project_id, product_id=product_id,
                                          admission_ids=admissions, generation=generation)
    within_budget()
    publisher.store_dataset(storage, bucket, sink, content=content, manifest=manifest)
    within_budget()
    return publisher.publish(storage, bucket, sink, manifest=manifest, authorize=authorized)
