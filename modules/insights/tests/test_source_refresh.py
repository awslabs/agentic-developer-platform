"""SCN-01: independently counted source slot admission and daily compatibility."""

import io
import hashlib
import json
import pathlib
import sys
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from urllib.error import HTTPError, URLError

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "worker"))
from source_refresh import source_router
from insights.scripts.publish_ci_evidence import REQUIRED_SOURCE_SCENARIOS, source_scenarios_pass
from test_catalog_contract import CommittedAdmissions, FixtureAuthority, MemoryStorage


class SourceRefreshTest(unittest.TestCase):
    def setUp(self):
        self.storage = MemoryStorage()
        self.sink = CommittedAdmissions(self.storage)
        self.authority = FixtureAuthority()
        original_get = self.authority.get

        def get(path, token):
            response = original_get(path, token)
            if "/collection-jobs/" in path:
                response["backfill"] = {"complete": True}
                response["publication_required"] = False
                response["job_id"] = path.rsplit("/", 1)[-1]
                response["created_at"] = (self.now - timedelta(minutes=3)).isoformat()
            return response

        self.authority.get = get
        self.now = datetime(2026, 11, 20, 12, 1, tzinfo=UTC)
        self.enabled = False
        self.interval = 600
        self.requests = []
        self.selection = {"tenant_id": "tenant-a", "project_id": "project-a",
                          "product_id": "product-a", "generation": "selection-1",
                          "feeds": [{"source_id": "source-a", "feed": "commits", "grant_id": "grant-a"}]}

        def admit(request, timeout):
            self.requests.append(request)
            job_id = "job-" + str(len(self.requests))
            self.authority.jobs[job_id] = "running"
            return io.BytesIO(json.dumps({"job_id": job_id}).encode())

        self.admit = admit
        self.mount()

    def mount(self):
        app = FastAPI()
        app.include_router(source_router(self.authority, self.sink,
            enabled=lambda: self.enabled, interval_seconds=lambda: self.interval,
            selection=lambda: self.selection, clock=lambda: self.now, opener=self.admit))
        self.client = TestClient(app)

    def tick(self):
        return self.client.post("/internal/v2/sources/slots/tick",
                                headers={"Authorization": "Bearer fixture-token"})

    def test_slots_and_off(self):
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.storage.objects, {})
        self.enabled = True
        first = self.tick()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["feeds"][0]["state"], "started")
        self.assertEqual(self.tick().json(), first.json())
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(json.loads(request.data), {"grant_ids": ["grant-a"],
            "cutoff": (self.now - timedelta(minutes=20)).isoformat(),
            "page_size": 100, "page_limit": 5, "source_refresh": True})
        self.assertEqual(request.get_header("If-profile-revision"), "1")
        self.assertTrue(request.get_header("Idempotency-key"))

        self.now += timedelta(minutes=10)
        overlap = self.tick().json()["feeds"][0]
        self.assertEqual((overlap["state"], overlap["reason"]), ("missed", "overlap"))
        self.assertEqual(len(self.requests), 1)
        self.authority.jobs["job-1"] = "succeeded"
        self.now += timedelta(minutes=10)
        later = self.tick()
        self.assertEqual(later.status_code, 200, later.text)
        self.assertEqual(later.json()["feeds"][0]["state"], "started")
        self.assertEqual(len(self.requests), 2)
        ledgers = [key for _, key in self.storage.objects if key.startswith("sources/v2/slots/")
                   and key.endswith(".json") and not key.endswith(("active.json", "freshness.json"))]
        self.assertEqual(len(ledgers), 3)
        self.assertFalse(any(key.startswith("datasets/v2/slots/") for _, key in self.storage.objects))

    def test_invalid_interval_and_denied_scope(self):
        self.enabled = True
        for interval in (299, 901, "broken"):
            self.interval = interval
            self.assertEqual(self.tick().status_code, 422)
        self.interval = 600
        self.selection["tenant_id"] = "other-tenant"
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(self.storage.objects, {})

    def test_ci_requires_all_source_scenarios(self):
        selected = list(REQUIRED_SOURCE_SCENARIOS.values())
        outcomes = {test_id: "passed" for test_id in selected}
        self.assertTrue(source_scenarios_pass(selected, outcomes))
        for test_id in selected:
            self.assertFalse(source_scenarios_pass([case for case in selected if case != test_id], outcomes))
            self.assertFalse(source_scenarios_pass(selected, {**outcomes, test_id: "skipped"}))

    def test_backfill_continuation(self):
        self.enabled = True
        first = self.tick()
        self.assertEqual(first.status_code, 200, first.text)
        cutoff = json.loads(self.requests[0].data)["cutoff"]
        cursor = '{"kind":"pipeline_detail","page":6}'
        self.authority.jobs["job-1"] = "succeeded"
        original_get = self.authority.get

        def get(path, token):
            result = original_get(path, token)
            if path.endswith("/collection-jobs/job-1"):
                result["backfill"] = {"complete": False, "next_cursor": cursor,
                                      "cutoff": cutoff.replace("+00:00", "Z")}
            return result

        self.authority.get = get
        self.now += timedelta(minutes=10)
        resumed = self.tick()
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["feeds"][0]["state"], "started")
        self.assertEqual(json.loads(self.requests[1].data)["cutoff"], cutoff)
        self.assertEqual(json.loads(self.requests[1].data)["continuation_cursor"], cursor)
        self.assertNotEqual(self.requests[0].get_header("Idempotency-key"),
                            self.requests[1].get_header("Idempotency-key"))
        self.assertEqual(self.tick().json(), resumed.json())
        self.assertEqual(len(self.requests), 2)
        self.authority.jobs["job-2"] = "succeeded"
        self.now += timedelta(minutes=10)
        complete = self.tick()
        self.assertEqual(complete.status_code, 200, complete.text)
        self.assertEqual(len(self.requests), 3)
        self.assertNotIn("continuation_cursor", json.loads(self.requests[2].data))
        self.assertNotEqual(json.loads(self.requests[2].data)["cutoff"], cutoff)

    def test_recovery(self):
        self.enabled = True
        receipts = {}

        def admit(request, timeout):
            self.requests.append(request)
            key = request.get_header("Idempotency-key")
            if key not in receipts:
                receipts[key] = "job-" + str(len(receipts) + 1)
                self.authority.jobs[receipts[key]] = "running"
                if len(receipts) == 1:
                    raise URLError("committed admission response lost")
            return io.BytesIO(json.dumps({"job_id": receipts[key]}).encode())

        self.admit = admit
        self.mount()
        self.assertEqual(self.tick().json()["feeds"][0]["state"], "deferred")
        original = self.requests[0]
        request_hash = hashlib.sha256(original.data).hexdigest()
        original_key = original.get_header("Idempotency-key")
        ledgers = [json.loads(content) for (_, key), content in self.storage.objects.items()
                   if key.startswith("sources/v2/slots/") and key.endswith(".json")
                   and not key.endswith(("active.json", "retry.json", "freshness.json"))]
        self.assertEqual(len(ledgers), 1)
        self.assertEqual(ledgers[0]["state"], "submitting")
        self.assertEqual(ledgers[0]["idempotency_key"], original_key)

        original_grant = self.authority.grant

        def grant(token, actor, tenant, project, product, source):
            if source == "source-b":
                return (tenant, project, product) == ("tenant-a", "project-a", "product-a")
            return original_grant(token, actor, tenant, project, product, source)

        self.authority.grant = grant
        self.authority.allowed = False
        self.selection["feeds"].append({"source_id": "source-b", "feed": "issues", "grant_id": "grant-b"})
        self.mount()
        revoked = self.tick()
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual([(feed["source_id"], feed["state"]) for feed in revoked.json()["feeds"]],
                         [("source-a", "skipped"), ("source-b", "started")])
        self.assertEqual(len(receipts), 2)
        self.authority.allowed = True
        profile = self.authority.get

        def updated_profile(path, token):
            result = profile(path, token)
            if "/collection-jobs/" not in path:
                result["revision"] = 2
            return result

        self.authority.get = updated_profile
        self.now += timedelta(seconds=1)
        recovered = self.tick()
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["feeds"][0]["job_id"], "job-1")
        self.assertEqual(len(receipts), 2)
        self.assertEqual(len(self.requests), 3)
        replay = self.requests[2]
        self.assertEqual(hashlib.sha256(replay.data).hexdigest(), request_hash)
        self.assertEqual(replay.get_header("Idempotency-key"), original_key)
        self.assertEqual(replay.get_header("If-profile-revision"), "1")
        stored = [json.loads(content) for (_, key), content in self.storage.objects.items()
                  if key.startswith("sources/v2/slots/") and key.endswith(".json")
                  and not key.endswith(("active.json", "retry.json", "freshness.json"))]
        first = next(item for item in stored if item.get("idempotency_key") == original_key)
        self.assertEqual((first["state"], first["job_id"], first["native_request"]),
                         ("started", "job-1", ledgers[0]["native_request"]))
        self.assertGreaterEqual(self.authority.calls.count(
            ("tenant-a", "project-a", "product-a", "source-a")), 6)

    def test_retry_and_freshness(self):
        self.enabled = True
        initial = self.now
        failures = [HTTPError("fixture", 429, "limited", {"Retry-After": "120"}, None),
                    HTTPError("fixture", 503, "unavailable",
                              {"Retry-After": format_datetime(initial + timedelta(seconds=300), usegmt=True)}, None)]
        admitted = self.admit

        def admit(request, timeout):
            self.requests.append(request)
            if failures:
                raise failures.pop(0)
            self.requests.pop()
            return admitted(request, timeout)

        self.admit = admit
        self.mount()
        first = self.tick().json()["feeds"][0]
        self.assertEqual((first["state"], first["reason"], first["attempts"]),
                         ("deferred", "rate_limited", 1))
        self.assertEqual(datetime.fromisoformat(first["next_due"]), initial + timedelta(seconds=120))
        self.now += timedelta(seconds=119)
        self.mount()
        self.assertEqual(self.tick().json()["feeds"][0], first)
        self.assertEqual(len(self.requests), 1)
        self.now += timedelta(seconds=1)
        second = self.tick().json()["feeds"][0]
        self.assertEqual((second["state"], second["attempts"]), ("deferred", 2))
        self.assertEqual(datetime.fromisoformat(second["next_due"]), self.now + timedelta(seconds=180))
        self.assertEqual([request.data for request in self.requests], [self.requests[0].data] * 2)
        self.assertEqual(len({request.get_header("Idempotency-key") for request in self.requests}), 1)
        self.now += timedelta(seconds=180)
        started = self.tick().json()["feeds"][0]
        self.assertEqual(started["state"], "started")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(started["backlog"], 1)
        self.assertIsNone(started["source_watermark"])

        self.authority.jobs["job-3"] = "succeeded"
        get = self.authority.get

        def pending(path, token):
            result = get(path, token)
            if path.endswith("/collection-jobs/job-3"):
                result["created_at"] = initial.isoformat()
                result["publication_required"] = True
            return result

        self.authority.get = pending
        self.now += timedelta(minutes=10)
        waiting = self.tick().json()["feeds"][0]
        self.assertEqual((waiting["state"], waiting["reason"], waiting["backlog"], waiting["handoff"]),
                         ("deferred", "publication_pending", 1, "pending"))
        self.assertEqual(waiting["job_id"], "job-3")
        self.assertEqual(len(self.requests), 3)
        self.assertIsNone(waiting["source_watermark"])
        self.mount()
        self.now += timedelta(minutes=10)
        self.assertEqual(self.tick().json()["feeds"][0]["reason"], "publication_pending")
        self.assertEqual(len(self.requests), 3)

        def published(path, token):
            result = pending(path, token)
            if path.endswith("/collection-jobs/job-3"):
                result["published_version"] = "c" * 64
            return result

        self.authority.get = published
        self.now += timedelta(minutes=10)
        handed_off = self.tick().json()["feeds"][0]
        self.assertEqual((handed_off["state"], handed_off["freshness_seconds"]),
                         ("started", int((self.now - initial).total_seconds())))
        self.assertEqual(handed_off["source_watermark"], initial.isoformat())
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(json.loads(next(content for (_, key), content in self.storage.objects.items()
                                         if key.endswith("freshness.json")))["published_version"], "c" * 64)
        self.authority.jobs["job-4"] = "succeeded"
        complete = self.tick().json()["feeds"][0]
        self.assertEqual((complete["handoff"], complete["backfill_complete"], complete["backlog"]),
                         ("complete", True, 0))
        self.assertEqual(complete["freshness_seconds"], 3 * 60)

    def test_long_backfill_keeps_next_window_contiguous(self):
        self.enabled = True
        initial = self.now
        self.assertEqual(self.tick().status_code, 200)
        self.authority.jobs["job-1"] = "succeeded"
        original_get = self.authority.get

        def get(path, token):
            result = original_get(path, token)
            if path.endswith("/collection-jobs/job-1"):
                result["backfill"] = {"complete": True, "window_end": initial.isoformat()}
            return result

        self.authority.get = get
        self.now += timedelta(hours=1)
        result = self.tick()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["feeds"][0]["source_watermark"], initial.isoformat())
        self.assertEqual(datetime.fromisoformat(json.loads(self.requests[1].data)["cutoff"]),
                         initial - timedelta(minutes=20))

    def test_readback_failure_isolated_and_durable(self):
        for failure in (URLError("offline"), HTTPError("fixture", 503, "unavailable", {}, None),
                        HTTPError("fixture", 403, "denied", {}, None), ValueError("bad schema")):
            with self.subTest(failure=type(failure).__name__, status=getattr(failure, "code", None)):
                self.setUp()
                self.enabled = True
                self.authority.grant = lambda *args: True
                self.selection["feeds"].append({"source_id": "source-b", "feed": "issues", "grant_id": "grant-b"})
                original_get = self.authority.get
                reads = []

                def get(path, token):
                    if path.endswith("/collection-jobs/job-1"):
                        reads.append(path)
                        if isinstance(failure, ValueError):
                            return {"state": "succeeded", "product_id": "product-a", "project_id": "project-a",
                                    "backfill": {"complete": "not-a-boolean"}}
                        raise failure
                    return original_get(path, token)

                self.authority.get = get
                result = self.tick()
                self.assertEqual(result.status_code, 200, result.text)
                broken, healthy = result.json()["feeds"]
                transient = not isinstance(failure, ValueError) and getattr(failure, "code", None) != 403
                self.assertEqual(broken["state"], "deferred" if transient else "skipped")
                self.assertEqual(healthy["state"], "started")
                self.assertEqual(len(self.requests), 2)
                self.mount()
                self.assertEqual(self.tick().json()["feeds"][0]["state"], broken["state"])
                self.assertEqual(len(reads), 1)
                if transient:
                    self.now = datetime.fromisoformat(broken["next_due"])
                    retried = self.tick().json()["feeds"][0]
                    self.assertEqual(retried["attempts"], 2)
                    self.assertEqual(len(reads), 2)
                    self.authority.get = original_get
                    self.now = datetime.fromisoformat(retried["next_due"])
                    self.assertEqual(self.tick().json()["feeds"][0]["state"], "started")
                self.assertEqual(len(self.requests), 2)
                ledgers = [json.loads(content) for (_, key), content in self.storage.objects.items()
                           if key.endswith("retry.json")]
                self.assertEqual(ledgers[0]["state"], "recovered" if transient else "stopped")

    def test_restart_after_retry_deadline_makes_no_request(self):
        self.enabled = True

        def unavailable(request, timeout):
            self.requests.append(request)
            raise URLError("offline")

        self.admit = unavailable
        self.mount()
        self.assertEqual(self.tick().json()["feeds"][0]["state"], "deferred")
        original = next(content for (_, key), content in self.storage.objects.items()
                        if key.endswith(".json") and b'"native_request"' in content)
        self.now += timedelta(hours=1)
        self.mount()
        expired = self.tick().json()["feeds"][0]
        self.assertEqual((expired["state"], expired["reason"]), ("skipped", "deadline"))
        self.assertEqual(len(self.requests), 1)
        self.assertIn(original, self.storage.objects.values())
        self.now += timedelta(hours=1)
        self.assertEqual(self.tick().json()["feeds"][0]["reason"], "deadline")
        self.assertEqual(len(self.requests), 1)

    def test_retry_limit_deadline_and_denied_feed_isolation(self):
        self.enabled = True
        grant = self.authority.grant

        def allowed(token, actor, tenant, project, product, source):
            return source == "source-b" or grant(token, actor, tenant, project, product, source)

        self.authority.grant = allowed
        self.selection["feeds"].append({"source_id": "source-b", "feed": "issues", "grant_id": "grant-b"})
        attempts = {"grant-a": 0, "grant-b": 0}

        def admit(request, timeout):
            grant_id = json.loads(request.data)["grant_ids"][0]
            attempts[grant_id] += 1
            if grant_id == "grant-a":
                raise HTTPError("fixture", 403, "denied", {}, None)
            raise HTTPError("fixture", 503, "unavailable", {}, None)

        self.admit = admit
        self.mount()
        first = self.tick().json()["feeds"]
        self.assertEqual([(feed["state"], feed.get("reason")) for feed in first],
                         [("stopped", "revoked"), ("deferred", "unavailable")])
        for attempt in range(2, 7):
            due = datetime.fromisoformat(self.tick().json()["feeds"][1]["next_due"])
            self.now = due
            result = self.tick().json()["feeds"][1]
            self.assertEqual(result["attempts"], attempt)
        self.assertEqual((result["state"], result["reason"]), ("skipped", "retry_exhausted"))
        self.now += timedelta(minutes=10)
        self.assertEqual(self.tick().json()["feeds"][1]["reason"], "retry_exhausted")
        self.assertEqual(attempts, {"grant-a": 1, "grant-b": 6})

        self.selection["generation"] = "deadline-scope"
        attempts["grant-b"] = 0

        def too_late(request, timeout):
            grant_id = json.loads(request.data)["grant_ids"][0]
            attempts[grant_id] += 1
            raise HTTPError("fixture", 429, "limited", {"Retry-After": "3600"}, None)

        self.admit = too_late
        self.mount()
        self.assertEqual(self.tick().json()["feeds"][1]["reason"], "deadline")
        self.assertEqual(attempts["grant-b"], 1)
