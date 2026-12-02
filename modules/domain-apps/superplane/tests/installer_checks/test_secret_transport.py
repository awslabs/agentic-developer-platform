"""Credentials survive subprocess input without entering arguments or output."""

import hashlib
import io
import json
import sys

import boto3
import pytest
from botocore.stub import Stubber

from installation import runner
from installation.config import Refusal
from installation.database_preparation import create_secret_from_stdin
from installation.runner import Commands


def test_sdk_preserves_secret_and_only_outputs_identifiers(monkeypatch, capsys):
    value = 'private-value-with-quote"-and-newline\n'
    payload = {"Name": "adp/dev/superplane/database", "SecretString": value}
    client = boto3.client(
        "secretsmanager",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    response = {
        "ARN": "arn:aws:secretsmanager:us-east-1:879318057152:secret:test-123456",
        "Name": payload["Name"],
        "VersionId": "a" * 32,
    }
    with Stubber(client) as stub:
        stub.add_response("create_secret", response, payload)
        monkeypatch.setattr(boto3, "client", lambda *a, **kw: client)
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"region": "us-east-1", "payload": payload})),
        )
        create_secret_from_stdin()
        stub.assert_no_pending_responses()
    output = capsys.readouterr().out
    assert json.loads(output) == response
    assert "private-value" not in output


def test_child_receives_payload_only_through_stdin(monkeypatch):
    monkeypatch.setenv("SUPERPLANE_DATABASE_ADMIN_URL", "private-admin")
    monkeypatch.setenv("SUPERPLANE_VERIFICATION_TOKEN", "private-access")
    program = (
        "import os,sys,json; value=json.load(sys.stdin); "
        "assert value['secret']=='private-payload'; "
        "assert 'SUPERPLANE_DATABASE_ADMIN_URL' not in os.environ; "
        "assert 'SUPERPLANE_VERIFICATION_TOKEN' not in os.environ; print('ok')"
    )
    result = Commands().call(
        [sys.executable, "-c", program], data=json.dumps({"secret": "private-payload"})
    )
    assert result.stdout.strip() == "ok"


def test_aws_json_can_be_reopened_without_exposing_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("SUPERPLANE_DATABASE_ADMIN_URL", "private-admin")
    monkeypatch.setenv("SUPERPLANE_VERIFICATION_TOKEN", "private-access")
    command = tmp_path / "aws"
    command.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, json, os, stat, sys\n"
        "from pathlib import Path\n"
        "first = Path('/dev/stdin').read_bytes()\n"
        "second = Path('/dev/stdin').read_bytes()\n"
        "assert first and first == second\n"
        "metadata = os.fstat(0)\n"
        "assert stat.S_ISREG(metadata.st_mode)\n"
        "assert stat.S_IMODE(metadata.st_mode) == 0o600\n"
        "assert metadata.st_nlink == 0\n"
        "assert json.loads(first)['SecretString'] not in ' '.join(sys.argv)\n"
        "assert 'SUPERPLANE_DATABASE_ADMIN_URL' not in os.environ\n"
        "assert 'SUPERPLANE_VERIFICATION_TOKEN' not in os.environ\n"
        "print(hashlib.sha256(first).hexdigest())\n"
    )
    command.chmod(0o700)
    payload = json.dumps({"SecretString": 'private-\u2603-quote"-newline\n'})
    result = Commands().call(
        [str(command), "--cli-input-json", "file:///dev/stdin"], data=payload
    )
    assert result.stdout.strip() == hashlib.sha256(payload.encode()).hexdigest()
    assert result.stderr == ""


@pytest.mark.parametrize(
    "name,arguments", [("kubectl", ["apply", "-f", "-"]), ("aws", ["other-input"])]
)
def test_other_command_input_remains_a_pipe(tmp_path, name, arguments):
    command = tmp_path / name
    command.write_text(
        f"#!{sys.executable}\n"
        "import os, stat, sys\n"
        "assert stat.S_ISFIFO(os.fstat(0).st_mode)\n"
        "assert sys.stdin.read() == 'input-payload'\n"
        "print('ok')\n"
    )
    command.chmod(0o700)
    result = Commands().call([str(command), *arguments], data="input-payload")
    assert result.stdout.strip() == "ok"


@pytest.mark.parametrize(
    "outcome", ["success", "failure", "allowed-failure", "timeout"]
)
def test_private_json_input_is_closed_on_every_exit(tmp_path, monkeypatch, outcome):
    command = tmp_path / "aws"
    command.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "from pathlib import Path\n"
        "assert Path('/dev/stdin').read_bytes() == Path('/dev/stdin').read_bytes()\n"
        "if sys.argv[-1] == 'timeout': time.sleep(10)\n"
        "sys.exit(0 if sys.argv[-1] == 'success' else 17)\n"
    )
    command.chmod(0o700)
    opened = []
    original = runner.tempfile.TemporaryFile

    def track(*args, **kwargs):
        stream = original(*args, **kwargs)
        opened.append(stream)
        return stream

    monkeypatch.setattr(runner.tempfile, "TemporaryFile", track)
    kwargs = {
        "data": '{"SecretString":"private-value"}',
        "timeout": 0.3 if outcome == "timeout" else 5,
        "allow_failure": outcome == "allowed-failure",
    }
    args = [str(command), "--cli-input-json", "file:///dev/stdin", outcome]
    if outcome in {"failure", "timeout"}:
        with pytest.raises(Refusal) as error:
            Commands().call(args, **kwargs)
        assert "private-value" not in str(error.value)
    else:
        result = Commands().call(args, **kwargs)
        assert result.returncode == (17 if outcome == "allowed-failure" else 0)
    assert len(opened) == 1 and opened[0].closed
