"""Reuse Product evidence for DevOps suggestions without admitting native work."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.l5_devops_workloads import suggested_workload
from src.products.models import ProductSourceBinding
from tests.products.test_l5_devops_setup_activation import api_setup as api_setup
from tests.products.test_l5_devops_setup_activation import l5_owner as l5_owner

__all__ = ["api_setup", "l5_owner"]


async def test_options_reuse_verified_product_target_without_provider_writes(test_client, api_setup):
    result = await test_client.get(api_setup.path + "/configuration/options")
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["profile_targets"] == [
        {
            "account_id": "123456789012",
            "region": "us-east-1",
            "label": "Dedicated fixture",
            "connection_ref": body["connections"][0],
            "environment_ref": body["sources"][0],
        }
    ]
    assert api_setup.messages == []
    api_setup.native.create_agent_space.assert_not_called()


@pytest.mark.parametrize("fault", ["expired", "wrong_account", "wrong_region", "wrong_revision"])
async def test_options_do_not_suggest_unverified_target(test_client, db_session, api_setup, fault):
    binding = await db_session.scalar(
        select(ProductSourceBinding).where(
            ProductSourceBinding.project_id == api_setup.fixture.project_id,
            ProductSourceBinding.kind == "environment",
        )
    )
    observed = deepcopy(binding.observed)
    if fault == "expired":
        observed["stale_after"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    else:
        field, value = {
            "wrong_account": ("account_id", "000000000000"),
            "wrong_region": ("regions", ["us-west-2"]),
            "wrong_revision": ("source_revision", "old"),
        }[fault]
        observed["verified_environment"][field] = value
    binding.observed = observed
    await db_session.commit()
    result = await test_client.get(api_setup.path + "/configuration/options")
    assert result.status_code == 200, result.text
    assert result.json()["profile_targets"] == []


def test_workload_suggestion_requires_one_workload_and_matching_log_tags():
    service = {"arn": "arn:aws:ecs:us-east-1:123456789012:service/app/web", "kind": "ecs", "workload": "web"}
    logs = {"arn": "arn:aws:logs:us-east-1:123456789012:log-group:/ecs/web", "kind": "logs", "workload": "web"}
    assert suggested_workload([service, logs]) == {
        "workload_kind": "ecs",
        "resource_arn": service["arn"],
        "telemetry_arn": logs["arn"] + ":*",
        "manage_role": True,
    }
    assert suggested_workload([service, {**logs, "workload": "other"}]) is None
    assert suggested_workload([{**service, "workload": None}, logs]) is None
    assert suggested_workload([service, logs, {**service, "arn": service["arn"] + "-other"}]) is None
    assert suggested_workload([service, logs, {**logs, "arn": logs["arn"] + "-other"}]) is None
