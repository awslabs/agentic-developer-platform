"""The installer accepts the capacity release and refuses incompatible schema heads."""

import pytest

from installation.config import Refusal, validate


def test_installer_accepts_current_capacity_release(environment, release):
    assert release["schema"]["observed"]["head"] == "065_capacity_requests"
    validate(environment, release)


@pytest.mark.parametrize(
    "head", ["064_serving_result_delivery", "066_unrecognized", None]
)
def test_installer_refuses_schema_without_capacity_contract(environment, release, head):
    release["schema"]["observed"]["head"] = head
    with pytest.raises(Refusal, match="release schema.*capacity authorization"):
        validate(environment, release)
