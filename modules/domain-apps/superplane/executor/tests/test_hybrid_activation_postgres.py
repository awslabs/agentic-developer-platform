"""Exact activation intent and redacted SecureString delivery under a real journal."""

import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor import node_runner
from superplane_executor.hybrid_activation import create, identity
from superplane_executor.node_command import contract_for
from superplane_executor.plan import Plan

from tests.conftest import requires_postgres

pytestmark = requires_postgres
pytest_plugins = ("test_node_command_postgres",)

ACTIVATION = "12345678-1234-1234-1234-123456789abc"
CODE = "FixtureActivationCode0123456789"


@pytest.fixture
async def hybrid(native_command):
    original = native_command
    plan = Plan(
        {
            **original.plan.data,
            "cluster_arn": "arn:aws:eks:us-west-2:123456789012:cluster/approved",
            "regions": original.plan.region_bindings,
            "service_cidr": "172.20.0.0/16",
        },
        "original",
        (),
        network=original.plan.network,
        node_bootstrap={
            **original.plan.node_bootstrap,
            "hybrid": {
                "role_arn": "arn:aws:iam::123456789012:role/hybrid",
                "role_id": "AROA" + "A" * 16,
                "trust_sha256": "b" * 64,
                "wrapper_sha256": "e" * 64,
                "nodeadm_commit": node_runner.HYBRID_NODEADM_COMMIT,
                "nodeadm_sha256": "f" * 64,
                "secret_key_arn": "arn:aws:kms:us-west-2:123456789012:key/12345678-1234-1234-1234-123456789abc",
            },
        },
        spot_only=True,
    )
    original.instance["SuperplaneRegion"] = "us-east-1"
    original.instance["Tags"].append(
        {"Key": "ray-cluster-name", "Value": plan.cloud_cluster_name}
    )
    async with original.domain.acquire() as connection:
        await connection.execute(
            """ALTER TABLE controller_node_commands
 DROP CONSTRAINT controller_node_commands_purpose_check,
 ADD CONSTRAINT controller_node_commands_purpose_check
 CHECK (purpose IN ('node-bootstrap','node-api-dns-tls','hybrid-bootstrap'))"""
        )
        await connection.execute(
            """CREATE TABLE controller_hybrid_activations (
 reference text PRIMARY KEY,operation_id text NOT NULL,org_id text NOT NULL,
 workspace_id text NOT NULL,allocation_id text NOT NULL,plan_digest text NOT NULL,
 step_key text NOT NULL,instance_id text NOT NULL,region text NOT NULL,
 cluster_region text NOT NULL,account_id text NOT NULL,secret_ref text NOT NULL,
 activation_id text,state text NOT NULL DEFAULT 'prepared',
 UNIQUE(operation_id,instance_id),
 CHECK(state IN ('prepared','creating','created','publishing','published','uncertain','cleaning','cleaned'))
 )"""
        )
    ssm = SimpleNamespace(
        describe_activations=Mock(return_value={"ActivationList": []}),
        create_activation=Mock(
            return_value={"ActivationId": ACTIVATION, "ActivationCode": CODE}
        ),
        put_parameter=Mock(return_value={"Version": 1}),
        describe_parameters=Mock(return_value={"Parameters": []}),
        list_tags_for_resource=Mock(return_value={"TagList": []}),
    )
    session = SimpleNamespace(client=Mock(return_value=ssm))
    original.provider.session_for = AsyncMock(return_value=(session, "original-role"))
    return SimpleNamespace(
        provider=original.provider,
        operation=original.operation,
        plan=plan,
        call=original.call,
        instance=original.instance,
        authorize=original.authorize,
        domain=original.domain,
        ssm=ssm,
        session=session,
    )


