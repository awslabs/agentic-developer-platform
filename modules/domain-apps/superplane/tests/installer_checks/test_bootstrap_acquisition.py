"""Fresh retry evidence refuses any surviving disposable cleanup principal."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from installation.bootstrap_revoked import acquisition_contract, verify_cleanup_absence


@pytest.mark.parametrize(
    "fault", [None, "role-present", "entry-present", "denied", "timeout"]
)
def test_cleanup_identity_must_be_positively_absent(fault):
    iam, eks = Mock(), Mock()
    iam.get_role.side_effect = ClientError(
        {"Error": {"Code": "NoSuchEntity"}}, "GetRole"
    )
    eks.describe_access_entry.side_effect = ClientError(
        {"Error": {"Code": "ResourceNotFoundException"}}, "DescribeAccessEntry"
    )
    if fault == "role-present":
        iam.get_role.side_effect = None
    elif fault == "entry-present":
        eks.describe_access_entry.side_effect = None
    elif fault == "denied":
        eks.describe_access_entry.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException"}}, "DescribeAccessEntry"
        )
    elif fault == "timeout":
        eks.describe_access_entry.side_effect = TimeoutError()
    session = SimpleNamespace(
        client=lambda service, **_: iam if service == "iam" else eks
    )
    row = {
        "generation": "a" * 64,
        "cluster_arn": "arn:aws:eks:us-west-2:123456789012:cluster/original",
    }
    if fault:
        with pytest.raises((ValueError, TimeoutError)):
            verify_cleanup_absence(session, row)
    else:
        verify_cleanup_absence(session, row)
        iam.get_role.assert_called_once_with(
            RoleName="sp-acquisition-cleanup-" + "a" * 24
        )
        eks.describe_access_entry.assert_called_once_with(
            clusterName="original",
            principalArn="arn:aws:iam::123456789012:role/sp-acquisition-cleanup-"
            + "a" * 24,
        )


@pytest.mark.parametrize("length", [14, 17, 18, 25])
@pytest.mark.parametrize("qualified_cleanup", [False, True])
def test_retirement_grants_require_the_additional_source_qualification(length, qualified_cleanup):
    source = {"acquisition_prefix": True, "hashes": {}}
    if qualified_cleanup:
        source.update(cleanup_acquisition_prefix=True)
        source["hashes"]["workspace_bootstrap/superplane_bootstrap/retirement_fence.py"] = "a" * 64
    identity = {"acquisition_prefix": [{}] * length}
    validate = acquisition_contract().validate_source_prefix
    if length > 17 and not qualified_cleanup:
        with pytest.raises(ValueError):
            validate(source, identity)
    else:
        validate(source, identity)
