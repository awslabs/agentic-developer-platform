"""Untrusted GitHub text cannot enter durable/public publication diagnostics."""

import json

import httpx
import pytest
from pydantic import ValidationError

from src.agentauth.github_provider import ProviderFailure, ProviderRequestError, WorkflowPermissionRequiredError
from src.agentauth.github_response_diagnostics import GitHubResponseDiagnostic, response_diagnostic
from src.agentauth.task_publication_diagnostics import PublicationDiagnostic, failure_diagnostic
from tests.agentauth.test_task_publication_diagnostics import failed_call

REQUEST_ID = "ABCD:12345:ABCDEF:12345678:ABCDEF12"
TOKEN = "ghs_untrusted_credential_echo"


async def test_ref403_retains_only_validated_response_hints_without_inferring_workflow_authority():
    error = await failed_call(
        httpx.Response(
            403,
            json={"message": "Resource not accessible by integration", "errors": [TOKEN], "documentation_url": "https://private.invalid/" + TOKEN},
            headers={
                "X-GitHub-Request-Id": REQUEST_ID,
                "X-Accepted-GitHub-Permissions": "contents=write, workflows=write; contents=write",
                "Authorization": "Bearer " + TOKEN,
                "X-OAuth-Scopes": TOKEN,
            },
        )
    )
    assert not isinstance(error, WorkflowPermissionRequiredError)
    diagnostic = failure_diagnostic(error)
    assert diagnostic == {
        "stage": "ref_create",
        "category": "refused",
        "http_status": 403,
        "response": {
            "request_id": REQUEST_ID,
            "accepted_permissions": "contents=write;contents=write,workflows=write",
            "reason": "resource_not_accessible_by_integration",
        },
    }
    assert TOKEN not in json.dumps(diagnostic) + str(error) + repr(error.failure)
    assert "private.invalid" not in json.dumps(diagnostic)


@pytest.mark.parametrize("second_permission", ["workflows=write", "contents=read"])
async def test_duplicate_headers_cannot_supply_an_ambiguous_request_id_or_new_authority(second_permission):
    error = await failed_call(
        httpx.Response(
            403,
            json={"message": "Resource not accessible by integration"},
            headers=[
                ("x-github-request-id", REQUEST_ID),
                ("x-github-request-id", "ABCD:1:2:3:4"),
                ("x-accepted-github-permissions", "contents=write"),
                ("x-accepted-github-permissions", second_permission),
            ],
        )
    )
    diagnostic = failure_diagnostic(error)
    assert not isinstance(error, WorkflowPermissionRequiredError)
    assert diagnostic["category"] == "refused"
    expected = {"reason": "resource_not_accessible_by_integration"}
    if second_permission == "workflows=write":
        expected["accepted_permissions"] = "contents=write,workflows=write"
    assert diagnostic["response"] == expected


@pytest.mark.parametrize(
    "message,reason",
    [
        ("Resource not accessible by integration", "resource_not_accessible_by_integration"),
        ("Resource not accessible by personal access token", "resource_not_accessible_by_personal_access_token"),
        ("Resource not accessible by integration " + TOKEN, None),
        (TOKEN + " Resource not accessible by integration", None),
        ("Resource not accessible by integration\n", None),
        ("resource not accessible by integration", None),
        ({"message": "Resource not accessible by integration"}, None),
        (["Resource not accessible by integration"], None),
        (None, None),
    ],
)
async def test_only_complete_official_messages_get_a_finite_reason(message, reason):
    error = await failed_call(httpx.Response(403, json={"message": message, "token": TOKEN}))
    diagnostic = failure_diagnostic(error)
    assert diagnostic["category"] == "refused"
    assert diagnostic.get("response", {}).get("reason") == reason
    assert TOKEN not in json.dumps(diagnostic)


