"""Bounded settled bootstraps preserving their retained component retry lineage.

The original closure and retry remain immutable provenance. One explicitly
owner-bound extension can admit attempt six without changing any prior attempt.
"""

import json
from datetime import datetime

KIND = "settled-bootstrap-component-successor-v1"
COMPONENTS_KIND = "bootstrap-reader-components-revoked-v1"
ORIGINAL_COMPONENTS_KIND = "bootstrap-management-components-revoked-v1"
ACQUISITION_KIND = "bootstrap-acquisition-revoked-v1"
FIRST_KINDS = frozenset({ORIGINAL_COMPONENTS_KIND, ACQUISITION_KIND})
MAX_PREDECESSORS = 4


def validate_attempt_extension(extension, closure, *, subject=None):
    """Validate a request for attempt six, never confer execution authority."""
    from .settled_bootstrap import require

    require(isinstance(extension, dict))
    require(
        set(extension)
        == {
            "authorized_by",
            "authorization",
            "previous_limit",
            "recorded_attempts",
            "additional_attempts",
        }
    )
    require(isinstance(closure, dict) and closure.get("kind") == KIND)
    require(
        all(
            type(extension[k]) is int
            for k in ("previous_limit", "recorded_attempts", "additional_attempts")
        )
        and (
            extension["previous_limit"],
            extension["recorded_attempts"],
            extension["additional_attempts"],
        )
        == (5, 5, 1)
        and closure["lease"]["attempts"] == closure["lease"]["max_attempts"] == 5
    )
    require(
        isinstance(extension["authorization"], str)
        and 1 <= len(extension["authorization"].strip()) <= 2048
        and isinstance(extension["authorized_by"], str)
        and bool(extension["authorized_by"].strip())
        and extension["authorized_by"] == closure["predecessor"]["requester"]
        and (subject is None or extension["authorized_by"] == subject)
    )
    return extension


def validate_unstarted_retries(
    retries, operation, lease, call, old, source, *, prior=None
):
    """Account for consumed execution attempts that native recovery released.

    Each retained interval starts with acquisition, contains only authenticated
    recovery claims, and ends with the native no-call retry before the next
    acquisition. Neither a missing attempt nor an arbitrary old claim suffices.
    """
    from .settled_bootstrap import require

    require(isinstance(retries, list) and len(retries) < lease["max_attempts"])
    require(
        all(
            isinstance(r, dict)
            and isinstance(r.get("audits"), list)
            and len(r["audits"]) >= 3
            for r in retries
        )
    )
    require(lease["attempts"] == old["lease"]["attempts"] + len(retries) + 1)
    ceiling = old["lease"]["max_attempts"]
    if prior is not None:
        proof = decoded(prior["proof"])
        if "attempt_extension" in proof:
            require(proof["evidence_kind"] == COMPONENTS_KIND)
            extension = validate_attempt_extension(
                proof["attempt_extension"], old, subject=prior["requester"]
            )
            require(extension == proof["owner_evidence"].get("attempt_extension"))
            ceiling += extension["additional_attempts"]
    require(lease["max_attempts"] == ceiling)
    require(
        type(lease["attempts"]) is int
        and type(lease["max_attempts"]) is int
        and lease["attempts"] <= ceiling
    )
    expected_fence = old["lease"]["fence_token"] + 2  # native reset then acquire
    next_sources = [r["audits"][0] for r in retries[1:]] + ([source] if retries else [])
    for retry, following in zip(retries, next_sources, strict=True):
        require(set(retry) == {"audits", "claims", "provider_calls", "settlements"})
        require(retry["provider_calls"] == retry["settlements"] == [])
        audits, claims = retry["audits"], retry["claims"]
        require(len(claims) >= 1 and len(audits) == len(claims) + 2)
        acquisition, *claim_audits, release = audits
        require(acquisition["event"] == "lease.acquire")
        require(acquisition["fence_token"] == expected_fence)
        require(acquisition["actor"] == acquisition["attempt_id"])
        require(acquisition["attempt_id"] != following["attempt_id"])
        require(release["event"] == "recovery.retry")
        require(
            [c["fence_token"] for c in claims]
            == list(range(expected_fence + 1, release["fence_token"] + 1))
        )
        for claim, audit in zip(claims, claim_audits, strict=True):
            require(audit["event"] == "recovery.claim" and claim["subject"])
            require(
                claim["holder"] == claim["attempt_id"] == audit["actor"]
                and audit["attempt_id"] == claim["attempt_id"]
                and audit["fence_token"] == claim["fence_token"]
            )
        require(
            release["actor"] == release["attempt_id"] == claims[-1]["holder"]
            and following["fence_token"] == release["fence_token"] + 1
        )
        require(
            all(a["allowed"] is True and a["detail"] is None for a in audits)
            and all(
                row[k] == operation[k]
                for row in [*audits, *claims]
                for k in ("operation_id", "org_id", "workspace_id")
            )
        )
        require(
            all(
                before["id"] < after["id"]
                and datetime.fromisoformat(before["recorded_at"])
                <= datetime.fromisoformat(after["recorded_at"])
                for before, after in zip(audits, [*audits[1:], following], strict=True)
            )
        )
        expected_fence = following["fence_token"]
    require(call["fence_token"] == source["fence_token"] == expected_fence)
    require(source["event"] == "lease.acquire" and source["allowed"] is True)
    require(source["actor"] == source["attempt_id"] == call["attempt_id"])
    require(
        all(
            source[k] == operation[k]
            for k in ("operation_id", "org_id", "workspace_id")
        )
    )
    return retries


