"""Retire only durably identified campaign Jobs, without deleting retained cell data."""

import hashlib
import json
import subprocess
import uuid
from datetime import datetime, timedelta, timezone

import checkpoint_store
import finalize
import workload_source


MAX_ATTEMPTS = 3
LEASE_SECONDS = 60


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _read(store, campaign_id, revision, stage):
    try:
        raw = store._read(campaign_id, revision, stage)
    except checkpoint_store.MissingSnapshot:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or _bytes(value) != raw:
            raise ValueError
        return value
    except (TypeError, ValueError) as error:
        raise ValueError("worker cleanup checkpoint is corrupt") from error


def _save(store, campaign_id, revision, stage, value):
    raw = _bytes(value)
    try:
        store.client.put_object(
            Bucket=store.config["bucket"], Key=store._key(campaign_id, revision, stage),
            ExpectedBucketOwner=store.config["bucket_owner"], Body=raw, IfNoneMatch="*",
            ServerSideEncryption="aws:kms", SSEKMSKeyId=store.config["kms_key_id"])
    except Exception:
        if _read(store, campaign_id, revision, stage) != value:
            raise ValueError("worker cleanup checkpoint write was not confirmed") from None
    if _read(store, campaign_id, revision, stage) != value:
        raise ValueError("worker cleanup checkpoint readback differs")


def _identity(config, campaign_id, window, parent):
    job, name = workload_source._selection(config)
    if (not checkpoint_store.CAMPAIGN.fullmatch(campaign_id) or
            type(window) is not int or window not in range(12) or
            not isinstance(parent, str) or len(parent) != 64):
        raise ValueError("worker cleanup campaign identity differs")
    return {"campaign_id": campaign_id, "source_revision": config["source_revision"],
            "window": window, "parent_sha256": parent, "namespace": config["namespace"],
            "job_name": name, "template_sha256": hashlib.sha256(
                _bytes(workload_source._template(config, name, job))).hexdigest()}


def remember_assignment(config, store, campaign_id, window, parent, job_uid, read_only=False):
    identity = _identity(config, campaign_id, window, parent)
    if not isinstance(job_uid, str) or not workload_source.UID.fullmatch(job_uid):
        raise ValueError("worker cleanup requires an exact Job UID")
    value = {**identity, "job_uid": job_uid}
    stage = f"workload-assignment-{window:02}-{identity['job_name']}"
    previous = _read(store, campaign_id, config["source_revision"], stage)
    if previous is not None:
        if previous != value:
            raise ValueError("durable worker assignment differs")
    elif not read_only:
        _save(store, campaign_id, config["source_revision"], stage, value)


def _creation_key(config, campaign_id):
    _, name = workload_source._selection(config)
    identity = {"campaign_id": campaign_id, "source_revision": config["source_revision"],
                "namespace": config["namespace"], "job_name": name}
    return identity, "workload-creation-" + hashlib.sha256(_bytes(identity)).hexdigest()


def reserve_creation(config, store, campaign_id, window):
    identity, stage = _creation_key(config, campaign_id)
    if type(window) is not int or window not in range(12):
        raise ValueError("worker creation window differs")
    if _read(store, campaign_id, config["source_revision"], stage + "-closing") is not None:
        raise ValueError("worker cleanup has fenced creation")
    if _read(store, campaign_id, config["source_revision"], stage) is not None:
        raise ValueError("worker creation is already reserved; no duplicate creation is permitted")
    reservation = {"identity": identity, "owner": uuid.uuid4().hex, "window": window}
    _save(store, campaign_id, config["source_revision"], stage, reservation)
    return reservation


def settle_creation(config, store, campaign_id, reservation, job_uid=None):
    identity, stage = _creation_key(config, campaign_id)
    revision = config["source_revision"]
    if (reservation.get("identity") != identity or
            _read(store, campaign_id, revision, stage) != reservation):
        raise ValueError("worker creation owner differs")
    assignment_digest = None
    if job_uid is not None:
        assignment = _read(store, campaign_id, revision,
                           f"workload-assignment-{reservation['window']:02}-{identity['job_name']}")
        if assignment is None or assignment.get("job_uid") != job_uid:
            raise ValueError("worker creation has no durable assignment")
        assignment_digest = hashlib.sha256(_bytes(assignment)).hexdigest()
    settled = {**reservation, "outcome": "cancelled" if job_uid is None else "created",
               "job_uid": job_uid, "assignment_sha256": assignment_digest}
    _save(store, campaign_id, revision, stage + "-settled", settled)


