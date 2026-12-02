"""Dispatch one protected hybrid bootstrap against the exact original EC2 node."""

import asyncio
import base64
import uuid
from datetime import UTC, datetime, timedelta

from harness_jobs.identity import OperationRefused

from .hybrid_activation import create as create_activation
from .hybrid_observation import require_original_instance, wait_for_join
from .node_command import contract_for, sdk, ssm_client
from .node_command_journal import Journal
from .node_command_plan import DOCUMENTS, canonical, digest
from .plan import Plan


async def reconcile_handle(ssm, journal, connection, row, contract, authorize):
    if row["command_id"] is not None:
        return row
    name = DOCUMENTS[contract["purpose"]][0]
    region = (
        contract["cluster_region"]
        if contract["purpose"] == "node-api-dns-tls"
        else contract["region"]
    )
    target = contract.get("managed_instance_id", contract["instance_id"])
    arn = f"arn:aws:ssm:{region}:{contract['account_id']}:document/{name}"
    await authorize()
    response = await asyncio.to_thread(
        ssm.list_commands,
        InstanceId=target,
        Filters=[
            {
                "key": "InvokedAfter",
                "value": (row["dispatched_at"] - timedelta(seconds=5)).isoformat(),
            }
        ],
        MaxResults=50,
    )
    await authorize()
    commands = response.get("Commands")
    if response.get("NextToken") or not isinstance(commands, list):
        raise OperationRefused("hybrid command acceptance uncertain; never resubmit")
    matches = [
        command
        for command in commands
        if command.get("Comment") == row["contract_sha256"]
    ]
    if len(matches) != 1:
        raise OperationRefused("hybrid command acceptance uncertain; never resubmit")
    command = matches[0]
    requested = command.get("RequestedDateTime")
    command_id = command.get("CommandId")
    try:
        valid_id = str(uuid.UUID(command_id)) == command_id
    except (TypeError, ValueError, AttributeError):
        valid_id = False
    if (
        not valid_id
        or command.get("DocumentName") not in {name, arn}
        or command.get("DocumentVersion") != "1"
        or command.get("InstanceIds") != [target]
        or command.get("Targets") not in (None, [])
        or not isinstance(requested, datetime)
        or requested.tzinfo is None
        or not row["dispatched_at"] - timedelta(seconds=5)
        <= requested
        <= row["observation_deadline"]
    ):
        raise OperationRefused("original hybrid command reconciliation differs")
    return await journal.remember_handle(connection, row, command_id)


async def execute_probe(provider, operation, target, plan, call, authorize, instances):
    from .hybrid_nodes import enrich
    from .node_command import invocation, preflight

    instances = await enrich(provider, operation, target, plan, instances, authorize)
    await preflight(provider, operation, plan, authorize)
    session, _ = await provider.session_for(operation, plan)
    ssm = ssm_client(session, plan.cluster_region)
    name, document_hash, _, seconds = DOCUMENTS["node-api-dns-tls"]
    journal = Journal(provider, operation, call, authorize)
    references = []
    for instance in sorted(instances, key=lambda item: item["InstanceId"]):
        contract = contract_for(operation, plan, instance, "node-api-dns-tls")
        async with journal.locked(contract) as (connection, row):
            references.append(row["reference"])
            if row["state"] == "prepared":
                if (
                    Plan.operation_deadline(operation) - datetime.now(UTC)
                ).total_seconds() < 75:
                    raise OperationRefused(
                        "original deadline cannot contain hybrid probe"
                    )
                row = await journal.dispatching(connection, row, seconds)
                if row is None:
                    raise OperationRefused("original hybrid probe already dispatched")
                await authorize()
                response = await asyncio.to_thread(
                    ssm.send_command,
                    InstanceIds=[contract["managed_instance_id"]],
                    DocumentName=f"arn:aws:ssm:{plan.cluster_region}:{contract['account_id']}:document/{name}",
                    DocumentVersion="1",
                    DocumentHash=document_hash,
                    DocumentHashType="Sha256",
                    TimeoutSeconds=30,
                    Parameters={
                        "Contract": [
                            base64.b64encode(canonical(contract).encode()).decode()
                        ]
                    },
                    Comment=row["contract_sha256"],
                )
                command_id = response.get("Command", {}).get("CommandId")
                try:
                    valid_id = str(uuid.UUID(command_id)) == command_id
                except (TypeError, ValueError, AttributeError):
                    valid_id = False
                if not valid_id:
                    raise OperationRefused(
                        "hybrid probe acceptance uncertain; never resubmit"
                    )
                row = await journal.remember_handle(connection, row, command_id)
                await authorize()
            if row["command_id"] is None:
                row = await reconcile_handle(
                    ssm, journal, connection, row, contract, authorize
                )
            result = None
            while datetime.now(UTC) < row["observation_deadline"]:
                result = await invocation(ssm, row, authorize)
                if result is not None:
                    break
                await asyncio.sleep(2)
            if result is None:
                raise OperationRefused("original hybrid probe deadline exhausted")
            current = await enrich(
                provider,
                operation,
                target,
                plan,
                await provider.instances(operation, plan),
                authorize,
            )
            if {item["InstanceId"] for item in current} != {
                item["InstanceId"] for item in instances
            }:
                raise OperationRefused("original hybrid allocation changed")
            matched = next(
                item for item in current if item["InstanceId"] == instance["InstanceId"]
            )
            if contract_for(operation, plan, matched, "node-api-dns-tls") != contract:
                raise OperationRefused("original hybrid probe target changed")
            await journal.result(connection, row, result)
    return references[0]