async def read_unstarted_retries(connection, operation, lease, call, prior):
    """Read complete native retry intervals under the caller's source locks."""
    from .settled_bootstrap import require, snapshot, validate

    old = validate(decoded(prior["proof"])["settled_bootstrap"])
    lower, upper = old["lease"]["fence_token"] + 1, call["fence_token"]
    args = (operation["operation_id"], lower, upper)
    audits = await connection.fetch(
        "SELECT * FROM harness_execution_audit WHERE operation_id=$1 AND allowed "
        "AND fence_token>$2 AND fence_token<=$3 ORDER BY id",
        *args,
    )
    sources = [
        a for a in audits if a["event"] == "lease.acquire" and a["fence_token"] == upper
    ]
    require(len(sources) == 1)
    current = snapshot(dict(sources[0]))
    extension = decoded(prior["proof"]).get("attempt_extension")
    if extension is not None:
        validate_attempt_extension(extension, old, subject=prior["requester"])
        recorded = await connection.fetch(
            "SELECT * FROM harness_execution_audit WHERE operation_id=$1 "
            "AND event='execution-attempt-limit-extended' AND fence_token=$2",
            operation["operation_id"],
            lower,
        )
        require(len(recorded) == 1)
        event = snapshot(dict(recorded[0]))
        require(
            event["allowed"] is True
            and event["actor"] == prior["requester"]
            and event["attempt_id"] == prior["source_attempt_id"]
            and all(
                event[k] == operation[k]
                for k in ("operation_id", "org_id", "workspace_id")
            )
            and event["detail"]
            == (
                "Explicit protected authorization: limit 5 to 6; "
                f"5 recorded attempts retained; receipt {prior['reauthorization_id']}"
            )
            and event["id"] < current["id"]
            and datetime.fromisoformat(old["lease"]["closed_at"])
            <= datetime.fromisoformat(event["recorded_at"])
            <= datetime.fromisoformat(current["recorded_at"])
        )
    gap = [dict(a) for a in audits if a["fence_token"] < upper]
    claims = await connection.fetch(
        "SELECT * FROM harness_recovery_claim_bindings WHERE operation_id=$1 "
        "AND fence_token>$2 AND fence_token<$3 ORDER BY fence_token",
        *args,
    )
    intervals = []
    for audit in gap:
        if audit["event"] == "lease.acquire":
            intervals.append(
                {"audits": [], "claims": [], "provider_calls": [], "settlements": []}
            )
        require(intervals)
        intervals[-1]["audits"].append(audit)
    for index, interval in enumerate(intervals):
        start = interval["audits"][0]
        end = (
            intervals[index + 1]["audits"][0]["fence_token"]
            if index + 1 < len(intervals)
            else upper
        )
        interval["claims"] = [
            dict(c) for c in claims if start["fence_token"] < c["fence_token"] < end
        ]
        require(
            not await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM harness_provider_call_intent "
                "WHERE operation_id=$1 "
                "AND ((fence_token>=$2 AND fence_token<$3) OR attempt_id=$4)) "
                "OR EXISTS(SELECT 1 FROM harness_recovery_settlements "
                "WHERE operation_id=$1 "
                "AND claim_fence_token>=$2 AND claim_fence_token<$3)",
                operation["operation_id"],
                start["fence_token"],
                end,
                start["attempt_id"],
            )
        )
    require(len(claims) == sum(len(i["claims"]) for i in intervals))
    return validate_unstarted_retries(
        snapshot(intervals), operation, lease, call, old, current, prior=prior
    )


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


