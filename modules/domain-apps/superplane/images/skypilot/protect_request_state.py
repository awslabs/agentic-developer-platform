"""Retain request artifacts and fence the single SkyPilot server generation."""

import fcntl
import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

TOKEN_ENV = "ADP_SKYPILOT_STARTUP_TOKEN"
TABLE = "adp_skypilot_startup"
VERSION = "0.14.3"
INTERRUPTED = "ADP_INTERRUPTED: provider outcome unknown; use operation-owned recovery; do not replay"
_owner = None


class RequestStateRecoveryRequired(RuntimeError):
    pass


def postgres_engine():
    import sqlalchemy

    url = sqlalchemy.engine.make_url(os.environ["SKYPILOT_DB_CONNECTION_URI"])
    if url.get_backend_name() != "postgresql":
        raise RequestStateRecoveryRequired("PostgreSQL startup fencing is required")
    return sqlalchemy.create_engine(
        url.set(drivername="postgresql+psycopg2"),
        connect_args={
            "connect_timeout": 10,
            "keepalives_idle": 2,
            "keepalives_interval": 1,
            "keepalives_count": 2,
            "tcp_user_timeout": 3000,
        },
        isolation_level="AUTOCOMMIT",
    )


def state_directory():
    if os.environ.get("SKY_RUNTIME_DIR"):
        raise RequestStateRecoveryRequired(
            "Alternate runtime directories are unsupported"
        )
    return Path.home() / ".sky" / "api_server"


def stored_identity():
    path = state_directory() / ".adp-state.json"
    if not path.exists():
        return None
    value = json.loads(path.read_text())
    if value.get("version") != VERSION or not isinstance(value.get("store_id"), str):
        raise RequestStateRecoveryRequired("Unsupported request-store version")
    if value.get("initialized") and not (state_directory() / "requests.db").is_file():
        raise RequestStateRecoveryRequired("Initialized request database is missing")
    return value


def prepare_startup(*, allow_handoff=False, check_only=False):
    global _owner
    if _owner is not None:
        return
    import sqlalchemy

    engine = postgres_engine() if os.environ.get("SKYPILOT_DB_CONNECTION_URI") else None
    connection = engine.connect() if engine is not None else None
    lock = None
    try:
        identity = stored_identity()
        row = None
        tables = []
        if connection is not None:
            tables = sqlalchemy.inspect(connection).get_table_names()
            if TABLE in tables:
                columns = {
                    column["name"]
                    for column in sqlalchemy.inspect(connection).get_columns(TABLE)
                }
                if columns != {"singleton", "store_id", "version", "claim", "token"}:
                    raise RequestStateRecoveryRequired(
                        "Unsupported startup-marker schema"
                    )
                row = (
                    connection.execute(
                        sqlalchemy.text(
                            f"SELECT store_id, version, claim, token FROM {TABLE}"
                        )
                    )
                    .mappings()
                    .one()
                )
            if row is not None and (
                identity is None
                or row["store_id"] != identity["store_id"]
                or row["version"] != VERSION
                or row["claim"] != os.environ.get("ADP_SKYPILOT_STATE_CLAIM", "")
            ):
                raise RequestStateRecoveryRequired(
                    "Request volume missing, replaced or incompatible; retain operation records"
                )
            if row is None and tables:
                raise RequestStateRecoveryRequired(
                    "Existing SkyPilot schema requires a tested migration"
                )
        if check_only:
            if row is None:
                raise RequestStateRecoveryRequired(
                    "Candidate checks require an initialized request store"
                )
            return
        token = os.environ.get(TOKEN_ENV) if allow_handoff else None
        if token and row is not None and token == row["token"]:
            if connection.execute(
                sqlalchemy.text(
                    "SELECT pg_try_advisory_lock(10279, hashtext(current_schema()))"
                )
            ).scalar_one():
                raise RequestStateRecoveryRequired(
                    "Startup supervisor is no longer present"
                )
            return
        if (
            token
            and connection is None
            and identity is not None
            and token == identity.get("token")
        ):
            with (state_directory() / ".adp-server.lock").open("a+") as held:
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
            raise RequestStateRecoveryRequired(
                "Startup supervisor is no longer present"
            )
        if connection is not None:
            if os.environ.get(
                "SUPERPLANE_SKYPILOT_GOVERNED"
            ) == "true" and not os.environ.get("ADP_SKYPILOT_STATE_CLAIM"):
                raise RequestStateRecoveryRequired(
                    "A retained request-state PVC binding is required"
                )
            if not connection.execute(
                sqlalchemy.text(
                    "SELECT pg_try_advisory_lock(10279, hashtext(current_schema()))"
                )
            ).scalar_one():
                raise RequestStateRecoveryRequired(
                    "Another SkyPilot startup owns this database"
                )
        directory = state_directory()
        directory.mkdir(parents=True, exist_ok=True)
        lock = (directory / ".adp-server.lock").open("a+")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RequestStateRecoveryRequired(
                "Another SkyPilot startup owns this volume"
            ) from None
        identity = stored_identity()
        if identity is None:
            if (directory / "requests.db").exists() or row is not None:
                raise RequestStateRecoveryRequired(
                    "Unbound request state requires a tested migration"
                )
            identity = {"version": VERSION, "store_id": str(uuid4())}
            temporary = directory / ".adp-state.tmp"
            with temporary.open("w") as output:
                json.dump(identity, output)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(directory / ".adp-state.json")
        token = str(uuid4())
        identity["token"] = token
        temporary = directory / ".adp-state.tmp"
        with temporary.open("w") as output:
            json.dump(identity, output)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(directory / ".adp-state.json")
        if connection is not None:
            if row is None:
                connection.execute(
                    sqlalchemy.text(
                        f"CREATE TABLE {TABLE} (singleton boolean PRIMARY KEY CHECK (singleton), store_id text NOT NULL, version text NOT NULL, claim text NOT NULL, token text NOT NULL)"
                    )
                )
                connection.execute(
                    sqlalchemy.text(
                        f"INSERT INTO {TABLE} VALUES (true, :store_id, :version, :claim, :token)"
                    ),
                    {
                        **identity,
                        "claim": os.environ.get("ADP_SKYPILOT_STATE_CLAIM", ""),
                        "token": token,
                    },
                )
            else:
                connection.execute(
                    sqlalchemy.text(f"UPDATE {TABLE} SET token=:token"),
                    {"token": token},
                )
        os.environ[TOKEN_ENV] = token
        _owner = (engine, connection, lock)
        connection = engine = lock = None
    finally:
        if lock is not None:
            lock.close()
        if connection is not None:
            connection.close()
        if engine is not None:
            engine.dispose()