def observed_aws(fixture):
    selected = identity(fixture.operation, fixture.plan, fixture.instance)
    fixture.ssm.describe_activations.return_value = {
        "ActivationList": [
            {
                "ActivationId": ACTIVATION,
                "DefaultInstanceName": selected["name"],
                "IamRole": "hybrid",
                "RegistrationLimit": 1,
                "ExpirationDate": fixture.plan.operation_deadline(fixture.operation),
                "Tags": selected["tags"],
            }
        ]
    }
    fixture.ssm.describe_parameters.return_value = {
        "Parameters": [
            {
                "Name": selected["secret_ref"],
                "Type": "SecureString",
                "KeyId": fixture.plan.node_bootstrap["hybrid"]["secret_key_arn"],
                "Version": 1,
            }
        ]
    }
    fixture.ssm.list_tags_for_resource.return_value = {
        "TagList": [
            *selected["tags"],
            {
                "Key": "superplane-instance-arn",
                "Value": fixture.plan.resource_reference(
                    "instance", fixture.instance["InstanceId"], "us-east-1"
                ),
            },
        ]
    }
    return selected


@pytest.mark.parametrize(
    "tamper",
    [None, "activation", "secret", "region", "missing-wrapper", "missing-binary"],
)
async def test_command_contract_uses_only_exact_published_activation(hybrid, tamper):
    fixture = hybrid
    selected = identity(fixture.operation, fixture.plan, fixture.instance)
    activation = ACTIVATION if tamper != "activation" else "invalid"
    secret = selected["secret_ref"] if tamper != "secret" else "other"
    if tamper == "region":
        fixture.instance["SuperplaneRegion"] = "us-west-2"
    if tamper == "missing-wrapper":
        del fixture.plan.node_bootstrap["hybrid"]["wrapper_sha256"]
    if tamper == "missing-binary":
        del fixture.plan.node_bootstrap["hybrid"]["nodeadm_sha256"]
    if tamper is not None:
        refusal = (
            "compute region is outside approval"
            if tamper == "region"
            else "approved hybrid bootstrap unavailable"
            if tamper in {"missing-wrapper", "missing-binary"}
            else "hybrid activation contract"
        )
        with pytest.raises(OperationRefused, match=refusal):
            contract_for(
                fixture.operation,
                fixture.plan,
                fixture.instance,
                "hybrid-bootstrap",
                activation_id=activation,
                secret_ref=secret,
            )
        return
    contract = contract_for(
        fixture.operation,
        fixture.plan,
        fixture.instance,
        "hybrid-bootstrap",
        activation_id=activation,
        secret_ref=secret,
    )
    assert (
        node_runner.decode_contract(
            base64.b64encode(node_runner.canonical(contract).encode()).decode(),
            "hybrid-bootstrap",
        )
        == contract
    )
    assert contract["cluster_region"] == "us-west-2"
    assert contract["region"] == "us-east-1"
    assert contract["wrapper_sha256"] == "e" * 64
    assert "ActivationCode" not in str(contract)
    assert CODE not in str(contract)
    with pytest.raises(OperationRefused, match="native command cannot carry"):
        contract_for(
            fixture.operation,
            fixture.plan,
            fixture.instance,
            "node-bootstrap",
            activation_id=activation,
            secret_ref=secret,
        )


async def test_activation_and_secure_parameter_created_once_without_storing_code(
    hybrid,
):
    fixture = hybrid
    selected = identity(fixture.operation, fixture.plan, fixture.instance)
    assert await create(
        fixture.provider,
        fixture.operation,
        fixture.plan,
        fixture.call,
        fixture.instance,
        fixture.authorize,
    ) == (ACTIVATION, selected["secret_ref"])
    arguments = fixture.ssm.create_activation.call_args.kwargs
    assert arguments == {
        "IamRole": "hybrid",
        "RegistrationLimit": 1,
        "ExpirationDate": fixture.plan.operation_deadline(fixture.operation),
        "DefaultInstanceName": selected["name"],
        "Tags": selected["tags"],
    }
    assert isinstance(arguments["ExpirationDate"], datetime)
    assert arguments["ExpirationDate"].tzinfo == UTC
    put = fixture.ssm.put_parameter.call_args.kwargs
    assert put["Value"] == CODE
    assert put["Type"] == "SecureString"
    assert put["Overwrite"] is False
    assert put["KeyId"] == fixture.plan.node_bootstrap["hybrid"]["secret_key_arn"]
    assert put["Name"] == selected["secret_ref"]
    assert {tag["Key"]: tag["Value"] for tag in put["Tags"]} == {
        **{tag["Key"]: tag["Value"] for tag in selected["tags"]},
        "superplane-instance-arn": fixture.plan.resource_reference(
            "instance", fixture.instance["InstanceId"], "us-east-1"
        ),
    }
    async with fixture.domain.acquire() as connection:
        row = await connection.fetchrow("SELECT * FROM controller_hybrid_activations")
    assert row["state"] == "published"
    assert row["activation_id"] == ACTIVATION
    assert row["secret_ref"] == selected["secret_ref"]
    assert CODE not in str(dict(row))
    observed_aws(fixture)
    assert await create(
        fixture.provider,
        fixture.operation,
        fixture.plan,
        fixture.call,
        fixture.instance,
        fixture.authorize,
    ) == (ACTIVATION, selected["secret_ref"])
    fixture.ssm.create_activation.assert_called_once()
    fixture.ssm.put_parameter.assert_called_once()


