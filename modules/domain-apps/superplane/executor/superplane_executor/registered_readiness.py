"""Read-only registered-target observation under the paid worker's Gateway identity."""

import asyncio
import base64
import binascii
import hashlib
import http.client
import json
import re
import ssl
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from botocore.exceptions import BotoCoreError, ClientError
from harness_jobs.identity import (
    OperationRefused,
    admitted_credential_reference,
    admitted_credential_target,
)

CHECKS = frozenset(
    {
        "executor",
        "provider_identity",
        "provider_trust",
        "provider_actions",
        "product_worker_delivery",
        "consent",
        "network",
    }
)
PREFLIGHT = "/internal/v1/controller-execution/provider-preflight"


def digest(document):
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def pinned_context(data):
    certificate = base64.b64decode(data, validate=True).decode("ascii")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=certificate)
    return context


def namespace_exists(
    session, binding, cluster, *, connection_factory=http.client.HTTPSConnection
):
    from superplane_bootstrap.closed_cleanup_kube import token

    name = binding["namespace"]
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", name) or len(name) > 63:
        raise OperationRefused("registered namespace invalid")
    endpoint = urlsplit(binding["endpoint"])
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.netloc.lower() != endpoint.hostname
        or endpoint.path not in {"", "/"}
        or endpoint.query
        or endpoint.fragment
    ):
        raise OperationRefused("registered namespace endpoint invalid")
    context = pinned_context(cluster["certificateAuthority"]["data"])
    bearer = token(
        session,
        SimpleNamespace(
            region=binding["region"],
            cluster_name=binding["cluster_arn"].rsplit("/", 1)[1],
        ),
    )
    connection = connection_factory(endpoint.hostname, 443, context=context, timeout=15)
    try:
        connection.request(
            "GET",
            "/api/v1/namespaces/" + quote(name, safe=""),
            headers={"Authorization": "Bearer " + bearer, "Accept": "application/json"},
        )
        response = connection.getresponse()
        raw = response.read(65537)
        if response.status != 200 or len(raw) > 65536:
            return False
        namespace = json.loads(raw)
        if (
            namespace.get("metadata", {}).get("name") != name
            or namespace.get("metadata", {}).get("uid") != binding["namespace_uid"]
        ):
            raise OperationRefused("registered namespace changed")
        return namespace.get("status", {}).get("phase") == "Active"
    finally:
        connection.close()


def spot_launch_permission(session, probe):
    ec2 = session.client("ec2", region_name=probe["region"])
    instance_types = ec2.describe_instance_types(
        InstanceTypes=[probe["instance_type"]]
    )["InstanceTypes"]
    if (
        len(instance_types) != 1
        or instance_types[0].get("InstanceType") != probe["instance_type"]
        or not any(
            type(gpu.get("Count")) is int and gpu["Count"] > 0
            for gpu in instance_types[0].get("GpuInfo", {}).get("Gpus", [])
        )
    ):
        return False
    try:
        ec2.run_instances(
            ImageId=probe["image_id"],
            InstanceType=probe["instance_type"],
            SubnetId=probe["subnet_id"],
            SecurityGroupIds=probe["security_group_ids"],
            IamInstanceProfile={"Arn": probe["instance_profile_arn"]},
            InstanceMarketOptions={
                "MarketType": "spot",
                "SpotOptions": {"SpotInstanceType": "one-time"},
            },
            MinCount=1,
            MaxCount=1,
            TagSpecifications=[
                {
                    "ResourceType": kind,
                    "Tags": [
                        {"Key": "superplane-capacity", "Value": "sp-registration-probe"}
                    ],
                }
                for kind in ("instance", "volume", "network-interface")
            ],
            DryRun=True,
        )
    except ClientError as exc:
        return exc.response.get("Error", {}).get("Code") == "DryRunOperation"
    raise OperationRefused("registered Spot dry-run proof unavailable")


async def observe_target(authority, operation, binding, profile=None):
    """Use the delivered Product session, never ambient worker credentials."""
    from .provider_session import session_for

    async def select(region):
        return await session_for(authority, operation, region)

    return {
        **await observe_bound_target(binding, profile, select),
        "product_worker_delivery": True,
    }


