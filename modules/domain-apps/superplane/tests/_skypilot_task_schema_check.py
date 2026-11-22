"""Explicit remote check against the pinned SkyPilot parser, without cloud I/O.

Kept outside default test collection: the ordinary domain environment does not
install SkyPilot. Domain CI runs this explicitly in a separate pinned venv.
"""

import copy
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sky


@pytest.fixture(scope="module")
def guarded_candidate(tmp_path_factory):
    root = tmp_path_factory.mktemp("guarded-skypilot")
    package = root / "sky"
    shutil.copytree(Path(sky.__file__).parent, package)
    source = Path(__file__).parents[1] / "images/skypilot/protect_request_state.py"
    spec = importlib.util.spec_from_file_location("state_guard_installer", source)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    installer.install(package)
    return root


@pytest.fixture
def candidate_environment(guarded_candidate, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AWS_", "SKYPILOT_", "ADP_SKYPILOT_"))
    }
    environment.update(
        HOME=str(home),
        USER="sky",
        PYTHONPATH=str(guarded_candidate),
        AWS_EC2_METADATA_DISABLED="true",
        AWS_CONFIG_FILE="/dev/null",
        AWS_SHARED_CREDENTIALS_FILE="/dev/null",
        SKYPILOT_DISABLE_USAGE_COLLECTION="1",
    )
    return environment


