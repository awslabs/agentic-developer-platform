"""Image-local installation checks and migration runner. Never prints tool errors.

Run with the image's Python entrypoint, not its default Uvicorn entrypoint.
Production adapters must be composed in the image: request/config booleans cannot
turn a missing trust provider into an available capability.
"""

import argparse
import asyncio
import json
import os
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.capability_probes import probe_all
from app.composition import compose
from app.config import require_database_url, settings
from app.schema_boundary import connect_args, schema_name


async def capability_details() -> dict[str, dict]:
    """Per-port probe reports: what each configured adapter actually refused.

    The richer form, for the readout an operator reads. Each entry carries the
    gate's verdict (``composed``), the contract suite's stricter one
    (``conformant``), the probe verdicts observed, and the offline-only limitation
    that travels with every conformance report.

    **Composes first (#5535).** This module is the packaged image's entry point —
    ``python -m app.installation capabilities`` — and it does not import
    ``app.main``, where composition used to live. So the installer's preflight
    probed an uncomposed process and reported all four ports absent *regardless of
    configuration*, including the one port that has a production adapter. The
    installer requires all four true, so the gate was unsatisfiable by any
    deployment. Calling ``compose`` here is what makes the preflight answer a
    question about the deployment rather than about which module happened to be
    imported.

    Composition is idempotent and never displaces an already-installed adapter, so
    calling it here is safe when the lifespan has already run (the
    ``/internal/installation`` router reaches this code inside a live server).

    Each report carries ``composition``: what composition did about that port and
    why. It explains a ``composed: false`` — "no vault URL configured" and "the
    vault refused the probe" are different faults with different fixes — and it can
    never turn one into a true, because ``composed`` remains the probe's answer.
    """
    composition = compose()
    details = await probe_all()
    explained = composition.summary()
    for port, report in details.items():
        if port in explained:
            report["composition"] = explained[port]
    return details


def capabilities_from(details: dict[str, dict]) -> dict[str, bool]:
    """Fold probe reports into the four booleans the existing consumers read.

    ``.get("composed") is True`` rather than a truthiness test: a report missing
    the key is a bug in the probe layer, and the safe reading of "I could not tell"
    is False. Defaulting a missing key to True is how a gate silently stops gating.
    """
    return {name: report.get("composed") is True for name, report in details.items()}


async def capabilities_async() -> dict[str, bool]:
    """The capability booleans, for callers already inside an event loop.

    Two of the four consumers — the FastAPI boot gate and the ``/internal/installation``
    router — run in a running loop, where ``asyncio.run`` raises. They call this;
    the CLI calls the sync wrapper below.
    """
    return capabilities_from(await capability_details())


async def runtime_dependencies(composition) -> dict[str, bool]:
    """Check live store and authority contracts without minting any workspace grant.

    The image-local capability preflight is offline; this check only runs inside
    the serving API. Worker binding remains a separate per-organization check.
    """
    from app.adapters.harness_operation_facade import HarnessOperationFacade
    from app.database import engine
    from app.services.provisioning import get_operation_facade

    result = {
        "operation_store": False,
        "authority": False,
        "lifecycle_registry": False,
    }
    connections = getattr(composition, "_connections", None)
    facade = get_operation_facade()
    if (
        connections is None
        or not connections.opened
        or not isinstance(facade, HarnessOperationFacade)
        or getattr(composition, "_installed", {}).get("operation_facade") is not facade
    ):
        return result
    try:
        async with asyncio.timeout(10):
            await connections.ensure_ready()
            result["operation_store"] = True
            await _read_runtime_tables(engine, result)
    except Exception:
        return result
    return result


async def _read_runtime_tables(engine, result):
    async with engine.connect() as connection:
        for table, column in (
            ("organization_grants", "org_id, principal, permissions, revoked_at"),
            (
                "workspace_grants",
                "org_id, workspace_id, principal, permissions, revoked_at",
            ),
            (
                "operation_approvals",
                "org_id, workspace_id, requester, plan_digest, expires_at, revoked",
            ),
        ):
            await connection.execute(text(f"SELECT {column} FROM {table} LIMIT 0"))
        result["authority"] = True
        await connection.execute(
            text(
                "SELECT operation_id, org_id, workspace_id, phase, plan_digest "
                "FROM workspace_lifecycle_control_operations LIMIT 0"
            )
        )
        result["lifecycle_registry"] = True


