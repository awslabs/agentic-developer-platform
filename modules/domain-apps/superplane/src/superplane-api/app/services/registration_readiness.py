"""Read-only registration readiness using an ephemeral, authenticated Product session."""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from harness_jobs.identity import OperationRefused
from superplane_executor.registered_readiness import observe_bound_target

from app.config import settings
from app.services.registered_profiles import (
    REGISTRATION_FIELDS,
    installed_profile,
    probe_installed_adapter,
    valid_binding,
)

REGISTRATION_CHECKS = (
    "execution_plan",
    "operation_runtime",
    "producer",
    "installed_worker",
    "provider_identity",
    "provider_trust",
    "provider_actions",
    "credential_route",
    "consent",
    "target_access",
)


async def registration_runtime_checks(composition, org_id):
    from app.adapters.operation_dispatch import OperationDispatcher
    from app.installation import runtime_dependencies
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
        expected = {**expected_lifecycle_binding(), "worker_mode": mode}
        checks["producer"] = await dispatcher.ready(str(org_id))
        checks["installed_worker"] = await dispatcher.binding_ready(
            str(org_id), expected
        )
    except Exception:
        return checks
    return checks


def _connection_scope(connection):
    return {
        key: connection.get(key)
        for key in (
            "id",
            "service",
            "credential_type",
            "provider",
            "scope",
            "product_id",
            "scopes",
            "expires_at",
            "strict",
            "agent_consent",
        )
    }


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _caller_scope(caller):
    try:
        if caller.principal.account_type != "human" or not caller.source_org_id:
            return None
        return (
            caller.principal.org_id,
            caller.principal.subject,
            caller.source_org_id,
        )
    except AttributeError:
        return None