def candidate_process(environment, *arguments):
    return subprocess.run(
        [sys.executable, *arguments],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("schema", ["native", "incompatible"])
def test_native_startup_cannot_reset_existing_request_ids(
    candidate_environment, schema
):
    from sky.server.requests import requests

    database = Path(candidate_environment["HOME"]) / ".sky/api_server/requests.db"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as connection:
        if schema == "native":
            requests.create_table(connection.cursor(), connection)
        else:
            connection.execute("CREATE TABLE requests(request_id TEXT, status TEXT)")
        connection.executemany(
            "INSERT INTO requests(request_id, status) VALUES (?, ?)",
            [
                ("12345678-1234-1234-1234-1234567890ab", "PENDING"),
                ("12345678-1234-1234-1234-1234567890ac", "SUCCEEDED"),
            ],
        )
    original = database.read_bytes()
    result = candidate_process(
        candidate_environment,
        "-c",
        "from sky.server.requests import requests; requests.reset_db_and_logs()",
    )
    assert result.returncode != 0
    assert "Unbound request state must not be reset" in result.stderr
    assert database.read_bytes() == original


@pytest.fixture
def candidate_postgres(tmp_path):
    import pgserver

    server = pgserver.get_server(tmp_path / "postgres", cleanup_mode="delete")
    try:
        yield server.get_uri().replace("postgresql://", "postgresql+psycopg2://", 1)
    finally:
        server.cleanup()


@pytest.mark.parametrize("replace_home", [False, True])
def test_native_postgres_refuses_missing_request_artifacts(
    candidate_environment, candidate_postgres, tmp_path, replace_home
):
    candidate_environment.update(
        SKYPILOT_DB_CONNECTION_URI=candidate_postgres,
        IS_SKYPILOT_SERVER="true",
    )
    startup = """
from adp_skypilot_state_guard import prepare_startup
prepare_startup(allow_handoff=True)
from sky import global_user_state
from sky.server.requests import requests
global_user_state.initialize_and_get_db()
requests.reset_db_and_logs()
import sqlite3
from pathlib import Path
database = Path.home() / '.sky/api_server/requests.db'
with sqlite3.connect(database) as connection:
    requests.create_table(connection.cursor(), connection)
    connection.executemany(
        'INSERT INTO requests(request_id, status) VALUES (?, ?)',
        [('12345678-1234-1234-1234-1234567890ab', 'PENDING'),
         ('12345678-1234-1234-1234-1234567890ac', 'SUCCEEDED')])
"""
    first = candidate_process(
        candidate_environment,
        "-c",
        startup,
    )
    assert first.returncode == 0, first.stderr
    database = Path(candidate_environment["HOME"]) / ".sky/api_server/requests.db"
    original = database.read_bytes()
    if replace_home:
        replacement = tmp_path / "replacement-home"
        replacement.mkdir()
        candidate_environment["HOME"] = str(replacement)
    else:
        retained_database = database.with_suffix(".retained")
        database.rename(retained_database)
        database = retained_database
    restarted = candidate_process(candidate_environment, "-m", "sky.server.server")
    assert restarted.returncode != 0
    assert "RequestStateRecoveryRequired" in restarted.stderr
    assert database.read_bytes() == original
    import sqlalchemy

    engine = sqlalchemy.create_engine(candidate_postgres)
    with engine.connect() as connection:
        assert connection.execute(
            sqlalchemy.text("SELECT version FROM adp_skypilot_startup")
        ).all() == [("0.14.3",)]
    engine.dispose()


@contextmanager
def native_api(environment, tmp_path):
    port = candidate_process(
        environment,
        "-c",
        "import socket; listener=socket.socket(); listener.bind(('127.0.0.1', 0)); print(listener.getsockname()[1])",
    )
    assert port.returncode == 0, port.stderr
    environment = {
        **environment,
        "SKYPILOT_API_SERVER_ENDPOINT": "http://127.0.0.1:" + port.stdout.strip(),
    }
    log = tmp_path / ("api-" + port.stdout.strip() + ".log")
    with log.open("w") as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from adp_skypilot_state_guard import prepare_startup, supervise; prepare_startup(); raise SystemExit(supervise(['--host=127.0.0.1', '--port="
                + port.stdout.strip()
                + "']))",
            ],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            for _attempt in range(60):
                health = candidate_process(
                    environment,
                    "-c",
                    "import os,urllib.request; print(urllib.request.urlopen(os.environ['SKYPILOT_API_SERVER_ENDPOINT'] + '/api/health', timeout=1).read().decode())",
                )
                if health.returncode == 0:
                    assert json.loads(health.stdout)["status"] == "healthy"
                    break
                assert process.poll() is None, log.read_text()
                time.sleep(0.5)
            else:
                pytest.fail("Native API startup timed out: " + log.read_text())
            yield environment, process
        finally:
            process.terminate()
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def test_native_api_retains_completed_and_interrupts_active_requests_without_replay(
    candidate_environment, candidate_postgres, guarded_candidate, tmp_path
):
    candidate_environment.update(
        SKYPILOT_DB_CONNECTION_URI=candidate_postgres, IS_SKYPILOT_SERVER="true"
    )
    marker = tmp_path / "unexpected-allocation"
    candidate_environment["ALLOCATION_PROBE"] = str(marker)
    (guarded_candidate / "allocation_probe.py").write_text(
        "import os\nfrom pathlib import Path\ndef allocate(*args, **kwargs):\n    Path(os.environ['ALLOCATION_PROBE']).touch()\n"
    )
    with native_api(candidate_environment, tmp_path) as (environment, _process):
        completed = candidate_process(
            environment,
            "-c",
            "import sky,json; request_id=sky.status(); assert sky.get(request_id) == []; print('RETAINED=' + request_id)",
        )
        assert completed.returncode == 0, completed.stderr
        request_id = next(
            line.removeprefix("RETAINED=")
            for line in completed.stdout.splitlines()
            if line.startswith("RETAINED=")
        )
        competing = candidate_process(
            environment,
            "-c",
            "from adp_skypilot_state_guard import prepare_startup; prepare_startup()",
        )
        assert competing.returncode != 0
        assert "Another SkyPilot startup owns this database" in competing.stderr
    candidate_environment["COMPLETED_REQUEST_ID"] = request_id
    seed = candidate_process(
        candidate_environment,
        "-c",
        """
import os
import sqlite3
from pathlib import Path
import allocation_probe
from sky.server.requests import requests, payloads
with sqlite3.connect(Path.home() / '.sky/api_server/requests.db') as connection:
    user_id = connection.execute('SELECT user_id FROM requests WHERE request_id=?', (os.environ['COMPLETED_REQUEST_ID'],)).fetchone()[0]
    for index, status in enumerate(['PENDING', 'WAITING', 'RUNNING']):
        request = requests.Request(request_id=f'12345678-1234-1234-1234-1234567890a{index}', name='sky.launch', entrypoint=allocation_probe.allocate, request_body=payloads.RequestBody(), status=requests.RequestStatus(status), created_at=1, user_id=user_id, should_retry=True, file_mounts_blob_id='retained')
        connection.execute(requests._add_or_update_request_sql, request.to_row())
""",
    )
    assert seed.returncode == 0, seed.stderr
    original_home = Path(candidate_environment["HOME"])
    artifact = (
        original_home
        / ".sky/api_server/clients/12345678/file_mounts/blobs/retained/payload"
    )
    artifact.parent.mkdir(parents=True)
    artifact.write_text("retained input")
    log = original_home / ".sky/api_server/request_logs/retained.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("retained execution log")
    reattached = tmp_path / "reattached-home"
    reattached.mkdir()
    (reattached / ".sky").symlink_to(original_home / ".sky", target_is_directory=True)
    candidate_environment["HOME"] = str(reattached)
    with native_api(candidate_environment, tmp_path) as (environment, _process):
        observed = candidate_process(
            environment,
            "-c",
            "import sky; assert sky.get("
            + repr(request_id)
            + ") == []; print('retained')",
        )
        assert observed.returncode == 0, observed.stderr
        interrupted = candidate_process(
            environment,
            "-c",
            """
from sky.server.requests import requests
import sky
for index in range(3):
    request = requests.get_request(f'12345678-1234-1234-1234-1234567890a{index}')
    assert request.status == requests.RequestStatus.FAILED
    assert request.should_retry is False and request.pid is None
    assert request.finished_at is None
    assert request.error['message'].startswith('ADP_INTERRUPTED: provider outcome unknown')
    try:
        sky.get(request.request_id)
    except RuntimeError as error:
        assert 'ADP_INTERRUPTED: provider outcome unknown' in str(error)
    else:
        raise AssertionError('Interrupted launch was reported as successful')
assert 'retained' in requests.get_active_file_mounts_blob_ids()
query, values = requests.RequestTaskFilter(status=requests.RequestStatus.finished_status(), finished_before=9999999999, fields=['request_id']).build_query()
with requests._DB.conn as connection:
    assert not any(row[0].startswith('12345678-1234-1234-1234-1234567890a') for row in connection.execute(query, values))
""",
        )
        assert interrupted.returncode == 0, interrupted.stderr
        assert artifact.read_text() == "retained input"
        assert log.read_text() == "retained execution log"
        assert not marker.exists()


@pytest.mark.parametrize("loss", ["database_session", "supervisor"])
def test_native_api_stops_when_startup_ownership_is_lost(
    candidate_environment, candidate_postgres, tmp_path, loss
):
    import psutil
    import sqlalchemy

    candidate_environment.update(
        SKYPILOT_DB_CONNECTION_URI=candidate_postgres, IS_SKYPILOT_SERVER="true"
    )
    with native_api(candidate_environment, tmp_path) as (environment, process):
        status = candidate_process(
            environment, "-c", "import sky; assert sky.get(sky.status()) == []"
        )
        assert status.returncode == 0, status.stderr
        descendants = psutil.Process(process.pid).children(recursive=True)
        workers = [
            child
            for child in descendants
            if "SkyPilot:executor:" in " ".join(child.cmdline())
        ]
        assert workers
        try:
            if loss == "supervisor":
                process.kill()
            else:
                engine = sqlalchemy.create_engine(
                    candidate_postgres, isolation_level="AUTOCOMMIT"
                )
                with engine.connect() as connection:
                    owner = connection.execute(
                        sqlalchemy.text(
                            "SELECT pid FROM pg_locks WHERE locktype='advisory' AND classid=10279 AND granted"
                        )
                    ).scalar_one()
                    assert connection.execute(
                        sqlalchemy.text("SELECT pg_terminate_backend(:owner)"),
                        {"owner": owner},
                    ).scalar_one()
                engine.dispose()
            assert process.wait(timeout=15) != 0
            for _attempt in range(100):
                if all(
                    not worker.is_running() or worker.status() == psutil.STATUS_ZOMBIE
                    for worker in workers
                ):
                    break
                time.sleep(0.1)
            else:
                pytest.fail("Native executor survived startup-owner loss")
        finally:
            for child in descendants:
                if child.is_running():
                    child.kill()


@pytest.mark.parametrize("arguments", [[], ["--check-database"]])
def test_bootstrap_refuses_old_postgres_before_migration(
    candidate_environment, candidate_postgres, arguments
):
    import sqlalchemy

    engine = sqlalchemy.create_engine(candidate_postgres)
    with engine.begin() as connection:
        connection.execute(sqlalchemy.text("CREATE TABLE clusters(name TEXT)"))
        connection.execute(sqlalchemy.text("INSERT INTO clusters VALUES ('retained')"))
    candidate_environment.update(
        SKYPILOT_DB_CONNECTION_URI=candidate_postgres,
        IS_SKYPILOT_SERVER="true",
        PGSSLMODE="verify-full",
    )
    bootstrap = Path(__file__).parents[1] / "installation/skypilot_bootstrap.py"
    result = candidate_process(candidate_environment, str(bootstrap), *arguments)
    assert result.returncode == 2
    assert "RequestStateRecoveryRequired" in result.stdout
    with engine.connect() as connection:
        assert sqlalchemy.inspect(connection).get_table_names() == ["clusters"]
        assert connection.execute(
            sqlalchemy.text("SELECT name FROM clusters")
        ).all() == [("retained",)]
    engine.dispose()


def test_installed_model_request_parses_as_aws_spot(tmp_path):
    root = Path(__file__).resolve().parents[1]
    repo = Path(__file__).resolve().parents[4]
    source = tmp_path / "source"
    shutil.copytree(
        repo / "modules/agent-factory/rules/personas", source / "agent-factory/personas"
    )
    shutil.copytree(
        repo / "modules/agent-factory/skills", source / "agent-factory/skills"
    )
    shutil.copytree(root / "agent", source / "domain-apps/superplane/agent")
    stage = tmp_path / "stage"
    subprocess.run(
        [
            "bash",
            str(repo / "modules/agent-factory/agent-worker-image/stage-personas.sh"),
            str(source),
            str(stage),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    installed_skill = tmp_path / "app/skills/skypilot"
    shutil.copytree(stage / "skills/skypilot", installed_skill)
    script = installed_skill / "scripts/capacity_task.py"
    fixture = installed_skill / "references/model-workload.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(script),
            "--name",
            "fixture-spot",
            "--gpu",
            "H100:2",
            "--gpu",
            "A100-80GB:2",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--region",
            "us-west-2",
            "--spot",
            "--model-requirements",
            str(fixture),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    raw = json.loads(result.stdout)
    parsed = sky.Task.from_yaml_config(copy.deepcopy(raw))
    assert len(parsed.resources) == 4
    assert parsed.num_nodes == 1
    assert {
        (
            str(resource.cloud).lower(),
            resource.region,
            tuple(resource.accelerators.items()),
            resource.use_spot,
        )
        for resource in parsed.resources
    } == {
        ("aws", region, ((gpu, 2),), True)
        for region in ("us-east-1", "us-west-2")
        for gpu in ("H100", "A100-80GB")
    }
    assert all(resource.instance_type is None for resource in parsed.resources)


@pytest.mark.parametrize(
    "clouds", [[], ["aws"], ["nebius"], ["aws", "nebius", "lambda"]]
)
def test_actual_skypilot_parser_preserves_resource_choices(clouds):
    path = Path(__file__).parents[1] / "agent/skills/skypilot/scripts/capacity_task.py"
    spec = importlib.util.spec_from_file_location("capacity_task_native", path)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    raw = builder.capacity_task(
        name="issue-123",
        gpus=["H100:1", "A100-80GB:1"],
        nodes=2,
        disk_gb=100,
        hold_seconds=900,
        clouds=clouds,
        cpus=4,
        memory_gb=32,
    )
    parsed = sky.Task.from_yaml_config(copy.deepcopy(raw))
    assert parsed.num_nodes == 2
    assert parsed.run == "sleep 900"
    assert len(parsed.resources) == 2 * max(1, len(clouds))
    for resource in parsed.resources:
        assert resource.instance_type is None
        assert resource.region is None
        assert resource.accelerators in ({"H100": 1}, {"A100-80GB": 1})
        assert resource.cpus == "4+"
        assert resource.memory == "32+"
        if clouds:
            assert str(resource.cloud).lower() in clouds
        else:
            assert resource.cloud is None


@pytest.mark.parametrize("spot", [False, True])
def test_actual_skypilot_parser_preserves_aws_region_and_spot(spot):
    path = Path(__file__).parents[1] / "agent/skills/skypilot/scripts/capacity_task.py"
    spec = importlib.util.spec_from_file_location("capacity_task_native", path)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    raw = builder.capacity_task(
        name="issue-123",
        gpus=["H100:1", "A100-80GB:1"],
        nodes=2,
        disk_gb=100,
        hold_seconds=900,
        clouds=["aws"],
        region="us-west-2",
        spot=spot,
    )
    parsed = sky.Task.from_yaml_config(copy.deepcopy(raw))
    assert parsed.num_nodes == 2
    assert len(parsed.resources) == 2
    assert {tuple(resource.accelerators.items()) for resource in parsed.resources} == {
        (("H100", 1),),
        (("A100-80GB", 1),),
    }
    for resource in parsed.resources:
        assert str(resource.cloud).lower() == "aws"
        assert resource.region == "us-west-2"
        assert resource.use_spot is spot
        assert resource.instance_type is None


def test_native_request_ids_survive_restart_with_same_volume(tmp_path):
    from sky.server import constants
    from sky.server.requests import requests, storage

    assert isinstance(storage.get_request_backend(), requests.SqliteRequestBackend)
    assert constants.API_SERVER_REQUEST_DB_PATH.endswith("/.sky/api_server/requests.db")

    database = tmp_path / "requests.db"
    pending_ids = (
        "12345678-1234-1234-1234-1234567890ab",
        "12345678-1234-1234-1234-1234567890ac",
    )
    with sqlite3.connect(database) as connection:
        requests.create_table(connection.cursor(), connection)
        connection.executemany(
            "INSERT INTO requests (request_id, status) VALUES (?, 'PENDING')",
            [(request_id,) for request_id in pending_ids],
        )
    with sqlite3.connect(database) as connection:
        requests.create_table(connection.cursor(), connection)
        assert connection.execute(
            "SELECT request_id, status FROM requests ORDER BY request_id"
        ).fetchall() == [(request_id, "PENDING") for request_id in pending_ids]


def test_native_request_schema_refuses_incompatible_state_without_losing_id(tmp_path):
    from sky.server.requests import requests

    database = tmp_path / "requests.db"
    pending_id = "12345678-1234-1234-1234-1234567890ab"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE requests (request_id TEXT PRIMARY KEY, status TEXT)"
        )
        connection.execute(
            "INSERT INTO requests (request_id, status) VALUES (?, 'PENDING')",
            (pending_id,),
        )
    with (
        sqlite3.connect(database) as connection,
        pytest.raises(sqlite3.OperationalError, match="no such column: name"),
    ):
        requests.create_table(connection.cursor(), connection)
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT request_id, status FROM requests"
        ).fetchall() == [(pending_id, "PENDING")]


def test_actual_executor_task_preserves_choices_join_and_physical_limit(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / "modules/harness/jobs"))
    monkeypatch.syspath_prepend(str(root / "modules/domain-apps/superplane/executor"))
    from superplane_executor.plan import Plan

    plan = Plan(
        {
            "version": 3,
            "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/workspace",
            "endpoint": "https://workspace.example.invalid",
            "certificate_authority": "public-test-ca",
            "service_cidr": "172.20.0.0/16",
            "node_count": 2,
            "region": "us-east-1",
            "image_id": "ami-0123456789abcdef0",
            "disk_size": 100,
            "accelerators": ["A10G:1", "L4:1"],
            "max_gpus_per_node": 4,
            "cpus": 4,
            "memory_gb": 32,
        },
        "sp-" + "a" * 32,
        (),
    )
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                workspace_id="workspace",
                runtime_deadline=datetime.now(UTC) + timedelta(seconds=900),
            )
        )
    )
    raw = json.loads(plan.task(operation))
    parsed = sky.Task.from_yaml_config(copy.deepcopy(raw))
    assert parsed.num_nodes == 2
    assert "nodeadm init" in parsed.setup
    assert "remaining=" in parsed.run
    assert len(parsed.resources) == 2
    for resource in parsed.resources:
        assert resource.instance_type is None
        assert resource.accelerators in ({"A10G": 1}, {"L4": 1})
        assert str(resource.cloud).lower() == "aws"
        assert resource.region == "us-east-1"
        assert resource.labels["superplane-max-gpus-per-node"] == "4"
        assert resource.cpus == "4+"
        assert resource.memory == "32+"


