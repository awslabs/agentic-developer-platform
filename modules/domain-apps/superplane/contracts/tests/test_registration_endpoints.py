"""EKS returns uppercase DNS labels; retain that identity without weakening origins."""

import pytest

from installation.controller_profiles import valid_registration_binding
from superplane_contracts.registered_profiles import REGISTRATION_FIELDS, valid_binding


@pytest.mark.parametrize("validator", [valid_binding, valid_registration_binding])
@pytest.mark.parametrize(
    "endpoint,allowed",
    [
        ("https://ABCDEF.gr7.us-east-1.eks.amazonaws.com", True),
        ("https://abcdef.gr7.us-east-1.eks.amazonaws.com", True),
        ("https://ABCDEF.gr7.us-east-1.eks.amazonaws.com/", True),
        ("http://ABCDEF.gr7.us-east-1.eks.amazonaws.com", False),
        ("https://user@ABCDEF.gr7.us-east-1.eks.amazonaws.com", False),
        ("https://ABCDEF.gr7.us-east-1.eks.amazonaws.com:443", False),
        ("https://ABCDEF.gr7.us-east-1.eks.amazonaws.com/path", False),
        ("https://ABCDEF.gr7.us-east-1.eks.amazonaws.com?query=yes", False),
    ],
)
def test_eks_dns_case_keeps_exact_binding(validator, endpoint, allowed):
    binding = {
        **dict.fromkeys(REGISTRATION_FIELDS, "example"),
        "aws_account_id": "444455556666",
        "region": "us-east-1",
        "role_arn": "arn:aws:iam::444455556666:role/example",
        "cluster_arn": "arn:aws:eks:us-east-1:444455556666:cluster/example",
        "endpoint": endpoint,
    }
    assert validator(binding) is allowed
    assert binding["endpoint"] == endpoint