def lineage(value):
    """Bound recursion before validating nested immutable receipts."""
    from .settled_bootstrap import KIND as FIRST_KIND
    from .settled_bootstrap import require

    result = []
    for _ in range(MAX_PREDECESSORS + 1):
        require(isinstance(value, dict))
        if value.get("kind") == FIRST_KIND:
            return list(reversed(result))
        require(value.get("kind") == KIND and len(result) < MAX_PREDECESSORS)
        prior = value["predecessor"]
        require(isinstance(prior, dict))
        result.append(prior)
        value = decoded(prior["proof"])["settled_bootstrap"]
    require(False)


def validate(value):
    from . import settled_bootstrap as original
    from .provider_retry import bootstrap_boundary_identity

    require = original.require
    require(isinstance(value, dict) and value.get("kind") == KIND)
    lineage(value)
    base = {
        k: v for k, v in value.items() if k not in {"predecessor", "unstarted_retries"}
    }
    base["kind"] = original.KIND
    original.validate(base)
    prior = value["predecessor"]
    require(isinstance(prior, dict))
    proof = decoded(prior["proof"])
    require(proof.get("evidence_kind") in FIRST_KINDS | {COMPONENTS_KIND})
    bootstrap_boundary_identity(proof)
    old = original.validate(proof["settled_bootstrap"])
    require(
        old["kind"]
        == (original.KIND if proof["evidence_kind"] in FIRST_KINDS else KIND)
    )
    operation, call = value["operation"], value["call"]
    require(prior["recovery_scope"] == "unstarted-bootstrap")
    require(prior["original_key"] == old["call"]["idempotency_key"])
    require(prior["source_fence"] == old["call"]["fence_token"])
    require(prior["source_attempt_id"] == old["call"]["attempt_id"])
    require(prior["expected_version"] == old["operation"]["version"])
    require(prior["restored_version"] == prior["expected_version"] + 1)
    require(operation["version"] == prior["restored_version"] + 1)
    require(prior["replacement_key"] == call["idempotency_key"])
    require(old["lease"]["fence_token"] < call["fence_token"])
    validate_unstarted_retries(
        value.get("unstarted_retries", []),
        operation,
        value["lease"],
        call,
        old,
        value["source_audit"],
        prior=prior,
    )
    require(
        all(
            operation[k] == old["operation"][k]
            for k in (
                "operation_id",
                "org_id",
                "workspace_id",
                "job_id",
                "attempt_id",
                "action",
                "created_at",
                "request_payload",
                "plan_digest",
            )
        )
    )
    require(
        all(
            prior[k] == operation[k]
            for k in ("operation_id", "org_id", "workspace_id", "plan_digest")
        )
    )
    source = decoded(prior["source_intent"])
    require(
        all(
            source[k] == old["call"][k]
            for k in (
                "operation_id",
                "org_id",
                "workspace_id",
                "job_id",
                "attempt_id",
                "fence_token",
                "idempotency_key",
                "provider",
                "operation_kind",
                "target",
                "stage",
                "outcome",
                "provider_ref",
            )
        )
    )
    require(
        all(
            call[k] == source[k]
            for k in ("job_id", "provider", "operation_kind", "target")
        )
    )
    require(value["settlement"]["receipt_id"] != old["settlement"]["receipt_id"])
    return value


async def predecessor(connection, operation, receipts):
    """Read every immutable predecessor and its still-retained settlement."""
    from .settled_bootstrap import require, snapshot
    from .settled_bootstrap import validate as original_validate

    require(1 <= len(receipts) <= MAX_PREDECESSORS)
    prior = receipts[-1]
    proof = decoded(prior["proof"])
    require(proof.get("evidence_kind") in FIRST_KINDS | {COMPONENTS_KIND})
    old = original_validate(proof["settled_bootstrap"])
    require([snapshot(dict(r)) for r in receipts[:-1]] == lineage(old))
    for receipt in receipts:
        closure = original_validate(decoded(receipt["proof"])["settled_bootstrap"])
        retained = await connection.fetchrow(
            "SELECT * FROM harness_recovery_settlements WHERE "
            "receipt_id=$1 AND operation_id=$2",
            closure["settlement"]["receipt_id"],
            operation["operation_id"],
        )
        require(
            retained is not None and snapshot(dict(retained)) == closure["settlement"]
        )
    return snapshot(dict(prior))


