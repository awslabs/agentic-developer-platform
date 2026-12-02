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
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from botocore.credentials import Credentials

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "worker"))
from source_refresh import source_router
from continuous_runtime import ServiceGateway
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
                          "feeds": [{"source_id": "source-a", "feed": "pipeline.runs.v1", "grant_id": "grant-a"}]}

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

    def test_active_collection_retries_but_invalid_grants_stop(self):
        from continuous_runtime import PolicyCollectionJobs
        from insights.datasets.scheduler import NativeJobRejected
        from unittest.mock import Mock

        gateway = Mock()
        native = PolicyCollectionJobs(gateway, {}, {})
        for code in ("collection_already_active", "stale_source"):
            gateway.call.side_effect = HTTPError("https://gateway.example", 409, "Conflict", {},
                io.BytesIO(json.dumps({"detail": {"code": code}}).encode()))
            if code == "collection_already_active":
                with self.assertRaises(HTTPError) as raised:
                    native.admit(native_request={"body": {}}, idempotency_key="slot-a")
                self.assertEqual(raised.exception.code, 503)
            else:
                with self.assertRaises(NativeJobRejected) as raised:
                    native.admit(native_request={"body": {}}, idempotency_key="slot-a")
                self.assertEqual(raised.exception.reason, "invalid_grants")

    def test_mounted_continuous_tick_serializes_deployment_feed_and_recovers_cursor(self):
        self.enabled = True
        scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                 "cell_id": "cell-a", "generation": "1", "interval_seconds": 600,
                 "feeds": [{"source_id": "source-a", "grant_id": "source-a", "binding_generation": 2,
                            "feed": mode} for mode in ("repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1")]}
        policy_enabled = [True]
        original_get = self.authority.get

        def get(path, token):
            if path.endswith("/insights-policy"):
                return {"enabled": policy_enabled[0], "revision": int(scope["generation"])}
            return original_get(path, token)

        self.authority.get = get
        admissions = []
        backfills = {}
        published = {}

        def gateway_opener(request, timeout):
            self.assertEqual(timeout, 30)
            self.assertTrue(request.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256 "))
            path = urlsplit(request.full_url)
            if path.path.endswith("/insights-selections"):
                cursor = parse_qs(path.query).get("cursor", [None])[0]
                response = {"items": [scope] if cursor is None and scope["feeds"] else [],
                            "next_cursor": "next-product" if cursor is None and scope["feeds"] else None}
            elif path.path.endswith("/insights-admission"):
                body = json.loads(request.data)
                admissions.append((body, request.get_header("Idempotency-key")))
                job_id = "service-job-" + str(len(admissions))
                self.authority.jobs[job_id] = "running"
                response = {"job_id": job_id}
            else:
                job_id = path.path.split("/")[-2]
                response = {"job_id": job_id, "product_id": scope["product_id"], "project_id": scope["project_id"],
                            "state": self.authority.jobs[job_id], "created_at": (self.now - timedelta(minutes=3)).isoformat(),
                            "backfill": backfills.get(job_id, {"complete": True}), "publication_required": True, **published.get(job_id, {})}
            return io.BytesIO(json.dumps(response).encode())

        service = ServiceGateway("https://gateway.example", "us-east-1", opener=gateway_opener,
                                 credentials=Credentials("fixture-key", "fixture-secret"))
        app = FastAPI()
        app.include_router(source_router(self.authority, self.sink, enabled=lambda: self.enabled,
                                         interval_seconds=lambda: self.interval, selection=lambda: self.selection,
                                         clock=lambda: self.now, opener=self.admit, service_gateway=service))
        client = TestClient(app)
        path = "/internal/v2/sources/continuous/tick"
        self.enabled = False
        self.assertEqual(client.post(path, headers={"Authorization": "Bearer fixture-token"},
                                     json={"cell_id": "cell-a"}).status_code, 403)
        self.assertEqual(admissions, [])
        self.enabled = True
        self.assertEqual(client.post(path, json={"cell_id": "cell-a"}).status_code, 403)
        self.assertEqual(admissions, [])
        first = client.post(path, headers={"Authorization": "Bearer fixture-token"}, json={"cell_id": "cell-a"})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["next_cursor"], "next-product")
        self.assertEqual([item["state"] for item in first.json()["feeds"]], ["started", "started", "started"])
        self.assertEqual([body["mode"] for body, _ in admissions], ["repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1"])
        self.assertTrue(all(body["binding_generation"] == 2 and body["cell_id"] == "cell-a" for body, _ in admissions))
        self.assertEqual(len({key for _, key in admissions}), 3)
        self.assertEqual(len(admissions), 3)
        self.assertEqual(client.post(path, headers={"Authorization": "Bearer fixture-token"},
                                     json={"cell_id": "cell-a"}).status_code, 200)
        self.assertEqual(len(admissions), 3)
        next_page = client.post(path, headers={"Authorization": "Bearer fixture-token"},
                                json={"cell_id": "cell-a", "cursor": "next-product"})
        self.assertEqual(next_page.json(), {"feeds": [], "next_cursor": None})
        cursor = json.dumps({"kind": "deployment_status", "page": 2, "listing_page": 1,
                             "status_page": 2, "after_id": "91", "list_digest": "f" * 64,
                             "feed_mode": "repository.deployments.v1", "feed_generation": 2})
        backfills["service-job-3"] = {"complete": False, "next_cursor": cursor,
                                       "cutoff": admissions[2][0]["cutoff"]}
        self.authority.jobs["service-job-3"] = "succeeded"
        restarted = FastAPI()
        restarted.include_router(source_router(self.authority, self.sink, enabled=lambda: self.enabled,
            interval_seconds=lambda: self.interval, selection=lambda: self.selection,
            clock=lambda: self.now, opener=self.admit, service_gateway=service))
        client = TestClient(restarted)
        self.now += timedelta(minutes=1)
        resumed = client.post(path, headers={"Authorization": "Bearer fixture-token"}, json={"cell_id": "cell-a"})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(len(admissions), 3)
        self.assertEqual(resumed.json()["feeds"][2]["reason"], "publication_pending")
        published["service-job-3"] = {"published_version": "a" * 64}
        resumed = client.post(path, headers={"Authorization": "Bearer fixture-token"}, json={"cell_id": "cell-a"})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(admissions[3][0]["mode"], "repository.deployments.v1")
        self.assertEqual(admissions[3][0]["continuation_cursor"], cursor)
        self.assertEqual(len(admissions), 4)
        client.post(path, headers={"Authorization": "Bearer fixture-token"}, json={"cell_id": "cell-a"})
        self.assertEqual(len(admissions), 4)
        policy_enabled[0] = False
        revoked = client.post(path, headers={"Authorization": "Bearer fixture-token"}, json={"cell_id": "cell-a"})
        self.assertEqual(revoked.status_code, 403)
        self.assertEqual(len(admissions), 4)
        policy_enabled[0] = True
        scope["generation"] = "2"
        scope["feeds"] = []
        denied = client.post(path, headers={"Authorization": "Bearer fixture-token"}, json={"cell_id": "cell-a"})
        self.assertEqual(denied.json()["feeds"], [])
        self.assertEqual(len(admissions), 4)

    def test_continuations_resume_each_tick_and_completed_scans_wait_for_poll_interval(self):
        from insights.datasets.scheduler import DailyScheduler
        requests, states, continuations, admitted = [], {}, {}, {}
        allowed = [True]
        lose_response = [False]

        def admit(*, native_request, idempotency_key):
            requests.append((native_request, idempotency_key))
            if idempotency_key not in admitted:
                admitted[idempotency_key] = "scan-" + str(len(admitted) + 1)
                states[admitted[idempotency_key]] = "running"
            if lose_response[0]:
                lose_response[0] = False
                raise TimeoutError("response lost after admission")
            return admitted[idempotency_key]

        def resume(old):
            cursor = continuations.get(old["job_id"])
            if cursor is not None:
                return {**old["native_request"], "continuation_cursor": cursor}
            return None

        def scheduler():
            return DailyScheduler(self.storage, "bucket", self.sink,
                prepare_job=lambda **kwargs: {"cutoff": kwargs["cutoff"].isoformat(), "page_limit": 5},
                admit_job=admit, job_state=lambda job: states[job], authorized=lambda: allowed[0],
                enabled=lambda: True, clock=lambda: self.now, slot_seconds=600,
                resume_job=resume, continue_pending=True)

        def tick():
            return scheduler().tick(tenant_id="tenant-a", project_id="project-a", product_id="product-a",
                                    source_ids=["source-a"], grant_ids=["grant-a"], actor_id="collector")

        first = tick()
        states[first["job_id"]] = "succeeded"
        continuations[first["job_id"]] = "sealed-cursor-1"
        self.now += timedelta(minutes=1)
        lose_response[0] = True
        with self.assertRaises(TimeoutError):
            tick()
        # A restart reconciles the uncertain admission with the same key.
        second = tick()
        self.assertEqual(second["job_id"], "scan-2")
        self.assertEqual(requests[-1][1], requests[-2][1])
        self.assertEqual(len(admitted), 2)
        self.assertEqual(tick(), second)
        self.assertEqual(second["native_request"]["continuation_cursor"], "sealed-cursor-1")
        states[second["job_id"]] = "succeeded"
        continuations[second["job_id"]] = "sealed-cursor-2"
        self.now += timedelta(minutes=1)
        allowed[0] = False
        with self.assertRaises(PermissionError):
            tick()
        self.assertEqual(len(admitted), 2)
        allowed[0] = True
        third = tick()
        self.assertEqual(third["native_request"]["continuation_cursor"], "sealed-cursor-2")
        self.assertEqual(third["native_request"]["cutoff"], first["native_request"]["cutoff"])
        self.assertEqual(third["native_request"]["page_limit"], 5)
        states[third["job_id"]] = "succeeded"
        self.now = self.now.replace(minute=9)
        self.assertEqual(tick(), third)
        self.assertEqual(len(admitted), 3)
        self.now = self.now.replace(minute=10)
        fourth = tick()
        self.assertEqual(len(admitted), 4)
        self.assertNotIn("continuation_cursor", fourth["native_request"])

    def test_continuous_missed_slot_can_recover_when_authority_returns(self):
        from insights.datasets.scheduler import DailyScheduler
        allowed, admissions = [True], []
        def admitted(**request):
            admissions.append(request)
            return "recovered-job"
        def tick():
            return DailyScheduler(self.storage, "bucket", self.sink,
                prepare_job=lambda **_: {"page_limit": 5}, admit_job=admitted,
                job_state=lambda _: "running", authorized=lambda: allowed[0],
                enabled=lambda: True, clock=lambda: self.now, slot_seconds=600,
                resume_job=lambda _: None, continue_pending=True).tick(
                    tenant_id="tenant-a", project_id="project-a", product_id="product-a",
                    source_ids=["source-a"], grant_ids=["grant-a"], actor_id="collector")
        def revoke_after_claim(key):
            if key.endswith("active.json"):
                allowed[0] = False
        self.storage.after_put = revoke_after_claim
        self.assertEqual(tick()["reason"], "revoked")
        self.assertEqual(admissions, [])
        self.storage.after_put = None
        allowed[0] = True
        self.assertEqual(tick()["state"], "missed")
        self.now += timedelta(minutes=10)
        self.assertEqual(tick()["job_id"], "recovered-job")
        self.assertEqual(len(admissions), 1)

    def test_expired_service_publication_preserves_original_window(self):
        self.enabled = True
        scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                 "cell_id": "cell-a", "generation": "1", "interval_seconds": 600,
                 "feeds": [{"source_id": "source-a", "grant_id": "source-a", "binding_generation": 2,
                            "feed": "pipeline.runs.v1"}]}
        admissions, readbacks = [], {}

        def gateway_opener(request, timeout):
            self.assertTrue(request.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256 "))
            path = urlsplit(request.full_url).path
            if path.endswith("/insights-selections"):
                response = {"items": [scope], "next_cursor": None}
            elif path.endswith("/insights-admission"):
                admissions.append((json.loads(request.data), request.get_header("Idempotency-key")))
                job_id = "service-job-" + str(len(admissions))
                readbacks[job_id] = {"job_id": job_id, "product_id": "product-a", "project_id": "project-a",
                                     "state": "running", "created_at": self.now.isoformat()}
                response = {"job_id": job_id}
            else:
                response = readbacks[path.split("/")[-2]]
            return io.BytesIO(json.dumps(response).encode())

        service = ServiceGateway("https://gateway.example", "us-east-1", opener=gateway_opener,
                                 credentials=Credentials("fixture-key", "fixture-secret"))
        router = source_router(self.authority, self.sink, enabled=lambda: self.enabled,
                               interval_seconds=lambda: 600, selection=lambda: scope,
                               clock=lambda: self.now, opener=self.admit, service_gateway=service)
        self.assertEqual(router.run_service_tick("cell-a")["feeds"][0]["job_id"], "service-job-1")
        original = admissions[0][0]
        old_slots = {key: raw for key, raw in self.storage.objects.items()
                     if json.loads(raw).get("job_id") == "service-job-1"}
        readbacks["service-job-1"].update(
            state="expired", collection_state="succeeded", reason="collection_authority_expired",
            publication_required=True, publication_recovery={"expired": True, "expires_at": self.now.isoformat()},
            backfill={"complete": True, "cutoff": original["cutoff"], "window_end": self.now.isoformat()})
        self.now += timedelta(minutes=40)
        recovered = router.run_service_tick("cell-a")["feeds"][0]
        self.assertEqual((recovered["state"], recovered["job_id"]), ("started", "service-job-2"))
        self.assertIsNone(recovered["source_watermark"])
        self.assertEqual(admissions[1][0]["cutoff"], original["cutoff"])
        self.assertEqual(admissions[1][0]["mode"], original["mode"])
        self.assertNotIn("continuation_cursor", admissions[1][0])
        self.assertNotEqual(admissions[0][1], admissions[1][1])
        self.assertEqual(router.run_service_tick("cell-a")["feeds"][0]["job_id"], "service-job-2")
        self.assertEqual(len(admissions), 2)
        self.assertEqual({key: self.storage.objects[key] for key in old_slots}, old_slots)

        # Ordinary expired attempts without a completed collection keep their
        # existing fresh-slot behavior and do not require publication metadata.
        readbacks["service-job-2"].update(state="expired", collection_state="running",
                                         reason="collection_authority_expired")
        self.now += timedelta(minutes=40)
        self.assertEqual(router.run_service_tick("cell-a")["feeds"][0]["job_id"], "service-job-3")
        self.assertEqual(len(admissions), 3)
        self.assertNotEqual(admissions[2][0]["cutoff"], original["cutoff"])

    def test_ci_12_03_restart_resumes_previous_claim_without_deleting_state(self):
        self.enabled = True
        scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                 "cell_id": "cell-a", "generation": "1", "interval_seconds": 600,
                 "feeds": [{"source_id": "source-a", "grant_id": "source-a", "binding_generation": 2,
                            "feed": "pipeline.runs.v1"}]}
        admissions = []
        states = {}
        selected = [scope]

        def gateway_opener(request, timeout):
            self.assertEqual(timeout, 30)
            self.assertTrue(request.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256 "))
            path = urlsplit(request.full_url).path
            if path.endswith("/insights-selections"):
                response = {"items": selected, "next_cursor": None}
            elif path.endswith("/insights-admission"):
                admissions.append((json.loads(request.data), request.get_header("Idempotency-key")))
                job_id = "service-job-" + str(len(admissions))
                states[job_id] = "running"
                response = {"job_id": job_id}
            else:
                job_id = path.split("/")[-2]
                response = {"job_id": job_id, "product_id": "product-a", "project_id": "project-a",
                            "state": states[job_id], "created_at": (self.now - timedelta(minutes=3)).isoformat(),
                            "backfill": {"complete": True}, "publication_required": False}
            return io.BytesIO(json.dumps(response).encode())

        def controller():
            gateway = ServiceGateway("https://gateway.example", "us-east-1", opener=gateway_opener,
                                     credentials=Credentials("fixture-key", "fixture-secret"))
            return source_router(self.authority, self.sink, enabled=lambda: self.enabled,
                                 interval_seconds=lambda: 600, selection=lambda: scope,
                                 clock=lambda: self.now, opener=self.admit, service_gateway=gateway)

        def crash_on_claim(key):
            if key.endswith("active.json"):
                raise RuntimeError("controller stopped before admission")

        self.storage.after_put = crash_on_claim
        with self.assertRaisesRegex(RuntimeError, "controller stopped"):
            controller().run_service_tick("cell-a")
        self.storage.after_put = None
        self.assertEqual(admissions, [])
        slot_key = next(key for _, key in self.storage.objects if key.startswith("sources/v2/slots/")
                        and key.endswith(".json") and not key.endswith(("active.json", "retry.json", "freshness.json")))
        original = self.storage.get_object(Bucket=self.sink.bucket, Key=slot_key)["Body"].read()
        claimed = json.loads(original)
        self.assertEqual(claimed["state"], "claimed")
        self.enabled = False
        with self.assertRaises(HTTPException):
            controller().run_service_tick("cell-a")
        self.enabled = True
        selected.clear()
        self.assertEqual(controller().run_service_tick("cell-a")["feeds"], [])
        self.assertEqual(self.storage.get_object(Bucket=self.sink.bucket, Key=slot_key)["Body"].read(), original)
        selected.append(scope)
        self.now += timedelta(minutes=10)
        resumed = controller().run_service_tick("cell-a")["feeds"][0]
        self.assertEqual((resumed["state"], resumed["reason"]), ("missed", "overlap"))
        self.assertEqual(len(admissions), 1)
        self.assertEqual(admissions[0][0], claimed["native_request"]["body"])
        self.assertEqual(admissions[0][1], claimed["idempotency_key"])
        started = json.loads(self.storage.get_object(Bucket=self.sink.bucket, Key=slot_key)["Body"].read())
        self.assertEqual((started["state"], started["actor_id"]), ("started", "continuous:cell-a"))
        states["service-job-1"] = "succeeded"
        self.now += timedelta(minutes=10)
        self.assertEqual(controller().run_service_tick("cell-a")["feeds"][0]["state"], "started")
        self.assertEqual(len(admissions), 2)
        self.assertIn((self.sink.bucket, slot_key), self.storage.objects)

    def test_service_tick_renews_expired_verification_before_admission(self):
        self.enabled = True
        scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                 "cell_id": "cell-a", "generation": "1", "interval_seconds": 600, "feeds": [],
                 "renewals": [{"product_id": "product-a", "project_id": "project-a", "cell_id": "cell-a",
                               "binding_id": "source-a", "binding_generation": 2, "policy_revision": 1}]}
        requests = []
        outage = [True]

        def opener(request, timeout):
            path = urlsplit(request.full_url).path
            requests.append(path)
            if path.endswith("/insights-source-renewal"):
                self.assertEqual(json.loads(request.data), scope["renewals"][0])
                if outage[0]:
                    raise URLError("provider temporarily unavailable")
                scope["feeds"] = [{"source_id": "source-a", "grant_id": "source-a", "binding_generation": 2,
                                    "feed": "pipeline.runs.v1"}]
                scope.pop("renewals")
                result = {"status": "succeeded"}
            elif path.endswith("/insights-selections"):
                result = {"items": [scope], "next_cursor": None}
            elif path.endswith("/insights-admission"):
                result = {"job_id": "renewed-job"}
            else:
                result = {"product_id": "product-a", "project_id": "project-a", "state": "running",
                          "backfill": {"complete": True}, "publication_required": False,
                          "created_at": self.now.isoformat()}
            return io.BytesIO(json.dumps(result).encode())

        def controller():
            gateway = ServiceGateway("https://gateway.example", "us-east-1", opener=opener,
                                     credentials=Credentials("fixture-key", "fixture-secret"))
            return source_router(self.authority, self.sink, enabled=lambda: self.enabled,
                                 interval_seconds=lambda: 600, selection=lambda: scope,
                                 clock=lambda: self.now, opener=self.admit, service_gateway=gateway)

        deferred = controller().run_service_tick("cell-a")
        self.assertEqual(deferred["feeds"], [{"source_id": "source-a", "state": "deferred", "reason": "verification_unavailable"}])
        self.assertFalse(any(path.endswith("/insights-admission") for path in requests))
        outage[0] = False
        self.now += timedelta(minutes=1)
        resumed = controller().run_service_tick("cell-a")
        self.assertEqual(resumed["feeds"][0]["state"], "started")
        self.assertEqual(sum(path.endswith("/insights-admission") for path in requests), 1)
        controller().run_service_tick("cell-a")
        self.assertEqual(sum(path.endswith("/insights-source-renewal") for path in requests), 2)
        self.assertEqual(sum(path.endswith("/insights-admission") for path in requests), 1)

    def test_deployment_mode_cannot_enter_legacy_unpinned_slots(self):
        self.enabled = True
        self.selection["feeds"][0]["feed"] = "repository.deployments.v1"
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(self.requests, [])

    def test_invalid_interval_and_denied_scope(self):
        self.enabled = True
        for interval in (299, 901, "broken"):
            self.interval = interval
            self.assertEqual(self.tick().status_code, 422)
        self.interval = 600
        self.selection["tenant_id"] = "other-tenant"
        self.assertEqual(self.tick().status_code, 403)
        self.selection["tenant_id"] = "tenant-a"
        self.selection["feeds"][0]["feed"] = "unlisted.v1"
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(self.storage.objects, {})

    def test_ci_02_01(self):
        self.enabled = True
        self.selection["feeds"].insert(0, {"source_id": "source-a", "feed": "repository.story_history.v1", "grant_id": "grant-a"})
        first = self.tick()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual([feed["state"] for feed in first.json()["feeds"]], ["started", "started"])
        self.assertEqual(len(self.requests), 2)
        story_request, pipeline_request = (json.loads(request.data) for request in self.requests)
        self.assertEqual(story_request["grant_ids"], pipeline_request["grant_ids"])
        self.assertTrue(story_request["story_history"])
        self.assertNotIn("story_history", pipeline_request)
        self.assertEqual(story_request["cutoff"], pipeline_request["cutoff"])
        self.assertNotEqual(self.requests[0].get_header("Idempotency-key"), self.requests[1].get_header("Idempotency-key"))
        self.authority.jobs.update({"job-1": "succeeded", "job-2": "succeeded"})
        original_get = self.authority.get

        def pending(path, token):
            result = original_get(path, token)
            if path.endswith(("/job-1", "/job-2")):
                result["publication_required"] = True
            return result

        self.authority.get = pending
        self.now += timedelta(minutes=10)
        waiting = self.tick()
        self.assertEqual(waiting.status_code, 200, waiting.text)
        self.assertEqual([feed["handoff"] for feed in waiting.json()["feeds"]], ["pending", "pending"])
        self.assertEqual(len(self.requests), 2)

        def published(path, token):
            result = pending(path, token)
            if path.endswith("/job-1"):
                result["published_version"] = "a" * 64
            elif path.endswith("/job-2"):
                result["published_version"] = "b" * 64
            return result

        self.authority.get = published
        self.now += timedelta(minutes=10)
        complete = self.tick()
        self.assertEqual(complete.status_code, 200, complete.text)
        self.assertEqual([feed["state"] for feed in complete.json()["feeds"]], ["started", "started"])
        self.assertTrue(all(feed["source_watermark"] for feed in complete.json()["feeds"]))
        self.assertEqual(len(self.requests), 4)
        freshness = [json.loads(content) for (_, key), content in self.storage.objects.items() if key.endswith("freshness.json")]
        self.assertEqual({receipt["published_version"] for receipt in freshness}, {"a" * 64, "b" * 64})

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
        self.selection["feeds"].append({"source_id": "source-b", "feed": "backlog.issue_snapshot.v1", "grant_id": "grant-b"})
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

    def completed_unpublished_job(self):
        self.enabled = True
        created = self.now
        self.assertEqual(self.tick().json()["feeds"][0]["state"], "started")
        original = json.loads(self.requests[0].data)
        self.authority.jobs["job-1"] = "succeeded"
        self.publication_recovery = {"expires_at": (created + timedelta(minutes=30)).isoformat(), "expired": False}
        get = self.authority.get

        def unpublished(path, token):
            result = get(path, token)
            if path.endswith("/collection-jobs/job-1"):
                result.update(created_at=created.isoformat(), publication_required=True,
                              publication_recovery=self.publication_recovery,
                              backfill={"complete": True, "cutoff": original["cutoff"], "window_end": created.isoformat()})
            return result

        self.authority.get = unpublished
        return original

    def test_expired_publication_readmits_original_window_without_rewriting_history(self):
        original = self.completed_unpublished_job()
        old = {key: raw for key, raw in self.storage.objects.items()
               if json.loads(raw).get("job_id") == "job-1"}
        self.now += timedelta(minutes=10)
        waiting = self.tick().json()["feeds"][0]
        self.assertEqual(waiting["reason"], "publication_pending")
        self.assertEqual(len(self.requests), 1)
        self.publication_recovery["expired"] = True
        self.now += timedelta(minutes=30)
        resumed = self.tick().json()["feeds"][0]
        self.assertEqual((resumed["state"], resumed["job_id"], resumed["handoff"]), ("started", "job-2", "pending"))
        self.assertIsNone(resumed["source_watermark"])
        replacement = json.loads(self.requests[1].data)
        self.assertEqual(replacement["cutoff"], original["cutoff"])
        self.assertEqual(replacement["grant_ids"], original["grant_ids"])
        self.assertNotIn("continuation_cursor", replacement)
        self.assertNotEqual(self.requests[0].get_header("Idempotency-key"), self.requests[1].get_header("Idempotency-key"))
        self.assertEqual(self.tick().json()["feeds"][0]["job_id"], "job-2")
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(old)
        self.assertEqual({key: self.storage.objects[key] for key in old}, old)
        self.assertFalse(any(key.endswith("freshness.json") for _, key in self.storage.objects))

    def test_expired_publication_readmission_still_requires_native_authority(self):
        self.completed_unpublished_job()
        self.now += timedelta(minutes=40)
        self.publication_recovery["expired"] = True

        def denied(request, timeout):
            self.requests.append(request)
            raise HTTPError(request.full_url, 403, "revoked", {}, None)

        self.admit = denied
        self.mount()
        stopped = self.tick().json()["feeds"][0]
        self.assertEqual((stopped["state"], stopped["reason"]), ("stopped", "revoked"))
        self.now += timedelta(minutes=10)
        self.assertEqual(self.tick().json()["feeds"][0]["reason"], "revoked")
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(any(key.endswith("freshness.json") for _, key in self.storage.objects))

    def test_expired_publication_concurrent_claim_preserves_one_successor(self):
        original = self.completed_unpublished_job()
        old = {key: raw for key, raw in self.storage.objects.items()
               if json.loads(raw).get("job_id") == "job-1"}
        self.now += timedelta(minutes=40)
        self.publication_recovery["expired"] = True
        self.selection["feeds"][0]["grant_id"] = "renewed-grant"
        first_client = self.client
        self.mount()
        atomic_put = self.storage.put_object
        competing = []

        def race(**request):
            if json.loads(request["Body"]).get("state") == "claimed":
                # A second controller commits before the first conditional write.
                self.storage.put_object = atomic_put
                competing.append(self.tick().json()["feeds"][0])
            return atomic_put(**request)

        self.storage.put_object = race
        with self.assertRaisesRegex(RuntimeError, "immutable object already exists"):
            first_client.post("/internal/v2/sources/slots/tick",
                              headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(competing[0]["job_id"], "job-2")
        self.assertEqual(self.tick().json()["feeds"][0]["job_id"], "job-2")
        self.assertEqual(len(self.requests), 2)
        replacement = json.loads(self.requests[1].data)
        self.assertEqual(replacement["cutoff"], original["cutoff"])
        self.assertEqual(replacement["grant_ids"], ["renewed-grant"])
        self.assertEqual({key: self.storage.objects[key] for key in old}, old)
        self.assertFalse(any(key.endswith("freshness.json") for _, key in self.storage.objects))

    def test_publication_expiry_readback_must_be_valid_and_elapsed(self):
        for deadline in ("invalid", "2026-11-20T12:00:00", "2026-11-21T12:00:00+00:00"):
            with self.subTest(deadline=deadline):
                self.setUp()
                self.completed_unpublished_job()
                self.now += timedelta(minutes=40)
                self.publication_recovery = {"expired": True, "expires_at": deadline}
                stopped = self.tick().json()["feeds"][0]
                self.assertEqual(stopped["reason"], "invalid_readback")
                self.assertEqual(len(self.requests), 1)

    def test_expired_publication_refuses_changed_cutoff(self):
        self.completed_unpublished_job()
        self.publication_recovery["expired"] = True
        self.now += timedelta(minutes=40)
        get = self.authority.get

        def changed(path, token):
            result = get(path, token)
            if path.endswith("/collection-jobs/job-1"):
                result["backfill"]["cutoff"] = self.now.isoformat()
            return result

        self.authority.get = changed
        self.assertEqual(self.tick().json()["feeds"][0]["reason"], "invalid_readback")
        self.assertEqual(len(self.requests), 1)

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
                self.selection["feeds"].append({"source_id": "source-b", "feed": "backlog.issue_snapshot.v1", "grant_id": "grant-b"})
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
        self.assertEqual((expired["state"], expired["reason"]), ("deferred", "deadline"))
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
        self.selection["feeds"].append({"source_id": "source-b", "feed": "backlog.issue_snapshot.v1", "grant_id": "grant-b"})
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
        self.assertEqual((result["state"], result["reason"]), ("deferred", "retry_exhausted"))
        self.now += timedelta(minutes=4)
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

    def test_ci_02_02(self):
        self.enabled = True
        self.authority.grant = lambda *args: True
        self.selection["feeds"].append({"source_id": "source-b", "feed": "pipeline.runs.v1", "grant_id": "grant-b"})
        attempts = []

        def admit(request, timeout):
            self.requests.append(request)
            grant_id = json.loads(request.data)["grant_ids"][0]
            if grant_id == "grant-a":
                attempts.append(request)
                if len(attempts) <= 6:
                    raise HTTPError("fixture", 429, "limited", {"Retry-After": "1"}, None)
            job_id = "job-" + str(len(self.requests))
            self.authority.jobs[job_id] = "running"
            return io.BytesIO(json.dumps({"job_id": job_id}).encode())

        self.admit = admit
        self.mount()
        first = self.tick().json()["feeds"]
        self.assertEqual((first[0]["reason"], first[1]["state"]), ("rate_limited", "started"))
        for attempt in range(2, 7):
            self.now = datetime.fromisoformat(first[0]["next_due"])
            first = self.tick().json()["feeds"]
            self.assertEqual(first[0]["attempts"], attempt)
        self.assertEqual(first[0]["reason"], "retry_exhausted")
        self.assertEqual(len(attempts), 6)
        self.assertEqual({request.data for request in attempts}, {attempts[0].data})
        self.assertEqual({request.get_header("Idempotency-key") for request in attempts}, {attempts[0].get_header("Idempotency-key")})
        self.mount()
        self.now = datetime.fromisoformat(first[0]["next_due"]) - timedelta(seconds=1)
        self.assertEqual(self.tick().json()["feeds"][0]["reason"], "retry_exhausted")
        self.assertEqual(len(attempts), 6)
        self.now += timedelta(seconds=1)
        recovered = self.tick().json()["feeds"][0]
        self.assertEqual(recovered["state"], "started")
        self.assertEqual(len(attempts), 7)
        self.assertEqual(attempts[-1].data, attempts[0].data)
        self.assertEqual(attempts[-1].get_header("Idempotency-key"), attempts[0].get_header("Idempotency-key"))

    def test_ci_02_03(self):
        self.enabled = True
        self.selection["feeds"].append({"source_id": "source-a", "feed": "repository.story_history.v1", "grant_id": "grant-a"})
        first = self.tick()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(len(self.requests), 2)
        self.authority.jobs.update({"job-1": "succeeded", "job-2": "succeeded"})
        original_get = self.authority.get
        cursor = json.dumps({"kind": "story_issue", "page": 6, "until": self.now.isoformat()})

        def get(path, token):
            result = original_get(path, token)
            if path.endswith("/job-2"):
                result["backfill"] = {"complete": False, "next_cursor": cursor,
                                      "cutoff": json.loads(self.requests[1].data)["cutoff"]}
            elif path.endswith("/job-1"):
                result["publication_required"] = True
            return result

        self.authority.get = get
        self.enabled = False
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(len(self.requests), 2)
        self.enabled = True
        self.authority.grant = lambda *args: False
        self.now += timedelta(minutes=10)
        denied = self.tick()
        self.assertEqual(denied.status_code, 200, denied.text)
        self.assertEqual([feed["reason"] for feed in denied.json()["feeds"]], ["revoked", "revoked"])
        self.assertEqual(self.tick().json(), denied.json())
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(any(key.endswith("freshness.json") for _, key in self.storage.objects))
        self.authority.grant = lambda *args: True
        resumed = self.tick()
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["feeds"][0]["reason"], "publication_pending")
        self.assertEqual(resumed.json()["feeds"][1]["state"], "started")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(json.loads(self.requests[2].data)["continuation_cursor"], cursor)
        self.assertIsNone(resumed.json()["feeds"][0]["source_watermark"])