async def observe_bound_target(binding, profile, select):
    """Inspect an exact target using only an already authorized session selector."""
    from superplane_contracts.registered_profiles import (
        valid_binding,
        valid_provider_probe,
    )

    if not valid_binding(binding):
        raise OperationRefused("registered target invalid")
    session = await select(binding["region"])
    if session._superplane_role_arn != binding["role_arn"]:
        raise OperationRefused("registered provider role unavailable")

    def read():
        identity = session.client(
            "sts", region_name=binding["region"]
        ).get_caller_identity()
        expected = (
            f"arn:aws:sts::{binding['aws_account_id']}:assumed-role/"
            f"{binding['role_arn'].rsplit('/', 1)[1]}/"
        )
        if (
            identity.get("Account") != binding["aws_account_id"]
            or not isinstance(identity.get("Arn"), str)
            or not re.fullmatch(
                re.escape(expected) + r"[A-Za-z0-9+=,.@_-]+", identity["Arn"]
            )
            or not isinstance(identity.get("UserId"), str)
            or identity["UserId"].split(":", 1)[0] != session._superplane_role_id
            or identity["UserId"].split(":", 1)[-1]
            != identity["Arn"].rsplit("/", 1)[-1]
        ):
            raise OperationRefused("registered provider identity changed")
        cluster = session.client("eks", region_name=binding["region"]).describe_cluster(
            name=binding["cluster_arn"].rsplit("/", 1)[1]
        )["cluster"]
        created = cluster["createdAt"]
        if (
            cluster["arn"] != binding["cluster_arn"]
            or cluster["endpoint"] != binding["endpoint"]
            or cluster["status"] != "ACTIVE"
            or not isinstance(created, datetime)
            or created.tzinfo is None
            or datetime.fromisoformat(binding["cluster_created_at"]) != created
        ):
            raise OperationRefused("registered provider target changed")
        return namespace_exists(session, binding, cluster)

    try:
        network = await asyncio.to_thread(read)
        probes = (
            profile.get("plan", {}).get("provider_probe")
            if isinstance(profile, dict)
            else None
        )
        permitted = False
        if probes is not None:
            if not valid_provider_probe(profile["plan"], binding):
                raise OperationRefused("registered Spot probe invalid")
            permitted = True
            for probe in probes:
                selected = session
                if probe["region"] != binding["region"]:
                    selected = await select(probe["region"])
                    if (
                        selected._superplane_role_arn != session._superplane_role_arn
                        or selected._superplane_role_id != session._superplane_role_id
                    ):
                        raise OperationRefused("registered provider role changed")
                permitted = await asyncio.to_thread(
                    spot_launch_permission, selected, probe
                )
                if not permitted:
                    break
    except OperationRefused:
        raise
    except (
        BotoCoreError,
        ClientError,
        binascii.Error,
        OSError,
        ssl.SSLError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise OperationRefused("registered provider observation unavailable") from None
    return {
        "provider_identity": True,
        "provider_trust": True,
        "network": network,
        "provider_actions": permitted,
    }


def validate_preflight(response, operation, binding):
    """Validate read-only Product metadata; this is never worker delivery proof."""
    credential, service, _ = admitted_credential_reference(
        operation.request_payload, operation.plan_digest
    )
    provider, account_id = admitted_credential_target(
        operation.request_payload, operation.plan_digest
    )
    lease = operation.grant.lease
    try:
        expiry = datetime.fromisoformat(response["authority_expires_at"])
        expected = {
            "version": 2,
            "admits_work": False,
            "operation_id": lease.operation_id,
            "org_id": lease.org_id,
            "workspace_id": lease.workspace_id,
            "credential_id": credential,
            "account_id": account_id,
            "role_arn": binding["role_arn"],
            "product_id": binding["product_id"],
            "project_id": binding["project_id"],
            "product_run_id": operation.request.parameters["product_run_id"],
            "binding_digest": digest(binding),
        }
        if (
            provider != "aws"
            or service != "aws"
            or credential != binding["credential_reference_id"]
            or account_id != binding["aws_account_id"]
            or any(response.get(key) != value for key, value in expected.items())
            or response.get("checks")
            != {"product_worker_delivery": False, "consent": True}
            or expiry.tzinfo is None
            or not datetime.now(UTC) < expiry
        ):
            raise ValueError("incomplete registered preflight")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OperationRefused("registered Product authority unavailable") from None
    return expiry


def admitted_preflight(response, operation):
    """Bind current metadata to the immutable admitted registration digest."""
    from superplane_contracts.registered_profiles import (
        REGISTRATION_FIELDS,
        valid_binding,
    )

    target = response.get("registered_target") if isinstance(response, dict) else None
    if (
        not isinstance(target, dict)
        or set(target)
        != REGISTRATION_FIELDS | {"schema_version", "name", "cluster_name"}
        or target["schema_version"] != 1
        or any(
            not isinstance(target[key], str) or not target[key]
            for key in ("name", "cluster_name")
        )
    ):
        raise OperationRefused("registered Product target changed")
    binding = {key: target[key] for key in REGISTRATION_FIELDS}
    if not valid_binding(binding) or digest(
        binding
    ) != operation.request.parameters.get("registered_binding_sha256"):
        raise OperationRefused("registered Product target changed")
    return binding, validate_preflight(response, operation, binding)


def inspector(authority, operation, *, observe=None):
    """Bind a protected Gateway preflight to the installed profile and operation."""

    if observe is None:
        observe = observe_target

    async def inspect(binding, profile_id, profile):
        request = operation.request
        lease = operation.grant.lease
        credential, service, _ = admitted_credential_reference(
            operation.request_payload, operation.plan_digest
        )
        provider, account_id = admitted_credential_target(
            operation.request_payload, operation.plan_digest
        )
        run_id = request.parameters.get("product_run_id")
        if (
            provider != "aws"
            or service != "aws"
            or credential != binding["credential_reference_id"]
            or account_id != binding["aws_account_id"]
            or not isinstance(run_id, str)
            or not 1 <= len(run_id) <= 255
        ):
            raise OperationRefused("registered Product authority unavailable")
        response = await authority.post(
            PREFLIGHT, {"operation_id": lease.operation_id, "region": binding["region"]}
        )
        validate_preflight(response, operation, binding)
        observed = await observe(authority, operation, binding, profile)
        if (
            not isinstance(observed, dict)
            or not observed.keys() <= CHECKS - {"consent", "executor"}
            or any(type(value) is not bool for value in observed.values())
        ):
            raise OperationRefused("registered provider observation unavailable")
        try:
            response = await authority.post(
                PREFLIGHT,
                {"operation_id": lease.operation_id, "region": binding["region"]},
            )
            validate_preflight(response, operation, binding)
        except (KeyError, TypeError, ValueError):
            raise OperationRefused("registered Product authority unavailable")
        return {
            "version": 1,
            "operation_id": lease.operation_id,
            "profile_id": profile_id,
            "binding_digest": digest(binding),
            "profile_digest": digest(profile),
            "checked_at": datetime.now(UTC).isoformat(),
            "checks": {
                key: observed.get(key, False)
                for key in CHECKS - {"executor", "consent"}
            }
            | {"executor": True, "consent": True},
        }

    return inspect