async def registration_runtime_checks(composition, org_id):
    from app.adapters.operation_dispatch import OperationDispatcher
    from app.operation_activation import (
        expected_lifecycle_binding,
        require_admission_enabled,
    )
    from app.services.provisioning import get_operation_facade

    checks = dict.fromkeys(("operation_runtime", "producer", "installed_worker"), False)
    try:
        require_admission_enabled()
        mode = settings.superplane_paid_worker_mode
        if mode not in {"native-controller", "native-lifecycle"}:
            return checks
        dispatcher = getattr(composition, "dispatcher", None)
        facade = get_operation_facade()
        if (
            not isinstance(dispatcher, OperationDispatcher)
            or getattr(facade, "_lifecycle_verify", None) != dispatcher.binding_ready
        ):
            return checks
        dependencies = await runtime_dependencies(composition)
        checks["operation_runtime"] = all(
            dependencies.get(name) is True for name in ("operation_store", "authority")
        )
        expected = {
            **expected_lifecycle_binding(), "worker_mode": mode, "state": "executable"
        }
        checks["producer"] = await dispatcher.ready(str(org_id))
        checks["installed_worker"] = await dispatcher.binding_ready(
            str(org_id), expected
        )
    except Exception:
        return checks
    return checks


async def prepared_lifecycle_binding(composition, dependencies=None) -> bool:
    """Only local configuration and current dependencies; not an installed proof."""
    from app.adapters.operation_dispatch import OperationDispatcher
    from app.operation_activation import (
        expected_lifecycle_binding,
        require_admission_enabled,
    )
    from app.services.provisioning import ProvisioningUnavailable, get_operation_facade

    if dependencies is None:
        dependencies = await runtime_dependencies(composition)
    if not all(
        dependencies.get(key) is True
        for key in ("operation_store", "authority", "lifecycle_registry")
    ):
        return False
    try:
        require_admission_enabled(lifecycle=True)
        expected_lifecycle_binding()
    except ProvisioningUnavailable:
        return False
    dispatcher = getattr(composition, "dispatcher", None)
    facade = get_operation_facade()
    return (
        isinstance(dispatcher, OperationDispatcher)
        and dispatcher.enabled
        and getattr(facade, "_lifecycle_verify", None) == dispatcher.binding_ready
    )


