"""Deterministic paid pod entry point; all runtime tests run in isolated CI."""

import asyncio
import hashlib
import json
import os
import signal
import ssl
import sys
import traceback
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import boto3
from harness_jobs.identity import (
    OperationRefused,
    admitted_credential_reference,
    admitted_credential_target,
)
from harness_jobs.schema import check_schema_version

from .authority import GatewayAuthority, read_token
from .handoff import read_handoff
from .inventory import Finalizer
from .provider import Provider
from .recovery_authority import RecoveryAuthority
from .service import ControllerRPCServer, recover, required
from .skypilot import SkyPilot
from .task_registry import TaskRegistry
from .workspace import Workspace

PREFIX = "/internal/v1/controller-execution"
TERMINAL = {"succeeded", "failed", "unknown", "cancelled"}
LIFECYCLE_PHASES = frozenset(
    {
        "prepare-infrastructure",
        "apply-infrastructure",
        "bootstrap-workspace",
        "prepare-partial-apply",
    }
)
RETIREMENT_ACCESS_PHASE = "prepare-retirement-access"
RETIREMENT_PHASE = "retire-workspace"


async def registered_probe(transport, operation, *, adp_org_id):
    from superplane_contracts.registered_profiles import (
        REGISTRATION_FIELDS,
        valid_binding,
    )

    from .registered_profile_probe import probe_installed_adapter
    from .registered_readiness import digest, inspector

    lease = operation.grant.lease
    credential, service, _ = admitted_credential_reference(
        operation.request_payload, operation.plan_digest
    )
    provider, account = admitted_credential_target(
        operation.request_payload, operation.plan_digest
    )
    if service != "aws" or provider != "aws":
        raise OperationRefused("registered Product authority unavailable")
    response = await transport.post(
        PREFIX + "/provider-preflight", {"operation_id": lease.operation_id}
    )
    receipt = response.get("registered_target") if isinstance(response, dict) else None
    if (
        not isinstance(receipt, dict)
        or set(receipt)
        != REGISTRATION_FIELDS | {"schema_version", "name", "cluster_name"}
        or receipt["schema_version"] != 1
    ):
        raise OperationRefused("registered target authority unavailable")
    binding = {field: receipt[field] for field in REGISTRATION_FIELDS}
    if (
        not valid_binding(binding)
        or response.get("version") != 2
        or response.get("operation_id") != lease.operation_id
        or response.get("org_id") != lease.org_id
        or response.get("workspace_id") != lease.workspace_id
        or response.get("adp_org_id") != adp_org_id
        or response.get("binding_digest") != digest(binding)
        or response.get("account_id") != account
        or response.get("credential_id") != credential
        or binding["aws_account_id"] != account
        or binding["credential_reference_id"] != credential
        or response.get("role_arn") != binding["role_arn"]
        or response.get("product_id") != binding["product_id"]
        or response.get("project_id") != binding["project_id"]
        or response.get("product_run_id")
        != operation.request.parameters.get("product_run_id")
    ):
        raise OperationRefused("registered target authority unavailable")
    return await probe_installed_adapter(
        required("SUPERPLANE_CONTROLLER_PROFILES_FILE"),
        lease.org_id,
        adp_org_id,
        binding,
        inspector(transport, operation),
        operation_id=lease.operation_id,
    )


def require_selected_task_mode(*, lifecycle, phase=None):
    """A native-only deployment never inherits lifecycle authority from a queue."""
    mode = os.environ.get("SUPERPLANE_PAID_WORKER_MODE", "legacy")
    if mode not in {"legacy", "native-controller", "native-lifecycle"}:
        raise OperationRefused("paid worker deployment mode is unavailable")
    if lifecycle:
        if mode != "native-lifecycle":
            raise OperationRefused("paid worker refuses workspace lifecycle tasks")
        if phase is not None and phase not in LIFECYCLE_PHASES | {
            RETIREMENT_ACCESS_PHASE,
            RETIREMENT_PHASE,
        }:
            raise OperationRefused("paid worker lifecycle phase is unavailable")


def write_private(path, value, *, mode=0o600):
    path = Path(path)
    if not path.is_absolute() or not path.parent.is_dir():
        raise OperationRefused("private paid worker mount unavailable")
    temporary = path.parent / (".pending-" + uuid4().hex)
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(descriptor, "w") as output:
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


