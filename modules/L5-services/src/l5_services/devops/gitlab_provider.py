"""AWS-documented GitLab registration requests and exact repository readback.

The caller owns the durable operation journal and its scoped credential lifecycle.
No helper retries a write or discovers a different account/space on failure.
"""
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit


class GitlabProviderError(ValueError):
    pass


def target_url(value: str) -> str:
    """AWS GitLabDetails accepts an HTTPS origin, not a relative URL root."""
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == "https" and parsed.hostname and not parsed.username
                 and not parsed.password and not parsed.query and not parsed.fragment
                 and parsed.path in ("", "/") and parsed.port in (None, 443)
                 and re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", parsed.hostname))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise GitlabProviderError("devops_gitlab_root_endpoint_required")
    return "https://" + parsed.hostname.lower()


def repository_configuration(reference, project, instance_url, *, native_endpoint=None, native_project=None):
    """Use the Product-authorized project, never a caller-supplied path alone."""
    # Product URLs can use a relative root. AWS's independent integration endpoint
    # must be supplied by the managed deployment, then read under the same token.
    parsed = urlsplit(instance_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.port not in (None, 443)):
        raise GitlabProviderError("devops_gitlab_repository_unverified")
    canonical = instance_url.rstrip("/")
    origin = target_url(native_endpoint or instance_url)
    project_id, path = str(project.get("id", "")), project.get("path_with_namespace")
    if (not re.fullmatch(r"[1-9][0-9]{0,19}", project_id)
            or reference.get("record_id") != project_id
            or not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", path)
            or project.get("web_url") != canonical + "/" + path):
        raise GitlabProviderError("devops_gitlab_repository_unverified")
    if origin != canonical:
        # The deployment binding authorizes the endpoint; this evidence proves
        # its current authenticated repository view matches the canonical one.
        if (not isinstance(native_project, dict)
                or any(native_project.get(key) != project.get(key) for key in
                       ("id", "path_with_namespace", "web_url", "http_url_to_repo", "namespace"))
                or not project.get("http_url_to_repo") or not isinstance(project.get("namespace"), dict)):
            raise GitlabProviderError("devops_gitlab_endpoint_identity_unverified")
    return {"projectId": project_id, "projectPath": path, "instanceIdentifier": urlsplit(origin).hostname}


def registration_spec(scope, configuration, instance_url, credential_id):
    """Return only non-secret, deterministic identity for the setup journal."""
    origin = target_url(instance_url)
    if (set(scope) != {"tenant_id", "product_id", "project_id", "binding_id"}
            or any(not isinstance(v, str) or not v for v in scope.values())
            or not isinstance(credential_id, str) or not credential_id
            or set(configuration) != {"projectId", "projectPath", "instanceIdentifier"}
            or configuration["instanceIdentifier"] != urlsplit(origin).hostname):
        raise GitlabProviderError("devops_gitlab_registration_scope_invalid")
    identity = {"scope": scope, "repository": configuration, "credential_id": credential_id, "target_url": origin}
    digest = sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {**identity, "name": "adp-devops-gitlab-" + digest[:32], "fingerprint": digest}


def register(native, spec, *, token):
    """Issue one original registration; never put its secret request in a receipt."""
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", token):
        raise GitlabProviderError("devops_gitlab_token_invalid")
    response = native.register_service(
        service="gitlab", name=spec["name"],
        serviceDetails={"gitlab": {"targetUrl": target_url(spec["target_url"]),
                                    "tokenType": "personal", "tokenValue": token}},
        tags={"adp-provider-purpose": "devops-code-risk", "adp-provider-fingerprint": spec["fingerprint"]})
    service_id = response.get("serviceId")
    if not isinstance(service_id, str) or not service_id:
        raise GitlabProviderError("devops_gitlab_registration_outcome_unknown")
    return {"service_id": service_id, "name": spec["name"], "fingerprint": spec["fingerprint"]}


def service_matches(service, spec):
    details = (service.get("additionalServiceDetails") or {}).get("gitlab") or {}
    return (service.get("serviceType") == "gitlab" and service.get("name") == spec["name"]
            and details.get("targetUrl", "").rstrip("/") == spec["target_url"]
            and details.get("tokenType") == "personal" and not details.get("groupId"))


def read_registration(native, spec, service_id):
    service = native.get_service(serviceId=service_id).get("service") or {}
    if service.get("serviceId") != service_id or not service_matches(service, spec):
        raise GitlabProviderError("devops_gitlab_registration_readback_mismatch")
    return service


def review_capabilities(*, automatic_review=False, verification_testing=True):
    if type(automatic_review) is not bool or type(verification_testing) is not bool:
        raise GitlabProviderError("devops_gitlab_review_selection_invalid")
    return {"RELEASE_READINESS_REVIEW": {"enabled": automatic_review},
            "RELEASE_READINESS_REVIEW_AUTOMATED_TESTING": {"enabled": verification_testing}}


def associate(native, space_id, service_id, configuration, *, automatic_review=False, verification_testing=True):
    """Issue one original association after the owner has authorized these switches."""
    result = native.associate_service(
        agentSpaceId=space_id, serviceId=service_id, configuration={"gitlab": configuration},
        capabilities=review_capabilities(automatic_review=automatic_review, verification_testing=verification_testing))
    association_id = (result.get("association") or {}).get("associationId")
    if not isinstance(association_id, str) or not association_id:
        raise GitlabProviderError("devops_gitlab_association_outcome_unknown")
    return association_id


def read_association(native, space_id, service_id, association_id, configuration, *,
                     automatic_review=False, verification_testing=True):
    observed = native.get_association(agentSpaceId=space_id, associationId=association_id).get("association") or {}
    expected = review_capabilities(automatic_review=automatic_review, verification_testing=verification_testing)
    if (observed.get("agentSpaceId") != space_id or observed.get("serviceId") != service_id
            or observed.get("associationId") != association_id or observed.get("status") != "valid"
            or observed.get("configuration") != {"gitlab": configuration}
            or observed.get("capabilities") != expected):
        raise GitlabProviderError("devops_gitlab_association_readback_mismatch")
    return observed