async def probe_registration_readiness(
    org_id,
    caller,
    operation_id,
    binding,
    deadline,
    *,
    connection,
    session,
    revalidate,
    path=None,
    composition=None,
):
    """Return a fresh profile proof, or refuse before any registration write.

    The registration handler supplies its verified caller, inspected binding and
    in-memory Product session. ``revalidate`` repeats live caller, Product and
    target inspection and returns (caller, binding, connection); it runs on both
    sides of provider I/O. No workspace, ProjectRun or paid lease is involved.
    """
    unavailable = {
        "available": False,
        "profiles": [],
        "missing": ["registration_authority"],
    }
    scope = _caller_scope(caller)
    try:
        UUID(str(operation_id))
        if (
            scope is None
            or scope[0] != str(org_id)
            or not isinstance(operation_id, str)
            or not operation_id
            or not isinstance(binding, dict)
            or set(binding)
            != REGISTRATION_FIELDS | {"schema_version", "name", "cluster_name"}
            or binding.get("schema_version") != 1
            or not valid_binding({key: binding[key] for key in REGISTRATION_FIELDS})
            or not isinstance(deadline, datetime)
            or deadline.tzinfo is None
            or not datetime.now(UTC)
            < deadline
            <= datetime.now(UTC) + timedelta(seconds=120)
            or not callable(revalidate)
            or not isinstance(connection, dict)
            or connection.get("id") != binding["credential_reference_id"]
            or connection.get("product_id") != binding["product_id"]
            or connection.get("scopes", {}).get("role_arn") != binding["role_arn"]
            or connection["scopes"].get("account_id") != binding["aws_account_id"]
            or not isinstance(session, dict)
            or not all(
                isinstance(session.get(key), str) and session[key]
                for key in (
                    "access_key_id",
                    "secret_access_key",
                    "session_token",
                    "expiration",
                )
            )
        ):
            return unavailable
        if connection.get("agent_consent") is not True:
            return {**unavailable, "missing": ["consent"]}
        expiry = datetime.fromisoformat(session["expiration"])
        if expiry.tzinfo is None or not datetime.now(UTC) < expiry <= datetime.now(
            UTC
        ) + timedelta(minutes=15):
            return unavailable

        runtime_checks = {}

        async def current():
            fresh_caller, fresh_binding, fresh_connection = await revalidate()
            current_authority = (
                _caller_scope(fresh_caller) == scope
                and fresh_binding == binding
                and _connection_scope(fresh_connection) == _connection_scope(connection)
                and datetime.now(UTC) < min(expiry, deadline)
            )
            if not current_authority:
                return False
            runtime_checks.update(
                await registration_runtime_checks(composition, org_id)
            )
            return all(
                runtime_checks.get(name) is True
                for name in ("operation_runtime", "producer", "installed_worker")
            )

        if not await current():
            return {
                **unavailable,
                "missing": [
                    name for name, passed in runtime_checks.items() if not passed
                ]
                or unavailable["missing"],
            }
        selected = boto3.Session(
            aws_access_key_id=session["access_key_id"],
            aws_secret_access_key=session["secret_access_key"],
            aws_session_token=session["session_token"],
            region_name=binding["region"],
        )
        selected._session.set_default_client_config(
            Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1})
        )
        pinned_role_id = None

        async def select(region):
            nonlocal pinned_role_id
            if datetime.now(UTC) >= min(expiry, deadline):
                raise OperationRefused("registration session expired")
            identity = await asyncio.to_thread(
                lambda: selected.client("sts", region_name=region).get_caller_identity()
            )
            expected = (
                rf"arn:aws:sts::{re.escape(binding['aws_account_id'])}:assumed-role/"
                rf"{re.escape(binding['role_arn'].rsplit('/', 1)[1])}/[A-Za-z0-9+=,.@_-]+"
            )
            if (
                identity.get("Account") != binding["aws_account_id"]
                or not isinstance(identity.get("Arn"), str)
                or re.fullmatch(expected, identity["Arn"]) is None
                or not isinstance(identity.get("UserId"), str)
                or re.fullmatch(
                    r"AROA[A-Z0-9]{17}", identity["UserId"].split(":", 1)[0]
                )
                is None
                or identity["UserId"].split(":", 1)[-1]
                != identity["Arn"].rsplit("/", 1)[-1]
                or (
                    pinned_role_id is not None
                    and identity["UserId"].split(":", 1)[0] != pinned_role_id
                )
            ):
                raise OperationRefused("registration Product session changed")
            pinned_role_id = identity["UserId"].split(":", 1)[0]
            selected._superplane_role_arn = binding["role_arn"]
            selected._superplane_role_id = pinned_role_id
            return selected

        proofs = {}

        async def inspect(actual, profile_id, profile):
            from app.services.registered_dispatch import (
                validate_registration_profile,
            )

            try:
                validate_registration_profile(
                    org_id, operation_id, actual, profile_id, profile
                )
            except (KeyError, TypeError, ValueError, OperationRefused):
                return {
                    "version": 1,
                    "operation_id": operation_id,
                    "profile_id": profile_id,
                    "binding_digest": _digest(actual),
                    "profile_digest": _digest(profile),
                    "checked_at": datetime.now(UTC).isoformat(),
                    "checks": {"execution_plan": False},
                }
            observed = await observe_bound_target(
                {key: actual[key] for key in REGISTRATION_FIELDS}, profile, select
            )
            proof = dict(
                version=1,
                operation_id=operation_id,
                profile_id=profile_id,
                binding_digest=_digest(actual),
                profile_digest=_digest(profile),
                checked_at=datetime.now(UTC).isoformat(),
                checks={
                    name: observed.get(name, False)
                    for name in (
                        "provider_identity",
                        "provider_trust",
                        "provider_actions",
                    )
                }
                | runtime_checks
                | {
                    "execution_plan": True,
                    "credential_route": True,
                    "consent": True,
                    "target_access": observed.get("network", False),
                },
            )
            proofs[profile_id] = proof
            return proof

        policy_path = (
            path if path is not None else settings.superplane_controller_profiles_file
        )
        result = await probe_installed_adapter(
            policy_path,
            org_id,
            scope[2],
            binding,
            inspect,
            operation_id=operation_id,
            required_checks=REGISTRATION_CHECKS,
        )
        if not await current():
            return {
                **unavailable,
                "missing": [
                    name for name, passed in runtime_checks.items() if not passed
                ]
                or unavailable["missing"],
            }
        if not result["available"]:
            return result
        for profile_id in result["profiles"]:
            if (
                _digest(
                    installed_profile(
                        policy_path, org_id, scope[2], profile_id, binding
                    )
                )
                != proofs[profile_id]["profile_digest"]
            ):
                return unavailable
        proof = proofs[result["profiles"][0]]
        return {
            **result,
            "operation_id": operation_id,
            "binding_digest": _digest(binding),
            "profile_digest": proof["profile_digest"],
            "checked_at": proof["checked_at"],
            "checks": proof["checks"],
        }
    except (
        OperationRefused,
        BotoCoreError,
        ClientError,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return unavailable
