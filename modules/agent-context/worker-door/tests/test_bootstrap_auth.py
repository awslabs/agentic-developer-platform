"""Use the gateway master's IAM login without reading or exposing credentials."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import boto3
import psycopg2
import pytest


ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("door_bootstrap_auth", ROOT / "modules/agent-context/door/bootstrap.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
TOKEN = "fixture-iam-token-never-log"


@pytest.fixture
def runtime(monkeypatch):
    for key, value in {
        "AWS_REGION": "us-east-1", "DB_HOST": "database.example.test",
        "RDS_MASTER_USERNAME": "fixture_master", "DB_NAME": "agent_context",
        "DB_USER": "agent_context_door", "DOOR_DATABASE_OWNER": "adp:fixture:door",
        # An old environment overlay must never restore password authentication.
        "RDS_MASTER_SECRET_ARN": "unused-legacy-secret",
    }.items():
        monkeypatch.setenv(key, value)
    calls = []

    def token(**kwargs):
        calls.append(("token", kwargs))
        return TOKEN

    def client(service, **kwargs):
        assert service == "rds", "The gateway master's password cannot authenticate after rds_iam is granted"
        assert kwargs == {"region_name": "us-east-1"}
        return SimpleNamespace(generate_db_auth_token=token)

    connection = SimpleNamespace(close=lambda: calls.append(("close", None)))

    def connect(**kwargs):
        calls.append(("connect", kwargs))
        return connection

    def bootstrap(actual, **kwargs):
        assert actual is connection
        calls.append(("bootstrap", kwargs))

    monkeypatch.setattr(boto3, "client", client)
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(module, "bootstrap", bootstrap)
    return calls


def test_bootstrap_uses_exact_master_iam_token_and_verified_tls(runtime, capsys):
    module.main()
    assert runtime == [
        ("token", {"DBHostname": "database.example.test", "Port": 5432,
                   "DBUsername": "fixture_master", "Region": "us-east-1"}),
        ("connect", {"host": "database.example.test", "port": 5432, "dbname": "postgres",
                     "user": "fixture_master", "password": TOKEN, "sslmode": "verify-full",
                     "sslrootcert": "/etc/ssl/certs/rds-global-bundle.pem", "connect_timeout": 15}),
        ("bootstrap", {"database": "agent_context", "role": "agent_context_door", "owner": "adp:fixture:door"}),
        ("close", None),
    ]
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err


@pytest.mark.parametrize("stage", ["connect", "bootstrap"])
def test_failure_never_logs_token_or_connection_arguments(runtime, monkeypatch, capsys, stage):
    def failure(*args, **kwargs):
        raise psycopg2.OperationalError("private connection arguments " + TOKEN)

    if stage == "connect":
        monkeypatch.setattr(psycopg2, "connect", failure)
    else:
        monkeypatch.setattr(module, "bootstrap", failure)
    assert module.run() == 1
    output = capsys.readouterr()
    assert output.err == "Door database bootstrap failed: OperationalError\n"
    assert TOKEN not in output.out + output.err
    assert "private connection arguments" not in output.out + output.err
    assert (("close", None) in runtime) == (stage == "bootstrap")