@pytest.mark.parametrize("failed_call", ["create_activation", "put_parameter"])
async def test_lost_activation_or_secret_response_never_repeats_effect(
    hybrid, failed_call
):
    fixture = hybrid
    getattr(fixture.ssm, failed_call).side_effect = TimeoutError(
        "private response lost"
    )
    with pytest.raises(OperationRefused, match="reconcile before retry") as error:
        await create(
            fixture.provider,
            fixture.operation,
            fixture.plan,
            fixture.call,
            fixture.instance,
            fixture.authorize,
        )
    assert CODE not in str(error.value)
    async with fixture.domain.acquire() as connection:
        row = await connection.fetchrow("SELECT * FROM controller_hybrid_activations")
    assert row["state"] == (
        "creating" if failed_call == "create_activation" else "publishing"
    )
    assert CODE not in str(dict(row))
    if failed_call == "put_parameter":
        observed_aws(fixture)
        assert await create(
            fixture.provider,
            fixture.operation,
            fixture.plan,
            fixture.call,
            fixture.instance,
            fixture.authorize,
        ) == (
            ACTIVATION,
            identity(fixture.operation, fixture.plan, fixture.instance)["secret_ref"],
        )
    else:
        observed_aws(fixture)
        with pytest.raises(OperationRefused, match="code lost"):
            await create(
                fixture.provider,
                fixture.operation,
                fixture.plan,
                fixture.call,
                fixture.instance,
                fixture.authorize,
            )
    fixture.ssm.create_activation.assert_called_once()
    assert fixture.ssm.put_parameter.call_count == (failed_call == "put_parameter")


@pytest.mark.parametrize("change", ["activation", "expired", "parameter", "tags"])
async def test_replay_refuses_changed_ownership(hybrid, change):
    fixture = hybrid
    await create(
        fixture.provider,
        fixture.operation,
        fixture.plan,
        fixture.call,
        fixture.instance,
        fixture.authorize,
    )
    observed_aws(fixture)
    if change == "activation":
        fixture.ssm.describe_activations.return_value["ActivationList"][0]["Tags"] = []
    elif change == "expired":
        fixture.ssm.describe_activations.return_value["ActivationList"][0][
            "Expired"
        ] = True
    elif change == "parameter":
        fixture.ssm.describe_parameters.return_value["Parameters"][0]["KeyId"] = (
            "other-key"
        )
    else:
        fixture.ssm.list_tags_for_resource.return_value["TagList"] = []
    with pytest.raises(OperationRefused, match="differs"):
        await create(
            fixture.provider,
            fixture.operation,
            fixture.plan,
            fixture.call,
            fixture.instance,
            fixture.authorize,
        )
    fixture.ssm.create_activation.assert_called_once()


async def test_wrong_key_region_refuses_before_activation(hybrid):
    fixture = hybrid
    fixture.plan.node_bootstrap["hybrid"]["secret_key_arn"] = (
        "arn:aws:kms:us-east-1:123456789012:key/12345678-1234-1234-1234-123456789abc"
    )
    with pytest.raises(OperationRefused, match="secret prerequisites"):
        await create(
            fixture.provider,
            fixture.operation,
            fixture.plan,
            fixture.call,
            fixture.instance,
            fixture.authorize,
        )
    fixture.ssm.create_activation.assert_not_called()