def retained_journals(value):
    validate(value)
    return decoded(value["predecessor"]["proof"])["revoked_bootstrap"]["journals"]


def component_anchor(value):
    """Return the first retained roster, or its sole acquisition predecessor.

    A first component-bearing successor has no earlier roster to inherit. Its
    full journal must establish that roster; subsequent successors must retain
    it unchanged. An acquisition predecessor is never a partial component proof.
    """
    validate(value)
    from .settled_bootstrap import require

    receipts = lineage(value)
    proof = decoded(receipts[0]["proof"])
    journals = proof["revoked_bootstrap"]["journals"]
    require(proof["evidence_kind"] in FIRST_KINDS and len(journals) == 1)
    anchor = journals[0]
    if proof["evidence_kind"] == ORIGINAL_COMPONENTS_KIND:
        return anchor
    require("retained_progress" not in anchor and "acquisition_prefix" in anchor)
    for receipt in receipts[1:]:
        following = decoded(receipt["proof"])
        require(following["evidence_kind"] == COMPONENTS_KIND)
        current = following["revoked_bootstrap"]
        roster = [
            j
            for j in current["journals"]
            if j["generation"] == current["current_generation"]
        ]
        require(len(roster) == 1 and "inherited_components" not in roster[0])
        require(roster[0]["retained_progress"]["component_inventory_complete"] is True)
        return roster[0]
    return anchor


def anchor_progress(anchor):
    """Read retained namespace identity without inventing a historical journal."""
    if "retained_progress" in anchor:
        return anchor["retained_progress"]
    from .settled_bootstrap import require

    require("acquisition_prefix" in anchor and "retained_namespace" in anchor)
    return {"workspace-namespace": anchor["retained_namespace"]["progress"]}


def recoverable(proof):
    """Receipt-side checks; Gateway separately verifies the exact native syntax."""
    from .identity import OperationRefused
    from .settled_bootstrap import digest, require

    try:
        require(proof.get("evidence_kind") == COMPONENTS_KIND)
        owner = proof["owner_evidence"]
        require(owner["evidence_kind"] == COMPONENTS_KIND)
        closure = validate(proof["settled_bootstrap"])
        require(owner["settled_bootstrap"] == closure)
        require(proof["revoked_bootstrap"] == owner["revoked_bootstrap"])
        revoked = proof["revoked_bootstrap"]
        require(set(revoked) == {"journals", "current_generation", "predecessor"})
        prior = closure["predecessor"]
        require(
            revoked["predecessor"]
            == {
                "reauthorization_id": prior["reauthorization_id"],
                "source_fence": prior["source_fence"],
                "proof_sha256": digest(decoded(prior["proof"])),
            }
        )
        previous = retained_journals(closure)
        journals = revoked["journals"]
        current = [
            j for j in journals if j["generation"] == revoked["current_generation"]
        ]
        require(
            1 <= len(previous) <= MAX_PREDECESSORS
            and len(journals) == len(previous) + 1
            and len(current) == 1
        )
        require([j for j in journals if j not in current] == previous)
        journal = current[0]
        require(journal["generation"] not in {j["generation"] for j in previous})
        require(
            all(
                journal[k] == owner[k] == closure["operation"][k]
                for k in ("operation_id", "org_id", "workspace_id")
            )
        )
        require(
            all(
                proof.get(k) is True
                for k in (
                    "bootstrap_mutations_started",
                    "bootstrap_grants_created",
                    "bootstrap_journal_revoked",
                    "bootstrap_components_started",
                    "bootstrap_components_retained",
                )
            )
        )
        require(proof.get("bootstrap_admission_started") is False)
        require(
            not any(
                {
                    "denied_grant",
                    "retained_revocation",
                    "precomponent_failures",
                }.intersection(v)
                for v in (proof, owner)
            )
        )
        if "attempt_extension" in proof or "attempt_extension" in owner:
            require(proof.get("attempt_extension") == owner.get("attempt_extension"))
            validate_attempt_extension(proof["attempt_extension"], closure)
        plan, progress = journal["retained_plan"], journal["retained_progress"]
        require(
            journal["plan_sha256"] == digest(plan)
            and journal["revoked_progress_sha256"] == digest(progress)
        )
        grants = plan["grants"]
        require(plan["version"] == 1 and len(grants) == 29)
        require(
            progress["phase"] == "revoked"
            and progress["complete"] is True
            and "retain_workspace" not in progress
        )
        old_progress = anchor_progress(component_anchor(closure))
        first_components = "components" not in old_progress
        if "inherited_components" in journal:
            require(not first_components)
            inherited = journal["inherited_components"]
            require(inherited == old_progress["components"] and len(inherited) == 5)
            require(
                set(progress)
                == {g["key"] for g in grants}
                | {"phase", "complete", "components", "prerequisite_inventory"}
            )
            require(
                isinstance(progress["components"], dict)
                and 1 <= len(progress["components"]) <= 5
            )
            require(
                all(
                    k in inherited and v == inherited[k]
                    for k, v in progress["components"].items()
                )
            )
        else:
            require(
                progress["component_inventory_complete"] is True
                and progress["component_inventory_mode"] == "management"
            )
            if first_components:
                require(
                    isinstance(progress["components"], dict)
                    and len(progress["components"]) == 5
                )
                require(
                    all(
                        isinstance(c, dict)
                        and c.get("phase") == "owned"
                        and isinstance(c.get("identity"), dict)
                        and c["identity"].get("uid")
                        for c in progress["components"].values()
                    )
                )
            else:
                require(progress["components"] == old_progress["components"])
        require(progress["workspace-namespace"]["phase"] == "adopted")
        require(
            progress["workspace-namespace"]["identity"]
            == old_progress["workspace-namespace"]["identity"]
        )
        require(
            all(
                g["generation"] == journal["generation"]
                and g["cluster_arn"] == journal["cluster_arn"]
                for g in grants
            )
        )
        require(
            all(
                progress[g["key"]]["phase"] == "revoked"
                and progress[g["key"]]["identity"]
                for g in grants
                if g["key"] != "workspace-namespace"
            )
        )
        return True
    except (KeyError, TypeError, ValueError, OperationRefused):
        return False


