"""Kubernetes discovery metadata does not establish workload authority."""

import pytest

from l5_services.adapters.transform.isolation_probe import KUBERNETES_DISCOVERY, credential_environment


def test_default_api_service_discovery_is_not_a_credential():
    assert not credential_environment(dict.fromkeys(KUBERNETES_DISCOVERY, "discovery-only"))


@pytest.mark.parametrize("name", ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_WEB_IDENTITY_TOKEN_FILE", "ADP_TOKEN",
    "KUBERNETES_TOKEN", "KUBERNETES_SERVICE_ACCOUNT_TOKEN", "KUBECONFIG", "aws_session_token"])
def test_credential_environment_is_rejected_even_beside_discovery_metadata(name):
    assert credential_environment({**dict.fromkeys(KUBERNETES_DISCOVERY, "discovery-only"), name: "private-fixture"})