def check_creation_open(config, store, campaign_id, reservation):
    _, stage = _creation_key(config, campaign_id)
    if _read(store, campaign_id, config["source_revision"], stage + "-closing") is not None:
        settle_creation(config, store, campaign_id, reservation)
        raise ValueError("worker cleanup cancelled the reserved creation")


def resume_creation(config, store, campaign_id, job_uid):
    identity, stage = _creation_key(config, campaign_id)
    revision = config["source_revision"]
    reservation = _read(store, campaign_id, revision, stage)
    if reservation is None:
        return
    if (set(reservation) != {"identity", "owner", "window"} or
            reservation["identity"] != identity or
            not isinstance(reservation["owner"], str) or len(reservation["owner"]) != 32 or
            any(character not in "0123456789abcdef" for character in reservation["owner"]) or
            type(reservation["window"]) is not int or reservation["window"] not in range(12)):
        raise ValueError("worker creation reservation differs")
    window = reservation["window"]
    parent = store.verify_chain(campaign_id, revision, window - 1)
    assignment = _read(store, campaign_id, revision,
                       f"workload-assignment-{window:02}-{identity['job_name']}")
    if assignment != {**_identity(config, campaign_id, window, parent), "job_uid": job_uid}:
        raise ValueError("worker creation original assignment differs")
    settle_creation(config, store, campaign_id, reservation, job_uid)


def fence_creation(config, store, campaign_id):
    identity, stage = _creation_key(config, campaign_id)
    revision = config["source_revision"]
    _save(store, campaign_id, revision, stage + "-closing", {"identity": identity})
    reservation = _read(store, campaign_id, revision, stage)
    if reservation is None:
        closed = {"identity": identity, "owner": None, "window": None}
        try:
            _save(store, campaign_id, revision, stage, closed)
        except ValueError:
            pass
        reservation = _read(store, campaign_id, revision, stage)
    if (not isinstance(reservation, dict) or set(reservation) != {"identity", "owner", "window"} or
            reservation["identity"] != identity):
        raise ValueError("worker creation fence could not be confirmed")
    if reservation["owner"] is None and reservation["window"] is None:
        return
    if (not isinstance(reservation["owner"], str) or len(reservation["owner"]) != 32 or
            any(character not in "0123456789abcdef" for character in reservation["owner"]) or
            type(reservation["window"]) is not int or reservation["window"] not in range(12)):
        raise ValueError("worker creation reservation differs")
    settled = _read(store, campaign_id, revision, stage + "-settled")
    if settled is None:
        raise ValueError("worker admission is in flight or unknown; cleanup cannot certify absence")
    if (set(settled) != set(reservation) | {"outcome", "job_uid", "assignment_sha256"} or
            any(settled[field] != value for field, value in reservation.items())):
        raise ValueError("worker creation settlement differs")
    if settled["outcome"] == "cancelled" and settled["job_uid"] is None and settled["assignment_sha256"] is None:
        return
    assignment = _read(store, campaign_id, revision,
                       f"workload-assignment-{reservation['window']:02}-{identity['job_name']}")
    if (settled["outcome"] != "created" or assignment is None or
            not isinstance(settled["job_uid"], str) or not workload_source.UID.fullmatch(settled["job_uid"]) or
            assignment.get("job_uid") != settled["job_uid"] or
            hashlib.sha256(_bytes(assignment)).hexdigest() != settled["assignment_sha256"]):
        raise ValueError("worker creation is not durably owned: settlement lacks its assignment")