async def bootstrap(transport):
    from .observation_only import require_selected, selector

    selector()  # Refuse malformed deployment configuration before acquiring a task.
    result = await transport.post(PREFIX + "/task/acquire", {}, bootstrap=True)
    if result.get("body") is None:
        return None
    envelope = json.loads(result["body"])
    require_selected(envelope.get("domain_operation"))
    digest = hashlib.sha256(
        json.dumps(
            envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    ).hexdigest()
    bound = await transport.post(
        PREFIX + "/bootstrap",
        {
            "invocation_id": envelope["message_id"],
            "envelope_digest": digest,
        },
        bootstrap=True,
    )
    original = envelope["domain_operation"]
    if (
        bound["domain_operation"] != original
        or bound["invocation_id"] != envelope["message_id"]
    ):
        raise OperationRefused("paid task bootstrap changed original admission")
    if (
        original["adp_org_id"] != envelope["tenant_id"]
        or original["org_id"] != original["domain_org_id"]
    ):
        raise OperationRefused("paid task tenant mapping changed")
    deadline = datetime.fromisoformat(bound["not_after"])
    if deadline.tzinfo is None or deadline <= datetime.now(UTC):
        raise OperationRefused("paid task approval expired")
    write_private(transport.run_file, bound["credential"])
    return original, deadline


async def pools(stack):
    import re

    operation_schema = required("SUPERPLANE_OPERATION_SCHEMA")
    domain_schema = required("SUPERPLANE_DOMAIN_SCHEMA")
    for schema in (operation_schema, domain_schema):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema) or schema == "public":
            raise OperationRefused("dedicated database schemas required")
    if operation_schema == domain_schema:
        raise OperationRefused("domain and operation schemas must be separate")
    tls = ssl.create_default_context(cafile=required("SUPERPLANE_DATABASE_CA_FILE"))
    result = []
    for name, schema in (
        ("SUPERPLANE_DOMAIN_DSN_FILE", domain_schema),
        ("SUPERPLANE_EXECUTION_DSN_FILE", operation_schema),
    ):
        pool = await stack.enter_async_context(
            await asyncpg.create_pool(
                read_token(Path(required(name))),
                min_size=1,
                max_size=8,
                timeout=10,
                command_timeout=20,
                ssl=tls,
                server_settings={"search_path": schema + ",public"},
            )
        )
        async with pool.acquire() as connection:
            if await connection.fetchval("SELECT current_schema()") != schema:
                raise OperationRefused("database schema selection differs")
            if name == "SUPERPLANE_EXECUTION_DSN_FILE":
                await check_schema_version(connection)
            else:
                heads = await connection.fetch(
                    "SELECT version_num FROM alembic_version"
                )
                if len(heads) != 1 or heads[0]["version_num"] != required(
                    "SUPERPLANE_DOMAIN_SCHEMA_HEAD"
                ):
                    raise OperationRefused("domain migration head unavailable")
        result.append(pool)
    return result


async def maintain(transport, stop, deadline):
    renewed = asyncio.get_running_loop().time()
    while not stop.is_set():
        if datetime.now(UTC) >= deadline:
            raise OperationRefused("paid task approval expired")
        await transport.post(PREFIX + "/task/heartbeat", {})
        if asyncio.get_running_loop().time() - renewed >= 300:
            credential = await transport.post(PREFIX + "/renew", {})
            write_private(transport.run_file, credential["credential"])
            renewed = asyncio.get_running_loop().time()
        try:
            await asyncio.wait_for(stop.wait(), timeout=10)
        except TimeoutError:
            pass