def supervise(arguments):
    global _owner
    import sqlalchemy

    prepare_startup()
    engine, connection, lock = _owner
    child = None
    stopped = False
    parent_pid = os.getpid()
    library = ctypes.CDLL(None, use_errno=True)

    def child_lifetime():
        if library.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent_pid:
            os._exit(70)

    def stop(signum, frame):
        nonlocal stopped
        stopped = True

    previous = {
        number: signal.signal(number, stop)
        for number in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "sky.server.server", *arguments],
            start_new_session=True,
            preexec_fn=child_lifetime,
        )
        while child.poll() is None:
            if stopped:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                break
            if connection is not None:
                connection.execute(sqlalchemy.text("SELECT 1"))
            time.sleep(0.5)
        return child.wait()
    finally:
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        if connection is not None:
            connection.close()
            engine.dispose()
        lock.close()
        _owner = None
        for number, handler in previous.items():
            signal.signal(number, handler)


def enter_server():
    try:
        prepare_startup(allow_handoff=True)
        if _owner is not None:
            raise SystemExit(supervise(sys.argv[1:]))
    except Exception:
        raise SystemExit(
            "RequestStateRecoveryRequired: startup ownership or retained state unavailable"
        ) from None


def bind_worker_lifetime():
    parent = os.getppid()
    library = ctypes.CDLL(None, use_errno=True)
    if (
        parent == 1
        or library.prctl(1, signal.SIGKILL, 0, 0, 0) != 0
        or os.getppid() != parent
    ):
        os._exit(70)


def prepare_reset():
    if stored_identity() is None:
        raise RequestStateRecoveryRequired("Unbound request state must not be reset")
    from sky.server.requests import requests
    from sky.skylet import constants

    requests.request_storage.get_request_backend().reset_on_startup()
    identity = stored_identity()
    identity["initialized"] = True
    temporary = state_directory() / ".adp-state.tmp"
    with temporary.open("w") as output:
        json.dump(identity, output)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(state_directory() / ".adp-state.json")
    for request in requests.get_request_tasks(
        requests.RequestTaskFilter(status=requests.RequestStatus.active_statuses())
    ):
        if request.user_id == constants.SKYPILOT_SYSTEM_USER_ID:
            continue
        with requests.update_request(request.request_id) as retained:
            retained.set_error(RuntimeError(INTERRUPTED))
            retained.status = requests.RequestStatus.FAILED
            retained.status_msg = INTERRUPTED
            retained.should_retry = False
            retained.pid = None
            retained.finished_at = None


def install(package):
    server = package / "server/server.py"
    before = "if __name__ == '__main__':\n"
    source = server.read_text()
    executor = package / "server/requests/executor.py"
    executor_source = executor.read_text()
    initializer = (
        "                         clean_env: Optional[Dict[str, str]] = None):\n"
    )
    if executor_source.count(initializer) != 1:
        raise RuntimeError("Unrecognized SkyPilot worker lifetime; refusing to patch")
    requests = package / "server/requests/requests.py"
    request_source = requests.read_text()
    blob_filter = "f'WHERE status IN ({placeholders}) '\n                f'AND {COL_FILE_MOUNTS_BLOB_ID} IS NOT NULL', active_values)"
    if request_source.count(blob_filter) != 1:
        raise RuntimeError("Unrecognized SkyPilot blob retention; refusing to patch")
    request_source = request_source.replace(
        blob_filter,
        "f\"WHERE (status IN ({placeholders}) OR status_msg LIKE 'ADP_INTERRUPTED:%') \"\n                f'AND {COL_FILE_MOUNTS_BLOB_ID} IS NOT NULL', active_values)",
    )
    beginning = request_source.index("def reset_db_and_logs():\n")
    ending = request_source.index("\n\ndef request_lock_path", beginning)
    if (
        source.count(before) != 1
        or "clear_local_api_server_database()" not in request_source[beginning:ending]
    ):
        raise RuntimeError("Unrecognized SkyPilot startup; refusing to patch")
    server.write_text(
        source.replace(
            before,
            before
            + "    from adp_skypilot_state_guard import enter_server\n    enter_server()\n",
        )
    )
    requests.write_text(
        request_source[:beginning]
        + "def reset_db_and_logs():\n    from adp_skypilot_state_guard import prepare_reset\n    prepare_reset()\n"
        + request_source[ending:]
    )
    executor.write_text(
        executor_source.replace(
            initializer,
            initializer
            + "    from adp_skypilot_state_guard import bind_worker_lifetime\n    bind_worker_lifetime()\n",
        )
    )
    shutil.copyfile(__file__, package.parent / "adp_skypilot_state_guard.py")


if __name__ == "__main__":
    import sky

    if sky.__version__ != VERSION:
        raise RuntimeError("Only the pinned SkyPilot 0.14.3 startup is supported")
    install(Path(sky.__file__).parent)