def test_actual_executor_task_offers_multiple_regions_without_pinning_one(
    monkeypatch,
):
    """#5925: a plan with >=2 eligible regions reaches the real pinned parser

    without pinning a single region or instance type, each candidate retaining
    its own approved region's image, VPC, security group and node identity.
    """
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / "modules/harness/jobs"))
    monkeypatch.syspath_prepend(str(root / "modules/domain-apps/superplane/executor"))
    from superplane_executor.plan import Plan

    plan = Plan(
        {
            "version": 4,
            "provider_account_id": "123456789012",
            "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/workspace",
            "endpoint": "https://workspace.example.invalid",
            "certificate_authority": "public-test-ca",
            "service_cidr": "172.20.0.0/16",
            "node_count": 2,
            "disk_size": 100,
            "regions": [
                {
                    "region": "us-east-1",
                    "image_id": "ami-0123456789abcdef0",
                    "vpc_name": "vpc-a",
                    "security_group": "sg-a",
                    "vpc_id": "vpc-0123456789abcdef0",
                    "security_group_id": "sg-0123456789abcdef0",
                    "subnet_ids": ["subnet-0123456789abcdef0"],
                    "instance_profile": "profile-a",
                },
                {
                    "region": "us-west-2",
                    "image_id": "ami-0123456789abcdef1",
                    "vpc_name": "vpc-b",
                    "security_group": "sg-b",
                    "vpc_id": "vpc-0123456789abcdef0",
                    "security_group_id": "sg-0123456789abcdef0",
                    "subnet_ids": ["subnet-0123456789abcdef0"],
                    "instance_profile": "profile-b",
                },
            ],
            "accelerators": ["A10G:1", "L4:1"],
            "max_gpus_per_node": 4,
            "cpus": 4,
            "memory_gb": 32,
        },
        "sp-" + "a" * 32,
        (),
    )
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                workspace_id="workspace",
                runtime_deadline=datetime.now(UTC) + timedelta(seconds=900),
            )
        )
    )
    raw = json.loads(plan.task(operation))
    assert "region" not in raw["resources"]
    assert "image_id" not in raw["resources"]
    assert "instance_type" not in raw["resources"]
    parsed = sky.Task.from_yaml_config(copy.deepcopy(raw))
    assert parsed.num_nodes == 2
    # Two regions x two GPU choices = four independently selectable candidates.
    assert len(parsed.resources) == 4
    seen_regions = set()
    for resource in parsed.resources:
        assert resource.instance_type is None
        assert str(resource.cloud).lower() == "aws"
        assert resource.region in ("us-east-1", "us-west-2")
        assert resource.accelerators in ({"A10G": 1}, {"L4": 1})
        assert resource.cpus == "4+"
        assert resource.memory == "32+"
        assert resource.labels["superplane-max-gpus-per-node"] == "4"
        bound_image = {
            "us-east-1": "ami-0123456789abcdef0",
            "us-west-2": "ami-0123456789abcdef1",
        }
        assert resource.image_id == {resource.region: bound_image[resource.region]}
        bound_overrides = {
            "us-east-1": {
                "remote_identity": "profile-a",
                "vpc_name": "vpc-a",
                "security_group_name": "sg-a",
                "disk_encrypted": True,
            },
            "us-west-2": {
                "remote_identity": "profile-b",
                "vpc_name": "vpc-b",
                "security_group_name": "sg-b",
                "disk_encrypted": True,
            },
        }
        assert resource.cluster_config_overrides == {
            "aws": bound_overrides[resource.region]
        }
        seen_regions.add(resource.region)
    assert seen_regions == {"us-east-1", "us-west-2"}