async def controller_task(
    transport, operation, deadline, domain_pool, execution_pool, stop
):
    handoff_file = Path(required("SUPERPLANE_RUN_HANDOFF_FILE"))
    assignment_file = Path(required("SUPERPLANE_TASK_ASSIGNMENT_FILE"))
    socket = Path(required("SUPERPLANE_EXECUTION_SOCKET"))
    token_dir = Path(required("SUPERPLANE_EXECUTION_CREDENTIALS_DIR"))
    write_private(
        handoff_file,
        json.dumps(
            {
                "version": 1,
                "grants": [
                    {
                        "operation_id": operation.grant.lease.operation_id,
                        "attempt_id": operation.grant.lease.attempt_id,
                        "job_id": operation.job_id,
                        "not_after": deadline.isoformat(),
                    }
                ],
            }
        ),
    )
    async with AsyncExitStack() as stack:
        sky = SkyPilot(
            required("SKYPILOT_URL"), required("SKYPILOT_SERVICE_TOKEN_FILE")
        )
        stack.push_async_callback(sky.aclose)
        provider = Provider(
            sky=sky,
            workspace=Workspace(
                required("SUPERPLANE_WORKSPACE_CREDENTIALS_DIR"),
                required("SUPERPLANE_MANAGEMENT_API_SERVER"),
                authority=transport,
            ),
            domain_pool=domain_pool,
            execution_pool=execution_pool,
        )
        registry = TaskRegistry(
            original=operation,
            write_private=write_private,
            assignment_file=assignment_file,
            domain_pool=domain_pool,
            execution_pool=execution_pool,
            authority=transport,
            instance_file=handoff_file,
            token_dir=token_dir,
            submitter_id="paid-task",
            validate_plan=provider.validate_plan,
            handoff_reader=lambda: read_handoff(handoff_file),
        )
        provider.registry = registry
        server = ControllerRPCServer(
            connect=execution_pool.acquire,
            provider_call=provider,
            authenticate=registry.authenticate,
            after_step=Finalizer(provider, registry),
        )
        async with server.serve(
            str(socket), worker_gid=int(required("SUPERPLANE_WORKER_GID"))
        ):
            try:
                while not stop.is_set():
                    status = await transport.post(PREFIX + "/task/status", {})
                    if status["state"] in TERMINAL:
                        return
                    if status["cancelled"]:
                        raise OperationRefused("paid task cancelled; recovery required")
                    name = await registry.publish(operation.grant.lease.operation_id)
                    token = registry.tokens[name][0]
                    await server.dispatch(
                        {"token": token, "method": "renew", "arguments": {}}
                    )
                    if assignment_file.with_suffix(".finished").exists():
                        # Go completion is a wake-up signal, never settlement evidence.
                        status = await transport.post(PREFIX + "/task/status", {})
                        if status["state"] not in TERMINAL:
                            raise OperationRefused(
                                "worker stopped before durable settlement"
                            )
                        return
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=5)
                    except TimeoutError:
                        pass
            finally:
                registry.revoke_except(set())
                handoff_file.unlink(missing_ok=True)
                assignment_file.unlink(missing_ok=True)