@pytest.mark.parametrize(
    "status,category", [(401, "authentication_required"), (404, "not_found"), (422, "conflict"), (429, "rate_limited"), (503, "provider_unavailable")]
)
async def test_response_hints_preserve_existing_status_classification(status, category):
    error = await failed_call(
        httpx.Response(status, json={"message": "Resource not accessible by integration"}, headers={"x-github-request-id": REQUEST_ID})
    )
    assert failure_diagnostic(error) == {"stage": "ref_create", "category": category, "http_status": status, "response": {"request_id": REQUEST_ID}}


@pytest.mark.parametrize(
    "hint",
    [
        TOKEN,
        "contents=write," + TOKEN,
        "contents=write;" + TOKEN,
        "contents=write,contents=read",
        "contents=write,contents=write",
        "contents=admin",
        "unknown=read",
        "contents=write\n",
        "contents=write\r\nAuthorization: " + TOKEN,
        "contents=write;" * 4 + "contents=read",
        "contents=write" + " " * 513,
        ";contents=write",
        "contents=write,",
    ],
)
async def test_invalid_permission_header_is_discarded_in_full(hint):
    error = await failed_call(
        httpx.Response(403, json={"message": TOKEN}, headers={"x-github-request-id": REQUEST_ID, "x-accepted-github-permissions": hint})
    )
    assert failure_diagnostic(error) == {"stage": "ref_create", "category": "refused", "http_status": 403, "response": {"request_id": REQUEST_ID}}


@pytest.mark.parametrize(
    "request_id",
    [TOKEN, "Bearer " + TOKEN, "a" * 40, REQUEST_ID + "\n", REQUEST_ID + TOKEN, "ABCDEF:1:2:3:4", "ABCD:1:2:3:4:5", "ABCD:" + "1" * 9 + ":2:3:4"],
)
async def test_invalid_request_id_cannot_be_a_token_or_arbitrary_text(request_id):
    error = await failed_call(httpx.Response(403, json={"message": TOKEN}, headers={"x-github-request-id": request_id}))
    assert failure_diagnostic(error) == {"stage": "ref_create", "category": "refused", "http_status": 403}


@pytest.mark.parametrize(
    "body",
    [
        b"not json " + TOKEN.encode(),
        b"[]",
        b'"Resource not accessible by integration"',
        b"[" * 2000 + b"]" * 2000,
        json.dumps({"message": "Resource not accessible by integration", "echo": TOKEN * 1000}).encode(),
    ],
)
def test_bounded_body_parsing_never_copies_content(body):
    diagnostic = response_diagnostic(httpx.Response(403, content=body, headers={"x-github-request-id": REQUEST_ID}))
    assert diagnostic.model_dump() == {"request_id": REQUEST_ID}


@pytest.mark.parametrize(
    "response",
    [
        {"request_id": TOKEN},
        {"request_id": 123},
        {"accepted_permissions": "contents=write," + TOKEN},
        {"accepted_permissions": "workflows=write, contents=write"},
        {"accepted_permissions": ["contents=write"]},
        {"reason": TOKEN},
        {"reason": "resource_not_accessible_by_integration", "message": TOKEN},
        {"request_id": REQUEST_ID, "token": TOKEN},
        GitHubResponseDiagnostic.model_construct(request_id=TOKEN),
    ],
)
def test_persistence_and_public_projection_revalidate_nested_metadata(response):
    with pytest.raises(ValidationError):
        PublicationDiagnostic.model_validate({"stage": "ref_create", "category": "refused", "http_status": 403, "response": response})
    error = ProviderRequestError(TOKEN, failure=ProviderFailure("refused", 403, response))
    assert failure_diagnostic(error) == {"stage": "publication", "category": "unclassified", "http_status": None}


def test_historical_diagnostics_do_not_gain_invented_response_metadata():
    historical = {"stage": "ref_create", "category": "refused", "http_status": 403}
    assert PublicationDiagnostic.model_validate(historical).model_dump() == historical
