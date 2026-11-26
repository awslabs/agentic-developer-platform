import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from src.gitlab.ci_identity import AUDIENCE, job_identity

INSTANCE = "https://gitlab.example.test/gitlab"


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def claims():
    now = int(time.time())
    return dict(
        iss=INSTANCE,
        aud=AUDIENCE,
        iat=now,
        nbf=now,
        exp=now + 900,
        sub="customized-subject",
        jti="job-token",
        job_project_id="12",
        job_project_path="group/repository",
        job_namespace_id="5",
        project_id="12",
        job_id="99",
        pipeline_id="20",
        user_id="7",
        sha="a" * 40,
        ref="main",
        ref_type="branch",
        ref_protected="true",
        pipeline_source="push",
        environment="Dev",
        environment_action="start",
        environment_protected="false",
    )


async def validate(key, payload, *, headers=None, status=200, keys=None):
    token = jwt.encode(payload, key, algorithm="RS256", headers={"kid": "current", **(headers or {})})
    jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": "current", "use": "sig"}
    requests = []

    def reply(request):
        requests.append(str(request.url))
        return httpx.Response(status, json={"keys": keys if keys is not None else [jwk]}, headers={"Location": "https://foreign.test/keys"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        result = await job_identity(token, instance=INSTANCE, client=client)
    assert requests == [INSTANCE + "/oauth/discovery/keys"]
    return result


async def test_real_signature_and_immutable_project_identity(key):
    result = await validate(key, claims())
    assert (result.project_id, result.job_id, result.environment) == (12, 99, "Dev")
    assert result.protected and not result.environment_protected
    assert result.run_id == (await validate(key, {**claims(), "jti": "renewal"})).run_id


@pytest.mark.parametrize(
    "change",
    [
        {"iss": "https://foreign.test"},
        {"aud": "human-login"},
        {"exp": 1},
        {"iat": lambda now: now + 1000},
        {"sha": "a" * 41},
        {"job_project_id": True},
        {"job_project_path": "group/../repository"},
        {"job_namespace_id": ""},
        {"ref_protected": "yes"},
        {"environment": "Dev\n"},
        {"exp": lambda now: now + 172800},
    ],
)
async def test_invalid_signed_claims_refused(key, change):
    payload = claims()
    # Collection can precede execution by many minutes in the coverage shards.
    # Keep invalid relative timestamps tied to this token's actual issue time.
    change = {name: value(payload["iat"]) if callable(value) else value for name, value in change.items()}
    with pytest.raises(HTTPException) as error:
        await validate(key, {**payload, **change})
    assert error.value.status_code == 403


@pytest.mark.parametrize(
    "headers", [{"jku": "https://foreign.test/keys"}, {"jwk": {}}, {"x5u": "https://foreign.test"}, {"crit": []}, {"kid": "unknown"}]
)
async def test_token_cannot_choose_verification_material(key, headers):
    with pytest.raises(HTTPException):
        await validate(key, claims(), headers=headers)


@pytest.mark.parametrize("status", [302, 404, 500])
async def test_key_errors_and_redirects_fail_closed(key, status):
    with pytest.raises(HTTPException):
        await validate(key, claims(), status=status)


async def test_wrong_signature_and_duplicate_key_id_refused(key):
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(foreign.public_key())), "kid": "current"}
    for keys in ([jwk], [jwk, jwk]):
        with pytest.raises(HTTPException):
            await validate(key, claims(), keys=keys)
