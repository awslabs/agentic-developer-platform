from types import SimpleNamespace
import pytest
from l5_services.devops.gitlab_provider import (
    GitlabProviderError, target_url, repository_configuration, registration_spec,
    register, read_registration, read_association, review_capabilities,
)


def selection():
    config = repository_configuration({"record_id": "31"}, {
        "id": 31, "path_with_namespace": "team/service", "web_url": "https://gitlab.example/team/service",
    }, "https://gitlab.example")
    return registration_spec({"tenant_id": "tenant", "product_id": "product", "project_id": "project", "binding_id": "binding"},
                             config, "https://gitlab.example", "dedicated-credential")


@pytest.mark.parametrize("url", ["https://gitlab.example/gitlab", "http://gitlab.example", "https://owner:token@gitlab.example",
                                 "https://gitlab.example?token=x", "https://gitlab.example/#secret"])
def test_native_origin_never_silently_discards_a_path_or_secret(url):
    with pytest.raises(GitlabProviderError, match="root_endpoint_required"):
        target_url(url)


def test_registration_never_contains_token_in_its_durable_spec_or_receipt():
    spec = selection()
    calls = []
    def submit(**kwargs):
        calls.append(kwargs)
        return {"serviceId": "native-service"}
    result = register(SimpleNamespace(register_service=submit), spec, token="dedicated-secret")
    assert calls[0]["serviceDetails"] == {"gitlab": {"targetUrl": "https://gitlab.example", "tokenType": "personal", "tokenValue": "dedicated-secret"}}
    assert "dedicated-secret" not in str(spec) + str(result)
    assert len(calls) == 1


def test_registration_failure_is_not_retried():
    calls = []
    def submit(**kwargs):
        calls.append(kwargs)
        raise TimeoutError()
    with pytest.raises(TimeoutError):
        register(SimpleNamespace(register_service=submit), selection(), token="dedicated-secret")
    assert len(calls) == 1


def test_service_and_association_readbacks_reject_wrong_repository_and_automation():
    spec = selection()
    service = {"serviceId": "service", "serviceType": "gitlab", "name": spec["name"],
               "additionalServiceDetails": {"gitlab": {"targetUrl": spec["target_url"], "tokenType": "personal"}}}
    native = SimpleNamespace(get_service=lambda **_: {"service": service})
    assert read_registration(native, spec, "service") == service
    service["name"] = "other-product"
    with pytest.raises(GitlabProviderError, match="readback_mismatch"):
        read_registration(native, spec, "service")
    association = {"agentSpaceId": "space", "serviceId": "service", "associationId": "association", "status": "valid",
                   "configuration": {"gitlab": spec["repository"]}, "capabilities": review_capabilities()}
    native = SimpleNamespace(get_association=lambda **_: {"association": association})
    assert read_association(native, "space", "service", "association", spec["repository"]) == association
    association["capabilities"]["RELEASE_READINESS_REVIEW"]["enabled"] = True
    with pytest.raises(GitlabProviderError, match="readback_mismatch"):
        read_association(native, "space", "service", "association", spec["repository"])


def test_project_identity_is_bound_to_native_owner_readback():
    with pytest.raises(GitlabProviderError, match="repository_unverified"):
        repository_configuration({"record_id": "31"}, {"id": 32, "path_with_namespace": "team/service",
                                 "web_url": "https://gitlab.example/team/service"}, "https://gitlab.example")


def test_independent_root_endpoint_requires_same_authenticated_project_readback():
    project = {"id": 31, "path_with_namespace": "team/service", "web_url": "https://portal.example/gitlab/team/service",
               "http_url_to_repo": "https://portal.example/gitlab/team/service.git", "namespace": {"id": 21}}
    expected = repository_configuration({"record_id": "31"}, project, "https://portal.example/gitlab",
                                         native_endpoint="https://integration.example", native_project=dict(project))
    assert expected["instanceIdentifier"] == "integration.example"
    with pytest.raises(GitlabProviderError, match="endpoint_identity_unverified"):
        repository_configuration({"record_id": "31"}, project, "https://portal.example/gitlab",
                                 native_endpoint="https://foreign.example", native_project={**project, "id": 99})
