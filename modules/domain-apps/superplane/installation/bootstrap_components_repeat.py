"""Source-qualified native cleanup and evidence for one reader successor."""

import copy
import importlib.util
import json
from pathlib import Path

from .bootstrap_denial import verify_absence
from .bootstrap_recovery import collect, source_contract
from .bootstrap_revoked import acquisition_contract, expired, verify_cleanup_absence
from .provider_authority import require


def contract():
    path = (
        Path(__file__).resolve().parents[4]
        / "modules/gateway/src/shared/domain_bootstrap_components_repeat.py"
    )
    spec = importlib.util.spec_from_file_location(
        "bootstrap_reader_component_contract", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _qualify(
    enrollment,
    original,
    descriptor,
    session,
    read_snapshot,
    read_expiry,
    source_options,
    *,
    complete,
):
    from harness_jobs import settled_bootstrap_repeat as repeat

    before, expiry = read_snapshot(), read_expiry()
    expired(descriptor, expiry)
    require("attempt_extension" not in descriptor)
    closure = repeat.validate(descriptor["settled_bootstrap"])
    evidence = collect(enrollment, original, descriptor, session, **source_options)
    schema = contract()
    schema.validate_source(source_contract().qualified_source(evidence["source_image"]))
    row = repeat.journals_bound(closure, before["journals"])
    if source_options.get("provenance_assumption") is not None:
        source_options["provenance_assumption"].bind_journal(row)
    previous = repeat.retained_journals(closure)
    identity = schema.transition(
        row,
        previous[0],
        complete=row["revoked"] if not complete else True,
        grant_identity=acquisition_contract().journal_identity,
    )
    require(before["journal"] == row)
    require(identity["generation"] == before["revoked_bootstrap"]["current_generation"])
    from harness_jobs import bootstrap_provenance_assumption as assumption

    assumption.validate_owner(
        {
            **evidence,
            "evidence_kind": schema.KIND,
            "revoked_bootstrap": before["revoked_bootstrap"],
        }
    )
    require(before == read_snapshot() and expiry == read_expiry())
    return schema, evidence, before, row, identity, expiry


def qualify_cleanup(
    enrollment,
    original,
    descriptor,
    session,
    *,
    read_snapshot,
    read_expiry,
    **source_options,
):
    schema, evidence, before, _row, identity, _expiry = _qualify(
        enrollment,
        original,
        descriptor,
        session,
        read_snapshot,
        read_expiry,
        source_options,
        complete=False,
    )
    return {
        **identity,
        "evidence_kind": schema.KIND,
        "predecessor": before["revoked_bootstrap"]["predecessor"],
        "settled_bootstrap": evidence["settled_bootstrap"],
        "original_authority_expired": True,
        "issued_sessions_expired": True,
        **(
            {"provenance_assumption": evidence["provenance_assumption"]}
            if "provenance_assumption" in evidence
            else {}
        ),
    }


def cleanup_revalidator(qualification, descriptor, *, read_snapshot, read_expiry):
    """Keep the qualified starting point immutable while proving forward cleanup.

    The snapshot reader retains the native registration reservation until cleanup
    succeeds and accepts only this current generation's revocation progress.
    Every callback reads expiry, both journals and expiry again; no result cache
    supplies current authority. Native cleanup independently locks/checks progress.
    """
    from harness_jobs import settled_bootstrap_repeat as repeat

    expected = copy.deepcopy(qualification)
    closure = repeat.validate(expected["settled_bootstrap"])
    plan, initial = expected["retained_plan"], expected["retained_progress"]
    keys = {g["key"] for g in plan["grants"]}
    markers = {
        k: v for k, v in initial.items() if k not in keys | {"phase", "complete"}
    }

    def revalidate():
        first = read_expiry()
        expired(descriptor, first)
        snapshot = read_snapshot()
        row = repeat.journals_bound(closure, snapshot["journals"])
        require(
            all(
                row[k] == expected[k]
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
        require(json.loads(row["plan_json"]) == plan)
        progress = json.loads(row["progress_json"])
        require(progress["phase"] in {"revoking", "revoked"})
        complete = progress["phase"] == "revoked"
        require(
            row["revoked"] is complete
            and (not complete or progress.get("complete") is True)
        )
        require(
            set(progress)
            == keys | set(markers) | {"phase"} | ({"complete"} if complete else set())
        )
        require(all(progress[k] == v for k, v in markers.items()))
        for key in keys:
            before, after = initial[key], progress[key]
            require(
                set(after) == set(before)
                and after.get("identity") == before.get("identity")
            )
            allowed = (
                {before["phase"]}
                if before["phase"] in {"adopted", "revoked"}
                else {before["phase"], "revoke_intent", "revoked"}
            )
            require(after["phase"] in allowed)
            require(
                not complete
                or key == "workspace-namespace"
                or after["phase"] == "revoked"
            )
        require(first == read_expiry())
        return copy.deepcopy(expected)

    revalidate()
    return revalidate


def collect_components(
    enrollment,
    original,
    descriptor,
    session,
    *,
    read_snapshot,
    read_expiry,
    **source_options,
):
    from harness_jobs import settled_bootstrap_repeat as repeat

    schema, evidence, before, row, identity, expiry = _qualify(
        enrollment,
        original,
        descriptor,
        session,
        read_snapshot,
        read_expiry,
        source_options,
        complete=True,
    )
    evidence.update(
        evidence_kind=schema.KIND, revoked_bootstrap=before["revoked_bootstrap"]
    )
    require(
        schema.validate(
            evidence,
            grant_identity=acquisition_contract().journal_identity,
            repeat_contract=repeat,
        )
        == identity
    )
    eks = session.client("eks", region_name=enrollment["authority"]["region"])
    verify_absence(
        eks,
        json.loads(row["plan_json"]),
        cluster_name=row["cluster_arn"].split("/")[-1],
    )
    verify_cleanup_absence(session, row)
    require(before == read_snapshot() and expiry == read_expiry())
    return evidence