def kubernetes(config, verb, kind, name, body=None):
    namespace, kubeconfig = config.get("namespace"), config.get("kubeconfig")
    if (not isinstance(namespace, str) or not workload_source.NAME.fullmatch(namespace) or
            not isinstance(name, str) or not workload_source.NAME.fullmatch(name) or
            not isinstance(kubeconfig, str) or not kubeconfig.startswith("/")):
        raise ValueError("selected cleanup Kubernetes configuration is incomplete")
    command = ["kubectl", "--kubeconfig", kubeconfig, "--namespace", namespace,
               "--request-timeout=30s"]
    if verb == "get" and kind == "job":
        command += ["get", "job", name, "-o", "json", "--ignore-not-found=true"]
    elif verb == "get" and kind == "pods":
        command += ["get", "--raw", f"/api/v1/namespaces/{namespace}/pods?limit=200"]
    elif verb == "delete" and kind == "job" and (
            isinstance(body, dict) and set(body) == {
                "apiVersion", "kind", "propagationPolicy", "preconditions"} and
            body["apiVersion"] == "v1" and body["kind"] == "DeleteOptions" and
            body["propagationPolicy"] == "Foreground" and
            isinstance(body["preconditions"], dict) and
            set(body["preconditions"]) == {"uid", "resourceVersion"} and
            isinstance(body["preconditions"]["uid"], str) and
            workload_source.UID.fullmatch(body["preconditions"]["uid"]) and
            isinstance(body["preconditions"]["resourceVersion"], str) and
            body["preconditions"]["resourceVersion"]):
        command += ["delete", "--raw", f"/apis/batch/v1/namespaces/{namespace}/jobs/{name}",
                    "-f", "-"]
    else:
        raise ValueError("unsupported worker cleanup operation")
    try:
        result = subprocess.run(command, input=_bytes(body) if body else None,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=35, check=True)
        if len(result.stdout) > 1048576:
            raise ValueError("unbounded cleanup readback")
        if verb == "get" and kind == "job" and not result.stdout.strip():
            return None
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError("selected Kubernetes cleanup or readback is unavailable") from error


def _observe(config, name, assignment, api):
    job = api(config, "get", "job", name)
    if job is not None:
        selected, _ = workload_source._selection(config)
        if (assignment is None or workload_source._checked_job(
                config, name, workload_source._template(config, name, selected), job) != assignment["job_uid"]):
            raise ValueError("worker cleanup Job identity is not durably owned")
    listing = api(config, "get", "pods", name)
    if (not isinstance(listing, dict) or not isinstance(listing.get("items"), list) or
            not isinstance(listing.get("metadata"), dict) or
            listing["metadata"].get("continue") or len(listing["items"]) > 200):
        raise ValueError("worker cleanup Pod inventory is incomplete")
    owned = []
    for pod in listing["items"]:
        metadata = pod.get("metadata") if isinstance(pod, dict) else None
        if (not isinstance(metadata, dict) or metadata.get("namespace") != config["namespace"] or
                not isinstance(metadata.get("ownerReferences", []), list) or
                not isinstance(metadata.get("labels", {}), dict)):
            raise ValueError("worker cleanup Pod identity differs")
        owners = metadata.get("ownerReferences", [])
        if any(not isinstance(owner, dict) for owner in owners):
            raise ValueError("worker cleanup Pod owner differs")
        matching = [owner for owner in owners if owner.get("kind") == "Job" and
                    (owner.get("name") == name or
                     assignment is not None and owner.get("uid") == assignment["job_uid"])]
        labelled = any(metadata.get("labels", {}).get(label) == name
                       for label in ("job-name", "batch.kubernetes.io/job-name"))
        if matching or labelled:
            if (assignment is None or len(matching) != 1 or
                    matching[0].get("uid") != assignment["job_uid"] or
                    matching[0].get("name") != name or matching[0].get("controller") is not True):
                raise ValueError("worker cleanup Pod owner differs")
            owned.append(pod)
    return job, owned


def require_active(store, campaign_id, revision, window, name):
    prefix = f"{window:02}-{name}"
    if (_read(store, campaign_id, revision, "workload-cleanup-receipt-" + prefix) is not None or
            _read(store, campaign_id, revision, "workload-cleanup-attempt-" + prefix + "-0") is not None):
        raise ValueError("worker cleanup has started; admission cannot recreate the Job")


