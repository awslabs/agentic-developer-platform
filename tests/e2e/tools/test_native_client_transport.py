"""Start the real installed local proxy; never call a model or live Gateway."""

import base64
import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import pytest

from modules.tools.platform.scripts.native_test_session import (
    ApprovedReference,
    NativeSession,
    canonical,
)
from tests.e2e.tools import interpreter_operator_driver as operator
from tests.e2e.tools import native_client_transport as transport

CLI = Path(__file__).resolve().parents[3] / "modules/gateway/cli"


@pytest.fixture
def installation(tmp_path, monkeypatch):
    now = int(time.time())
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    installed = home / ".adp/bin/adp"
    installed.parent.mkdir(parents=True)
    names = (
        "adp",
        "adp-mcp.py",
        "adp_common.py",
        "adp_native_test.py",
        "adp_native_credential_handoff.py",
        "adp_deployments.py",
        "bg-gateway-proxy.py",
        "bg-cognito-auth.sh",
    )
    for name in names:
        shutil.copy(CLI / name, installed.parent / name)
    monkeypatch.setattr(
        transport, "source_file", lambda revision, name: (CLI / name).read_bytes()
    )
    reference = ApprovedReference(
        str(uuid4()),
        "tenant",
        str(uuid4()),
        "offline",
        "https://gateway.example.invalid",
        "a" * 40,
        "b" * 40,
        "42",
        "1",
    )
    token = (
        "e30."
        + base64.urlsafe_b64encode(
            json.dumps(
                {"sub": "offline", "custom:org_id": "tenant", "exp": now + 3600}
            ).encode()
        )
        .decode()
        .rstrip("=")
        + ".offline"
    )
    capability = "adpt1." + str(uuid4()) + "." + "s" * 43
    session = NativeSession(reference, token, capability, SimpleNamespace())
    value = {
        "version": 1,
        "reference": transport.asdict(reference),
        "access_token": token,
        "capability": capability,
        "started_at": now,
        "calls": [
            {
                "tool": "knowledge___search",
                "arguments_sha256": "a" * 64,
                "max_requests": 1,
            }
        ],
        "models": [
            {
                "model": "offline-model",
                "route": route,
                "max_requests": 2,
                "max_request_bytes": 65536,
                "max_output_tokens": 64,
                "max_response_bytes": 262144,
            }
            for route in ("/v1/messages", "/openai/v1/responses")
        ],
        "max_discoveries": 1,
    }
    private = tmp_path / "transport.json"
    private.write_text(json.dumps(value))
    private.chmod(0o600)
    config = home / ".bedrock-gateway"
    config.mkdir(mode=0o700)
    (config / "config.json").write_text(
        json.dumps({"gateway_url": reference.gateway_origin + "/api"})
    )
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "BG_CONFIG_DIR": str(config),
        "AWS_ACCESS_KEY_ID": "ambient-must-not-pass",
        "OPENAI_API_KEY": "ambient-must-not-pass",
    }
    return SimpleNamespace(
        installed=installed, env=env, session=session, private=private, home=home
    )


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_real_local_proxy_keeps_original_session_and_refuses_unplanned_model_before_upstream(
    installation, client
):
    f = installation
    identity = f.home / ("native-model-" + client) / "proxy.json"
    with transport.native_client_transport(
        f.installed, f.env, f.session, f.private, client=client, model="offline-model"
    ) as (launch, env):
        assert launch.client == client and launch.command[0] == (
            "claude" if client == "claude-code" else "codex"
        )
        assert "AWS_ACCESS_KEY_ID" not in env and "OPENAI_API_KEY" not in env
        assert f.session.token not in " ".join(
            launch.command
        ) and f.session.capability not in " ".join(launch.command)
        info = json.loads(identity.read_text())
        request = Request(
            "http://127.0.0.1:" + str(info["port"]) + "/openai/v1/responses",
            headers={
                "Authorization": "Bearer " + env["ADP_GATEWAY_DUMMY"],
                "Content-Type": "application/json",
            },
            data=b'{"model":"unplanned","input":"offline"}',
        )
        with pytest.raises(HTTPError) as failure:
            build_opener(ProxyHandler({})).open(request, timeout=3)
        assert failure.value.code == 403
        assert not (
            f.private.parent / f.session.reference.run_id / "attempts.json"
        ).exists()
    assert not identity.exists()


@pytest.mark.parametrize(
    "name", ["adp_native_test.py", "adp_native_credential_handoff.py"]
)
@pytest.mark.parametrize("damage", ["missing", "altered"])
def test_source_substitution_cannot_launch_a_native_proxy(
    installation, monkeypatch, name, damage
):
    f = installation
    path = f.installed.parent / name
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("unreviewed")
    monkeypatch.setattr(
        transport.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("unverified dependency launched proxy"),
    )
    failure = FileNotFoundError if damage == "missing" else ValueError
    with pytest.raises(failure):
        with transport.native_client_transport(
            f.installed,
            f.env,
            f.session,
            f.private,
            client="codex",
            model="offline-model",
        ):
            raise AssertionError("unreviewed client reached launch")
    assert not (f.home / "native-model-codex").exists()


@pytest.mark.parametrize("damage", ["missing", "altered"])
def test_operator_handoff_dependency_is_verified_before_mcp_or_request(
    installation, monkeypatch, damage
):
    f = installation
    # Explicit offline session document: no approval, credential or provider call.
    binding = {"execute_code": operator.CODE, "file_path": operator.FILE_PATH}
    reference = {
        "producer": "operator_local",
        "run_id": str(uuid4()),
        "tenant_id": "offline",
        "subject_id": "offline",
        "approval_revision": 1,
        "deployment_id": "offline",
        "gateway_origin": "https://gateway.example.invalid",
        "source_revision": "a" * 40,
        "contract_sha256": hashlib.sha256(canonical(binding)).hexdigest(),
    }
    f.private.write_text(
        json.dumps(
            {
                "version": 2,
                "reference": reference,
                "binding": binding,
                "started_at": int(time.time()),
                "access_token": "offline",
                "capability": "offline",
                "models": [],
                "max_discoveries": 1,
            }
        )
    )
    session = operator.OperatorLocalSession.read(f.private)
    monkeypatch.setattr(
        operator, "source_file", lambda revision, name: (CLI / name).read_bytes()
    )
    monkeypatch.setattr(
        operator,
        "MCPClient",
        lambda *args, **kwargs: pytest.fail("unverified dependency launched MCP"),
    )
    monkeypatch.setattr(
        operator,
        "request_json",
        lambda *args, **kwargs: pytest.fail("unverified dependency made a request"),
    )
    path = f.installed.parent / "adp_native_credential_handoff.py"
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("unreviewed")
    failure = FileNotFoundError if damage == "missing" else ValueError
    with pytest.raises(failure):
        operator.run_operator_interpreter(f.installed, f.env, session)