def journals_bound(value, rows):
    """Bind every stored plan, preserving all prior journals byte-for-byte."""
    from .settled_bootstrap import digest, require

    validate(value)
    previous = retained_journals(value)
    require(1 <= len(previous) <= MAX_PREDECESSORS and len(rows) == len(previous) + 1)
    old_by_generation = {j["generation"]: j for j in previous}
    require(len(old_by_generation) == len(previous))
    require(len({r["generation"] for r in rows}) == len(rows))
    current = [r for r in rows if r["generation"] not in old_by_generation]
    require(len(current) == 1)
    for old in previous:
        retained = [r for r in rows if r["generation"] == old["generation"]]
        require(len(retained) == 1)
        prior_row = retained[0]
        require(prior_row["revoked"] is True)
        if "retained_plan" in old:
            require(decoded(prior_row["plan_json"]) == old["retained_plan"])
            require(decoded(prior_row["progress_json"]) == old["retained_progress"])
        else:
            # Older acquisition receipts retain full document digests, plus
            # their exact acquired prefix/namespace, rather than raw journals.
            require("acquisition_prefix" in old)
            require(digest(decoded(prior_row["plan_json"])) == old["plan_sha256"])
            require(
                digest(decoded(prior_row["progress_json"]))
                == old["revoked_progress_sha256"]
            )
        require(
            all(
                prior_row[k] == old[k]
                for k in (
                    "generation",
                    "claim",
                    "operation_id",
                    "org_id",
                    "workspace_id",
                    "cluster_arn",
                )
            )
        )
    partial = decoded(value["settlement"]["accounting"])["partial_lifecycle"]
    require(
        partial["phase"] == "bootstrap-workspace"
        and partial["workflow_complete"] is False
    )
    require(partial["source_artifact_id"] == value["call"]["target"])
    sources = partial["authority_generations"]
    require(
        len(sources) == len(rows)
        and len({s["generation"] for s in sources}) == len(rows)
    )
    indexed = {s["generation"]: s for s in sources}
    require(set(indexed) == {r["generation"] for r in rows})
    for row in rows:
        require(
            all(
                row[k] == value["operation"][k]
                for k in ("operation_id", "org_id", "workspace_id")
            )
        )
        source = indexed[row["generation"]]
        require(
            source["claim"] == row["claim"]
            and source["plan_sha256"] == digest(row["plan_json"])
        )
    return current[0]
