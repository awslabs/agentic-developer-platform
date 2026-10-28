"""Shared publication API keeps result ownership and retries separate from runs."""

from datetime import timedelta

import pytest
from l5_services.models import AssessmentResult, Publication, PublicationRetryReceipt, Run, Work
from sqlalchemy import select
from test_results import NOW, collect_result, results_scenario
from tests.migrations.conftest_postgres import pg_server as pg_server
from tests.migrations.conftest_postgres import pg_url as pg_url


@pytest.mark.usefixtures(results_scenario.__name__)
@pytest.mark.parametrize("results_scenario", ("orm", "gateway_sqlite", "gateway_postgres"), indirect=True)
async def test_publication_read_and_retry_are_scoped_without_new_run(request):
    scenario = request.getfixturevalue(results_scenario.__name__)
    await collect_result(
        scenario,
        "run-one",
        capability="threat_model",
        findings=[],
        manifest_ref={"artifact_id": "manifest-one", "version": "1", "sha256": "a" * 64, "media_type": "application/json", "bytes": 4},
    )
    async with scenario["sessions"]() as session:
        publication = (await session.scalars(select(Publication))).one()
        publication.state = "retry_wait"
        publication.next_due_at = NOW + timedelta(hours=1)
        await session.commit()
        publication_id = publication.publication_id
        result_id = publication.result_id
    await collect_result(
        scenario,
        "run-two",
        capability="threat_model",
        findings=[],
        manifest_ref={"artifact_id": "manifest-two", "version": "1", "sha256": "b" * 64, "media_type": "application/json", "bytes": 4},
    )
    async with scenario["sessions"]() as session:
        other = (await session.scalars(select(Publication).where(Publication.publication_id != publication_id))).one()
        other.state = "retry_wait"
        await session.commit()
        other_id = other.publication_id
    prefix = "/v1/products/product-one/projects/project-one/services/security"
    async with scenario["sessions"]() as session:
        runs_before = (await session.scalars(select(Run))).all()
        work_before = (await session.scalars(select(Work))).all()
        assert len((await session.scalars(select(AssessmentResult))).all()) == 2
    response = await scenario["client"].get(f"{prefix}/publications/{publication_id}")
    assert response.status_code == 200
    assert response.json()["result_id"] == result_id
    assert response.json()["state"] == "retry_wait"
    assert response.headers["etag"] == '"1"'
    retry = await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry",
        json={"reason": "Context delivery recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )
    assert retry.status_code == 202
    assert retry.json()["state"] == "pending"
    replay = await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry",
        json={"reason": "Context delivery recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )
    assert replay.status_code == 202 and replay.json() == retry.json()
    changed_body = await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry", json={"reason": "different recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )
    assert changed_body.status_code == 409
    assert changed_body.json()["detail"]["code"] == "idempotency_conflict"
    changed_target = await scenario["client"].post(
        f"{prefix}/publications/{other_id}/retry", json={"reason": "Context delivery recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )
    assert changed_target.status_code == 409
    assert changed_target.json()["detail"]["code"] == "idempotency_conflict"
    scenario["current"]["sources_allowed"] = False
    assert (await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry", json={"reason": "Context delivery recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )).status_code == 404
    scenario["current"]["sources_allowed"] = True
    assert (await scenario["client"].get(f"{prefix}/publications/{publication_id}")).headers["etag"] == '"2"'
    async with scenario["sessions"]() as session:
        publication = await session.get(Publication, ("tenant-one", publication_id))
        other = await session.get(Publication, ("tenant-one", other_id))
        assert publication.state == "pending" and publication.revision == 2
        assert publication.next_due_at.replace(tzinfo=NOW.tzinfo) == NOW
        assert other.state == "retry_wait"
        assert len((await session.scalars(select(Run))).all()) == len(runs_before)
        assert len((await session.scalars(select(Work))).all()) == len(work_before)
        assert len((await session.scalars(select(PublicationRetryReceipt))).all()) == 1
        run = await session.get(Run, ("tenant-one", "run-one"))
        run.admission = {**run.admission, "scope": {**run.admission["scope"], "visibility": "product_team"}}
        await session.commit()
    scenario["current"]["actor_id"] = "owner-other"
    other_actor_retry = await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry", json={"reason": "other actor recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )
    assert other_actor_retry.status_code == 202
    assert other_actor_retry.json()["state"] == "pending"
    assert (await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry", json={"reason": "other actor recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )).json() == other_actor_retry.json()
    scenario["current"]["actor_id"] = "owner-one"
    async with scenario["sessions"]() as session:
        receipts = (await session.scalars(select(PublicationRetryReceipt))).all()
        assert len(receipts) == 2
        assert {item.actor_id for item in receipts} == {"owner-one", "owner-other"}
        assert len({item.request_hash for item in receipts}) == 2
        assert {item.publication_id for item in receipts} == {publication_id}
        assert len((await session.scalars(select(Run))).all()) == len(runs_before)
        assert len((await session.scalars(select(Work))).all()) == len(work_before)
        publication = await session.get(Publication, ("tenant-one", publication_id))
        publication.state = "unavailable"
        publication.revision += 1
        await session.commit()
    retained = await scenario["client"].post(
        f"{prefix}/publications/{publication_id}/retry", json={"reason": "Context delivery recovery"},
        headers={"Idempotency-Key": "retry-context-key-0001"},
    )
    assert retained.status_code == 202 and retained.json() == retry.json()
    assert (await scenario["client"].get(f"{prefix}/publications/{publication_id}")).json()["state"] == "unavailable"
    async with scenario["sessions"]() as session:
        assert len((await session.scalars(select(PublicationRetryReceipt))).all()) == 2
        assert len((await session.scalars(select(Run))).all()) == len(runs_before)
        assert len((await session.scalars(select(Work))).all()) == len(work_before)
    foreign = "/v1/products/product-other/projects/project-one/services/security"
    assert (await scenario["client"].get(f"{foreign}/publications/{publication_id}")).status_code == 404
    assert (
        await scenario["client"].post(
            f"{foreign}/publications/{publication_id}/retry", json={"reason": "wrong scope"}, headers={"Idempotency-Key": "retry-context-key-0002"}
        )
    ).status_code == 404