def retire(config, store, campaign_id, revision, window, api=None, clock=None):
    api = api or kubernetes
    instant = clock() if clock else datetime.now(timezone.utc)
    selected, name = workload_source._selection(config)
    if revision != config["source_revision"] or type(window) is not int or window not in range(12):
        raise ValueError("worker cleanup source revision or window differs")
    prefix = f"{window:02}-{name}"
    intent = _read(store, campaign_id, revision, "workload-intent-" + prefix)
    assignment = _read(store, campaign_id, revision, "workload-assignment-" + prefix)
    if intent is not None:
        parent = store.verify_chain(campaign_id, revision, window - 1)
        identity = _identity(config, campaign_id, window, parent)
        if (any(intent.get(field) != identity[field] for field in
                ("campaign_id", "source_revision", "window", "parent_sha256", "job_name", "template_sha256")) or
                intent.get("product_job_sha256") != hashlib.sha256(selected["job_id"].encode()).hexdigest()):
            raise ValueError("worker cleanup admission intent differs")
        if assignment is not None and (
                set(assignment) != set(identity) | {"job_uid"} or
                any(assignment[field] != value for field, value in identity.items()) or
                not isinstance(assignment["job_uid"], str) or
                not workload_source.UID.fullmatch(assignment["job_uid"])):
            raise ValueError("worker cleanup durable assignment differs")
    elif assignment is not None:
        raise ValueError("worker cleanup assignment has no admission intent")
    fence_creation(config, store, campaign_id)
    observed, pods = _observe(config, name, assignment, api)
    proof = {"scope": "campaign-worker-job", "campaign_id": campaign_id, "source_revision": revision,
             "window": window, "namespace": config["namespace"], "job_name": name,
             "assignment_sha256": hashlib.sha256(_bytes(assignment)).hexdigest(),
             "outcome": "absent", "checks": ["job-get", "namespace-pod-owners"]}
    receipt_stage = "workload-cleanup-receipt-" + prefix
    previous = _read(store, campaign_id, revision, receipt_stage)
    if previous is not None:
        if (set(previous) != set(proof) | {"verified_at"} or
                any(previous[field] != value for field, value in proof.items()) or
                workload_source._instant(previous["verified_at"]) > instant or observed is not None or pods):
            raise ValueError("worker cleanup receipt differs from independent readback")
        return previous
    if observed is not None and not observed["metadata"].get("deletionTimestamp"):
        resource_version = observed["metadata"].get("resourceVersion")
        if not isinstance(resource_version, str) or not resource_version:
            raise ValueError("worker cleanup requires a current resource version")
        for attempt in range(MAX_ATTEMPTS):
            stage = f"workload-cleanup-attempt-{prefix}-{attempt}"
            prior = _read(store, campaign_id, revision, stage)
            if prior is not None:
                if (set(prior) != {"assignment_sha256", "owner", "at", "expires_at"} or
                        prior["assignment_sha256"] != proof["assignment_sha256"] or
                        not isinstance(prior["owner"], str) or len(prior["owner"]) != 32 or
                        workload_source._instant(prior["expires_at"]) -
                        workload_source._instant(prior["at"]) != timedelta(seconds=LEASE_SECONDS)):
                    raise ValueError("worker cleanup attempt differs")
                if workload_source._instant(prior["expires_at"]) > instant:
                    raise ValueError("another worker cleanup attempt may still be active")
                continue
            lease = {"assignment_sha256": proof["assignment_sha256"], "owner": uuid.uuid4().hex,
                     "at": instant.isoformat(),
                     "expires_at": (instant + timedelta(seconds=LEASE_SECONDS)).isoformat()}
            _save(store, campaign_id, revision, stage, lease)
            try:
                api(config, "delete", "job", name,
                    {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                     "preconditions": {"uid": assignment["job_uid"], "resourceVersion": resource_version}})
            except (OSError, ValueError):
                pass
            observed, pods = _observe(config, name, assignment, api)
            break
        else:
            raise ValueError("worker cleanup retry bound reached; operator reconciliation required")
    if observed is not None or pods:
        raise ValueError("worker Job or owned Pods remain; cleanup is pending")
    receipt = {**proof, "verified_at": instant.isoformat()}
    _save(store, campaign_id, revision, receipt_stage, receipt)
    return receipt


def campaign_jobs(config, store, campaign_id, revision, expected_binding, expected_expiry):
    import operating_batch_source

    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    receipts = []
    for window in range(12):
        sources = config["windows"][f"window-{window:02}"]
        selected = operating_batch_source._workload_selection(sources)
        if selected is not None:
            scope, _, record = finalize.get_registered("finalizer", allow_expired=True)
            if (record.get("campaign") != expected_binding or record.get("expires_at") != expected_expiry or
                    expected_binding.get("campaign_id") != campaign_id or
                    expected_binding.get("source_revision") != revision or
                    not record.get("finalization_requested") or selected["aws_region"] != scope[3] or
                    not selected["worker_role_arn"].startswith(f"arn:aws:iam::{scope[2]}:role/")):
                raise ValueError("worker cleanup lacks the bound terminal campaign authority")
            receipts.append(retire(selected, store, campaign_id, revision, window))
    return receipts
