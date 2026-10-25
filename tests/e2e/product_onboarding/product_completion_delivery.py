"""Publish a Product delivery artifact from one verified live inventory attempt."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from tests.e2e.product_onboarding.product_completion_regression import required_checks
from tests.e2e.product_onboarding.product_completion_runner import (
    required_cases,
    run_inventory,
)


def _private_file(root, path):
    if not isinstance(path, (str, Path)):
        raise TypeError("Attempt evidence file is missing")
    file = Path(path)
    if (
        not file.is_absolute()
        or file.is_symlink()
        or not file.is_file()
        or not file.resolve().is_relative_to(root)
    ):
        raise ValueError("Attempt evidence file is missing or outside its owner")
    details = file.stat()
    if (
        details.st_uid != os.getuid()
        or stat.S_IMODE(details.st_mode) != 0o600
        or not 0 < details.st_size <= 1024 * 1024
    ):
        raise ValueError("Attempt evidence file is not private and bounded")
    return file


def _record(root, path):
    return json.loads(
        _private_file(root, path).read_text(),
        parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Invalid JSON")),
    )


def _reference(root, file):
    return "evidence/" + file.relative_to(root).as_posix()


def _create(path, content):
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w") as destination:
        destination.write(json.dumps(content, sort_keys=True, separators=(",", ":")))


def publish_inventory(evidence_root, *, context, contract, component):
    """Execute the real runner, then emit only complete, owned attempt evidence."""
    from src.orchestration.delivery_contract import (
        WorkflowDeliveryEvidence,
        verify_delivery_evidence,
    )

    root = Path(evidence_root)
    cases = required_cases()
    workflow_identity = {
        "GITHUB_REPOSITORY_ID": str(context.repository_id),
        "GITHUB_RUN_ID": str(context.run_id),
        "GITHUB_RUN_ATTEMPT": str(context.run_attempt),
        "PRODUCT_EXPECTED_REVISION": context.source_revision,
        "PRODUCT_BROWSER_WORKFLOW_REVISION": context.workflow_revision,
        "PRODUCT_CORRELATION": context.correlation,
    }
    if any(os.environ.get(key) != value for key, value in workflow_identity.items()):
        raise ValueError("Product delivery context differs from the running workflow")
    if not context.correlation:
        raise ValueError("Product delivery needs a correlated workflow attempt")
    if (
        not root.is_absolute()
        or root.is_symlink()
        or not root.is_dir()
        or root.stat().st_uid != os.getuid()
        or stat.S_IMODE(root.stat().st_mode) != 0o700
    ):
        raise ValueError("Product delivery needs a private attempt directory")
    if (
        set(contract.required_checks) != set(required_checks())
        or set(cases) != set(required_checks())
        or not contract.cleanup_required
        or context.inputs.get("adp_contract_digest") != contract.digest
        or (context.resource_kind, context.resource_id)
        != (contract.resource_kind, contract.resource_id)
    ):
        raise ValueError("Product delivery contract differs from the pinned attempt")
    from tests.e2e.product_onboarding.product_completion_context import (
        verify_contract_pins,
    )

    verify_contract_pins(contract, {
        "ADP_SOURCE_REVISION": context.source_revision,
        "ADP_DEFINITION_REVISION": context.workflow_revision,
        "GITHUB_WORKFLOW_REF": f"aws-e/adp/{context.workflow_path}@refs/heads/main",
    })
    destination = root / "delivery.json"
    if destination.exists() or destination.is_symlink():
        raise ValueError("Delivery evidence already exists for this attempt")

    results = run_inventory(root)
    if set(results) != set(cases):
        raise ValueError("Product delivery has missing or unexpected cases")
    checks = []
    summaries = {}
    for check_id, spec in cases.items():
        selected = results[check_id]
        selectors = (*spec.producers, *((spec.validator,) if spec.validator else ()))
        if (
            not isinstance(selected, list)
            or any(not isinstance(item, dict) for item in selected)
            or [item.get("selector") for item in selected] != list(selectors)
        ):
            raise ValueError(f"{check_id} has incomplete or unexpected selectors")
        observations = []
        for item in selected:
            if item.get("status") != "passed":
                raise ValueError(f"{check_id} was not passed")
            report = _private_file(root, item.get("report_path"))
            if (
                report.parent != root / check_id
                and not (
                    item["selector"].startswith("case:")
                    and report.parent == root / "test-results"
                )
                and not (
                    check_id.startswith("issue-8250-")
                    and report.parent == root / "issue-8250-ac-01"
                )
                and not (
                    check_id.startswith("issue-8273-")
                    and report.parent == root / "issue-8273-ac-01"
                )
                and not (
                    check_id.startswith(("issue-8252-", "issue-8258-", "issue-8268-"))
                    and report.parent == root / f"{check_id.rsplit('-', 2)[0]}-ac-01"
                )
            ):
                raise ValueError(f"{check_id} report belongs to another fixture")
            if hashlib.sha256(report.read_bytes()).hexdigest() != item.get(
                "report_sha256"
            ):
                raise ValueError(f"{check_id} report changed after execution")
            if item["selector"].startswith("case:"):
                if (
                    item.get("run_id")
                    != f"product-{context.run_id}-{context.run_attempt}"
                ):
                    raise ValueError(
                        f"{check_id} CLI result belongs to another attempt"
                    )
            elif (
                not isinstance(item.get("tests"), int)
                or item["tests"] < 1
                or not item.get("command")
            ):
                raise ValueError(f"{check_id} did not execute its selected command")
            observations.append(
                {
                    "selector": item["selector"],
                    "report": _reference(root, report),
                    "sha256": item["report_sha256"],
                    **({"command": item["command"]} if "command" in item else {}),
                }
            )
        cleanup = _record(root, root / check_id / "cleanup.json")
        if not isinstance(cleanup, dict) or cleanup != {
            "check_id": check_id,
            "run_id": context.run_id,
            "run_attempt": context.run_attempt,
            "source_revision": context.source_revision,
            "verified": True,
        }:
            raise ValueError(f"{check_id} cleanup is not verified for this attempt")
        summaries[check_id] = {
            "case": check_id,
            "fixture_owner": spec.fixture_owner,
            "observations": observations,
            "cleanup": _reference(root, root / check_id / "cleanup.json"),
        }
        checks.append(
            {
                "id": check_id,
                "outcome": "passed",
                "evidence_ref": _reference(root, root / check_id / "result.json"),
            }
        )

    artifact = WorkflowDeliveryEvidence(
        **context.model_dump(exclude={"schema_version", "inputs"}),
        schema_version=2,
        contract_digest=contract.digest,
        actual_revision=context.source_revision,
        component=component,
        checks=checks,
        cleanup="passed",
        produced_at=datetime.now(UTC),
    )
    verify_delivery_evidence(
        artifact,
        contract=contract,
        context=context,
        component=component,
        digest=hashlib.sha256(artifact.model_dump_json().encode()).hexdigest(),
        reference="evidence/delivery.json",
    )
    for check_id, summary in summaries.items():
        _create(root / check_id / "result.json", summary)
    _create(destination, artifact.model_dump(mode="json"))
    return destination


def main():
    from src.orchestration.delivery_contract import DeliveryContract
    from src.orchestration.deployment_workflow_provider import WorkflowContext

    parser = argparse.ArgumentParser(
        description="Run and publish pinned Product regression evidence"
    )
    parser.add_argument("attempt", type=Path)
    parser.add_argument("context", type=Path)
    parser.add_argument("contract", type=Path)
    parser.add_argument("component")
    args = parser.parse_args()
    context = WorkflowContext.model_validate_json(args.context.read_text())
    contract = DeliveryContract.model_validate_json(args.contract.read_text())
    print(
        publish_inventory(
            args.attempt, context=context, contract=contract, component=args.component
        )
    )


if __name__ == "__main__":
    main()