def capabilities() -> dict[str, bool]:
    """The capability booleans, for synchronous callers (the CLI).

    Same four keys and same fail-closed direction as the ``is not None`` check this
    replaces — but each boolean is now established by calling the adapter and
    requiring it to refuse an unauthorized probe, so an object that merely exists
    no longer answers True. See ``app/capability_probes.py`` for why an
    unauthorized read is the safe question to ask on every boot.

    Refuses to run inside an existing loop rather than silently returning something
    wrong: ``asyncio.run`` would raise a confusing "cannot be called from a running
    event loop" from deep in the call, and the correct fix is always to await
    ``capabilities_async`` instead.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(capabilities_async())
    raise RuntimeError("capabilities() is synchronous; await capabilities_async()")


async def database_check(
    *, migrating: bool = False, verify_role_default: bool = False
) -> dict:
    from app.database import engine

    schema = schema_name(settings.superplane_db_schema)
    if schema is None:
        raise ValueError("isolated schema required")
    if verify_role_default:
        # SkyPilot uses a different driver. Verify the server-side role default,
        # rather than assuming asyncpg's per-connection override applies to it.
        raw_engine = create_async_engine(
            require_database_url(),
            connect_args=connect_args("", require_database_url()),
        )
        try:
            async with raw_engine.connect() as raw:
                actual = (
                    await raw.execute(text("SELECT current_schema()"))
                ).scalar_one()
                if actual != schema:
                    raise ValueError("database role default schema is not isolated")
        finally:
            await raw_engine.dispose()
    async with engine.connect() as connection:
        # Search-path isolation alone does not remove a role's right to mutate
        # qualified gateway tables. Verify actual privileges before migration.
        row = (
            await connection.execute(
                text(
                    "SELECT current_database(), current_schema(), current_user, "
                    "rolsuper, rolcreatedb, rolcreaterole, rolbypassrls "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
        ).one()
        if row[1] != schema or any(row[3:]):
            raise ValueError("database role/schema boundary refused")
        escalation = (
            await connection.execute(
                text(
                    "SELECT has_database_privilege(current_user,current_database(),'CREATE') "
                    "OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user))"
                )
            )
        ).scalar_one()
        if escalation:
            raise ValueError("database role can acquire authority outside the schema")
        expected_db = os.environ.get("SUPERPLANE_EXPECTED_DATABASE")
        if expected_db and row[0] != expected_db:
            raise ValueError("wrong database")
        outside = (
            await connection.execute(
                text(
                    "SELECT count(*) FROM pg_namespace n WHERE n.nspname <> :schema "
                    "AND n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema' "
                    "AND (has_schema_privilege(current_user, n.oid, 'CREATE') OR EXISTS ("
                    "SELECT 1 FROM pg_class c WHERE c.relnamespace=n.oid "
                    "AND c.relkind IN ('r','p','v','m','f') "
                    "AND has_table_privilege(current_user,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')))"
                ),
                {"schema": schema},
            )
        ).scalar_one()
        if outside:
            raise ValueError("role can mutate another schema")
        if migrating:
            can_create = (
                await connection.execute(
                    text(
                        "SELECT has_schema_privilege(current_user, :schema, 'CREATE')"
                    ),
                    {"schema": schema},
                )
            ).scalar_one()
            if not can_create:
                raise ValueError("migration role lacks domain DDL authority")
        present = (
            await connection.execute(
                text("SELECT to_regclass(:table)"),
                {"table": f"{schema}.alembic_version"},
            )
        ).scalar_one()
        revision = None
        if present:
            revisions = (
                (
                    await connection.execute(
                        text(f'SELECT version_num FROM "{schema}".alembic_version')
                    )
                )
                .scalars()
                .all()
            )
            if len(revisions) != 1:
                raise ValueError("ambiguous deployed migration head")
            revision = revisions[0]
        return {
            "database": row[0],
            "schema": schema,
            "revision": revision,
            "role": row[2],
        }


def image_contract() -> dict:
    """Packaged entrypoints and pure rejection checks, never live authority."""
    from harness_jobs.facade import OperationFacadeService
    from harness_jobs.identity import OperationRefused
    from superplane_contracts import API_CAPABILITY_PORTS
    from superplane_contracts.version import CONTRACT_VERSION, check_version
    from superplane_executor.deployment_plan import build_deployment_preview

    from app.adapters.adp_vault_client import AdpVaultClient
    from app.adapters.operation_dispatch import OperationDispatcher, ProducerTransport

    for owner, methods in (
        (OperationFacadeService, ("open_operation", "report_progress")),
        (OperationDispatcher, ("ready", "deliver", "recover_once")),
        (ProducerTransport, ("post",)),
        (AdpVaultClient, ("read",)),
    ):
        if not all(callable(getattr(owner, method, None)) for method in methods):
            raise ValueError("required packaged adapter entrypoint is missing")
    if (
        check_version(None, None).accepted
        or check_version("unsupported", "unsupported").accepted
    ):
        raise ValueError("packaged contract accepts unknown versions")
    try:
        build_deployment_preview(
            org_id="image-contract",
            workspace_id="image-contract",
            request_id="invalid",
            profile_id="invalid",
            profile={},
            target={},
            name="image-contract",
            model_options={},
        )
    except OperationRefused:
        pass
    else:
        raise ValueError("packaged profile builder accepted an invalid request")
    return {
        "image_contract_version": 1,
        "contract_version": CONTRACT_VERSION,
        "required_ports": sorted(API_CAPABILITY_PORTS),
        "configuration_verified": False,
        "authority_verified": False,
        "production_ready": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "adapter-stage",
            "adapter-active",
            "image-contract",
            "capabilities",
            "management-capabilities",
            "database",
            "migrate",
            "readiness",
        ),
    )
    parser.add_argument("--org-id", type=uuid.UUID)
    args = parser.parse_args(argv)
    if args.org_id is not None and args.action != "readiness":
        parser.error("--org-id is only supported for readiness")
    try:
        if args.action in {"adapter-stage", "adapter-active"}:
            import sys

            from app.adapter_stage import verify_stage

            expected = json.loads(sys.stdin.read(65537))
            print(
                json.dumps(
                    asyncio.run(
                        verify_stage(expected, active=args.action == "adapter-active")
                    )
                )
            )
            return 0
        if args.action == "image-contract":
            print(json.dumps(image_contract()))
            return 0
        if args.action == "management-capabilities":
            import httpx

            from app.main import app
            from app.management import management_only

            async def probe_management():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://image-local",
                ) as client:
                    health = await client.get("/health")
                    registration = await client.post(
                        "/internal/controller/reconcile", json={}
                    )
                    administration = await client.get("/workspaces")
                    legacy = await client.post("/internal/vault-sync/trigger", json={})
                    return (
                        management_only()
                        and health.json().get("domain_auth_enforced") is True
                        and registration.status_code
                        == administration.status_code
                        == 401
                        and legacy.status_code == 503
                    )

            supported = asyncio.run(probe_management())
            print(
                json.dumps(
                    {
                        "controller_management": supported,
                        "governed_provisioning": False,
                        "database_verified": False,
                    }
                )
            )
            return 0 if supported else 2
        if args.action == "readiness":
            import httpx

            grant = next(
                x
                for x in json.loads(settings.observation_submitters)
                if "budget_monitor/global" in x.get("lease_scopes", [])
            )
            result = httpx.get(
                "http://127.0.0.1:8000/internal/installation",
                headers={"Authorization": grant["credential"]},
                timeout=10,
                follow_redirects=False,
                **({"params": {"org_id": str(args.org_id)}} if args.org_id else {}),
            )
            result.raise_for_status()
            print(json.dumps(result.json()))
            return 0
        if args.action == "capabilities":
            details = asyncio.run(capability_details())
            result = capabilities_from(details)
            # `capabilities` keeps the exact shape the installer's preflight parses
            # (`runner.py:288`). `probes` is additive, so a refusal says which probe
            # failed instead of only that something did — the old output left an
            # operator with four booleans and no next step.
            print(json.dumps({"capabilities": result, "probes": details}))
            return 0 if all(result.values()) else 2
        result = asyncio.run(
            database_check(migrating=args.action == "migrate", verify_role_default=True)
        )
        if args.action == "migrate":
            from alembic.config import Config
            from alembic.script import ScriptDirectory

            from alembic import command
            from app.database import engine

            expected = os.environ["SUPERPLANE_EXPECTED_SCHEMA"]
            config = Config("/app/alembic.ini")
            script = ScriptDirectory.from_config(config)
            if script.get_heads() != [expected]:
                raise ValueError("image schema differs from release")
            if result["revision"] is not None:
                script.get_revision(result["revision"])
            command.upgrade(config, expected)
            # asyncio.run uses a fresh event loop; discard the old asyncpg pool.
            engine.sync_engine.dispose(close=False)
            result = asyncio.run(database_check(migrating=True))
            if result["revision"] != expected:
                raise ValueError("migration did not reach the exact release schema")
        print(json.dumps(result))
        return 0
    except Exception:
        # SQLAlchemy/asyncpg errors can embed connection strings or statement
        # parameters. The named stage plus a refusal is sufficient for receipts.
        print(
            json.dumps(
                {
                    "error": f"{args.action} refused; verify domain database, privileges, image capabilities and schema"
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