async def execute(provider, operation, target, plan, call, authorize, instances):
    if call.operation_kind == "run-node-probe":
        return await execute_probe(
            provider, operation, target, plan, call, authorize, instances
        )
    if call.operation_kind != "run-node-bootstrap" or (
        len(instances) != plan.data["node_count"]
        or len({instance["InstanceId"] for instance in instances}) != len(instances)
        or len({instance["SuperplaneRegion"] for instance in instances}) != 1
        or plan.join_path(instances[0]["SuperplaneRegion"]) != "hybrid"
    ):
        raise OperationRefused("exact hybrid command allocation unavailable")
    originals = {instance["InstanceId"]: instance for instance in instances}
    for instance in instances:
        await require_original_instance(provider, operation, plan, instance, authorize)
    name, document_hash, _, seconds = DOCUMENTS["hybrid-bootstrap"]
    session, _ = await provider.session_for(operation, plan)
    journal = Journal(provider, operation, call, authorize)
    references = []
    for instance in sorted(instances, key=lambda item: item["InstanceId"]):
        activation_id, secret_ref = await create_activation(
            provider, operation, plan, call, instance, authorize
        )
        contract = contract_for(
            operation,
            plan,
            instance,
            "hybrid-bootstrap",
            activation_id=activation_id,
            secret_ref=secret_ref,
        )
        ssm = ssm_client(session, contract["region"])
        async with journal.locked(contract) as (connection, row):
            references.append(row["reference"])
            if row["state"] == "prepared":
                for attempt in range(3):
                    info = await sdk(
                        authorize,
                        ssm.describe_instance_information,
                        Filters=[
                            {"Key": "InstanceIds", "Values": [contract["instance_id"]]}
                        ],
                        MaxResults=5,
                    )
                    nodes = info.get("InstanceInformationList", [])
                    if (
                        not info.get("NextToken")
                        and len(nodes) == 1
                        and nodes[0].get("InstanceId") == contract["instance_id"]
                        and nodes[0].get("PingStatus") == "Online"
                        and nodes[0].get("PlatformType") == "Linux"
                        and nodes[0].get("AgentVersion")
                        == plan.node_bootstrap["runtime_manifest"]["ssm_agent_version"]
                    ):
                        break
                    if attempt == 2:
                        raise OperationRefused(
                            "original hybrid EC2 SSM agent unavailable"
                        )
                    await asyncio.sleep(2)
                if (
                    Plan.operation_deadline(operation) - datetime.now(UTC)
                ).total_seconds() < 330:
                    raise OperationRefused(
                        "original deadline cannot contain hybrid join"
                    )
                fresh = await provider.instances(operation, plan)
                if {item["InstanceId"] for item in fresh} != set(originals):
                    raise OperationRefused("original hybrid allocation changed")
                selected = next(
                    item
                    for item in fresh
                    if item["InstanceId"] == contract["instance_id"]
                )
                await require_original_instance(
                    provider, operation, plan, selected, authorize
                )
                if (
                    contract_for(
                        operation,
                        plan,
                        selected,
                        "hybrid-bootstrap",
                        activation_id=activation_id,
                        secret_ref=secret_ref,
                    )
                    != contract
                ):
                    raise OperationRefused("original hybrid command binding changed")
                row = await journal.dispatching(connection, row, seconds)
                if row is None:
                    raise OperationRefused("original hybrid command already dispatched")
                await authorize()
                response = await asyncio.to_thread(
                    ssm.send_command,
                    InstanceIds=[contract["instance_id"]],
                    DocumentName=f"arn:aws:ssm:{contract['region']}:{contract['account_id']}:document/{name}",
                    DocumentVersion="1",
                    DocumentHash=document_hash,
                    DocumentHashType="Sha256",
                    TimeoutSeconds=30,
                    Parameters={
                        "Contract": [
                            base64.b64encode(canonical(contract).encode()).decode()
                        ]
                    },
                    Comment=row["contract_sha256"],
                )
                command_id = response.get("Command", {}).get("CommandId", "")
                try:
                    valid_id = str(uuid.UUID(command_id)) == command_id
                except (TypeError, ValueError, AttributeError):
                    valid_id = False
                if not valid_id:
                    raise OperationRefused(
                        "hybrid command acceptance uncertain; never resubmit"
                    )
                row = await journal.remember_handle(connection, row, command_id)
                await authorize()
            if row["command_id"] is None:
                row = await reconcile_handle(
                    ssm, journal, connection, row, contract, authorize
                )
            current = await provider.instances(operation, plan)
            if {item["InstanceId"] for item in current} != set(originals):
                raise OperationRefused("original hybrid allocation changed")
            selected = next(
                item
                for item in current
                if item["InstanceId"] == contract["instance_id"]
            )
            await require_original_instance(
                provider, operation, plan, selected, authorize
            )
            if (
                contract_for(
                    operation,
                    plan,
                    selected,
                    "hybrid-bootstrap",
                    activation_id=activation_id,
                    secret_ref=secret_ref,
                )
                != contract
            ):
                raise OperationRefused("original hybrid command binding changed")
            managed_id, node_uid, address = await wait_for_join(
                provider,
                operation,
                target,
                plan,
                selected,
                activation_id,
                authorize,
                deadline=row["observation_deadline"],
            )
            await journal.result(
                connection,
                row,
                {
                    "contract_sha256": digest(contract),
                    "activation_id": activation_id,
                    "managed_instance_id": managed_id,
                    "node_uid": node_uid,
                    "address": address,
                },
            )
    return references[0]
