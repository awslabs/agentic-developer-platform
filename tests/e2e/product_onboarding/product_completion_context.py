"""Publish the provider-bound workflow context from the accepted Product contract."""

from __future__ import annotations

import os
import re
from pathlib import Path

from src.orchestration.delivery_contract import DeliveryContract
from src.orchestration.deployment_workflow_provider import WorkflowContext
from tests.e2e.product_onboarding.product_completion_regression import guard_engine
from tests.e2e.product_onboarding.product_completion_release import _write


def publish_context(environment, root):
    root = Path(root)
    guard_engine(environment, root / "engine-authorization.json")
    serialized = environment["PRODUCT_ACCEPTED_CONTRACT_JSON"]
    if len(serialized.encode()) > 65536:
        raise ValueError("Product contract exceeds the bounded context input")
    contract = DeliveryContract.model_validate_json(serialized)
    expected_inputs = {
        "environment": "dev",
        "suite": "product-profile",
        "max_parallel": "8",
    }
    region = environment["PRODUCT_TARGET_REGION"]
    if (
        contract.digest != environment["ADP_CONTRACT_DIGEST"]
        or contract.definition_revision != environment["ADP_DEFINITION_REVISION"]
        or contract.baseline_revision != environment["ADP_SOURCE_REVISION"]
        or contract.job_mutation_role_arn != environment["PRODUCT_MUTATION_ROLE_ARN"]
        or contract.workflow_inputs != expected_inputs
        or not re.fullmatch(r"[a-z0-9-]{3,64}", region)
    ):
        raise ValueError("Product context differs from the accepted delivery contract")
    context = WorkflowContext(
        schema_version=1,
        repository_id=int(environment["GITHUB_REPOSITORY_ID"]),
        run_id=int(environment["GITHUB_RUN_ID"]),
        run_attempt=int(environment["GITHUB_RUN_ATTEMPT"]),
        workflow_path=".github/workflows/product-profile-regression.yml",
        workflow_revision=environment["ADP_DEFINITION_REVISION"],
        source_revision=environment["ADP_SOURCE_REVISION"],
        account_id=environment["PRODUCT_DELIVERY_ROLE_ARN"].split(":")[4],
        region=region,
        resource_kind=contract.resource_kind,
        resource_id=contract.resource_id,
        inputs={**expected_inputs, "adp_contract_digest": contract.digest},
        correlation=environment["ADP_CORRELATION"],
    )
    _write(contract.model_dump(mode="json"), root / "delivery-contract.json")
    _write(context.model_dump(mode="json"), root / "workflow-context.json")
    _write(context.model_dump(mode="json"), root / "deployment-context.json")
    return context


if __name__ == "__main__":
    publish_context(
        os.environ, Path(os.environ["RUNNER_TEMP"]) / "product-profile-regression"
    )