async def execute(transport, original, deadline, stop):
    from .observation_only import require_selected

    require_selected(original)
    async with AsyncExitStack() as stack:
        if original["mode"] == "recovery":
            scope = await transport.post(PREFIX + "/recovery/scope", {})
            require_selected_task_mode(
                lifecycle=scope.get("operation_type") == "workspace_lifecycle"
            )
            authority = RecoveryAuthority(transport)
            await authority.recovery_scope()
            domain, execution = await pools(stack)
            if scope.get("operation_type") == "workspace_lifecycle":
                from workspace_provisioning.recovery import recover_lifecycle

                await recover_lifecycle(
                    authority,
                    SimpleNamespace(domain_pool=domain, execution_pool=execution),
                    operation_id=original["operation_id"],
                    context=SimpleNamespace(
                        connect=execution.acquire,
                        domain_connect=domain.acquire,
                        authority=authority,
                        policy_file=Path(required("SUPERPLANE_LIFECYCLE_POLICY_FILE")),
                        state_root=Path(required("SUPERPLANE_LIFECYCLE_STATE_DIR")),
                    ),
                )
                return
            if scope.get("operation_type") != "controller":
                raise OperationRefused("paid recovery operation type is unavailable")
            await recover(
                authority,
                SimpleNamespace(domain_pool=domain, execution_pool=execution),
                operation_id=original["operation_id"],
            )
            return
        data = await transport.post(
            PREFIX + "/lease", {"operation_id": original["operation_id"]}
        )
        operation = transport._verified_operation(data, original["operation_id"])
        lease = operation.grant.lease
        if (operation.job_id, lease.org_id, lease.workspace_id) != (
            original["job_id"],
            original["org_id"],
            original["workspace_id"],
        ):
            raise OperationRefused("paid lease changed original admission")
        parameters = operation.request.parameters
        phase = parameters.get("lifecycle_phase")
        lifecycle = "runtime_config_sha256" in parameters or phase is not None
        require_selected_task_mode(lifecycle=lifecycle, phase=phase)
        transport.brokered_provider = lifecycle
        if lifecycle and phase is None:
            from workspace_provisioning.artifacts import native_lifecycle_phase
            from workspace_provisioning.runtime_config import LifecycleRefused

            try:
                phase = native_lifecycle_phase(parameters)
            except LifecycleRefused:
                raise OperationRefused(
                    "paid worker lifecycle phase is missing"
                ) from None
            require_selected_task_mode(lifecycle=True, phase=phase)
        if (
            phase in LIFECYCLE_PHASES | {RETIREMENT_PHASE}
            and "runtime_config_sha256" not in parameters
        ):
            raise OperationRefused("paid worker lifecycle configuration is missing")
        if "product_run_id" in parameters:
            if lifecycle or not isinstance(original.get("adp_org_id"), str):
                raise OperationRefused("registered Product authority unavailable")
            readiness = await registered_probe(
                transport, operation, adp_org_id=original["adp_org_id"]
            )
            if not readiness["available"]:
                raise OperationRefused(
                    "registered provisioning unavailable: "
                    + ", ".join(readiness["missing"])
                )
        domain, execution = await pools(stack)
        if phase in {RETIREMENT_ACCESS_PHASE, RETIREMENT_PHASE}:
            from workspace_provisioning.retirement_access_runtime import (
                run_retirement_access,
            )

            if phase == RETIREMENT_PHASE:
                from workspace_provisioning.retirement_composer import run_retirement

                runner = run_retirement
            else:
                runner = run_retirement_access

            await runner(
                operation,
                SimpleNamespace(
                    connect=execution.acquire,
                    domain_connect=domain.acquire,
                    authority=transport,
                    policy_file=Path(required("SUPERPLANE_LIFECYCLE_POLICY_FILE")),
                    state_root=Path(required("SUPERPLANE_LIFECYCLE_STATE_DIR")),
                    base_session=boto3.Session(),
                    brokered_provider=True,
                ),
            )
        elif phase in LIFECYCLE_PHASES:
            from workspace_provisioning.runtime import run_lifecycle

            policy_file = Path(required("SUPERPLANE_LIFECYCLE_POLICY_FILE"))
            await run_lifecycle(
                operation,
                SimpleNamespace(
                    connect=execution.acquire,
                    domain_connect=domain.acquire,
                    authority=transport,
                    policy_file=policy_file,
                    state_root=Path(required("SUPERPLANE_LIFECYCLE_STATE_DIR")),
                    base_session=boto3.Session(),
                    brokered_provider=True,
                ),
            )
        else:
            await controller_task(
                transport, operation, deadline, domain, execution, stop
            )


async def run(stop):
    transport = GatewayAuthority(
        endpoint=required("ADP_EXECUTION_AUTHORITY_ENDPOINT"),
        region=required("AWS_REGION"),
        run_credential_file=required("ADP_RUN_CREDENTIAL_FILE"),
        workload_token_file=required("ADP_WORKLOAD_TOKEN_FILE"),
    )
    running = []
    try:
        task = await bootstrap(transport)
        if task is None:
            return
        original, deadline = task
        heartbeat = asyncio.create_task(maintain(transport, stop, deadline))
        execution = asyncio.create_task(execute(transport, original, deadline, stop))
        stopped = asyncio.create_task(stop.wait())
        running = [heartbeat, execution, stopped]
        done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        if execution in done:
            await execution
            if not stop.is_set():
                await transport.post(PREFIX + "/task/ack", {})
        elif heartbeat in done:
            await heartbeat
    finally:
        stop.set()
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        transport.run_file.unlink(missing_ok=True)
        await transport.aclose()


def main():
    async def entry():
        stop = asyncio.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(name, stop.set)
        await run(stop)

    try:
        asyncio.run(entry())
    except Exception as error:
        # Transport/provider exception strings may contain credentials or bodies.
        # Retain code locations without source lines, locals or exception text.
        print(
            json.dumps(
                {
                    "event": "paid_worker_stopped",
                    "exception_type": type(error).__name__,
                    "frames": [
                        {
                            "file": Path(frame.filename).name,
                            "line": frame.lineno,
                            "function": frame.name,
                        }
                        for frame in traceback.extract_tb(error.__traceback__)[-12:]
                    ],
                }
            ),
            file=sys.stderr,
        )
        raise SystemExit("paid task stopped; durable recovery required") from None
