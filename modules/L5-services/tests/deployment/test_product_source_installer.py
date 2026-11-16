"""The operator source installer preserves account, plan, and runtime authority boundaries."""

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INSTALL = load(
    "product_sources", "modules/L5-services/scripts/setup-product-sources.py"
)
OPERATOR = INSTALL.OPERATOR


def manifest():
    return {
        "schema_version": 1,
        "environment": "dev",
        "platform_account_id": "000000000000",
        "product_account_id": "000000000000",
        "region": "us-east-1",
        "state_bucket": "example-private-state",
        "selection": {
            "tenant_id": "tenant",
            "product_id": "product",
            "project_id": "project",
            "source_connection_id": "connection",
            "connection_role_name": "ProductConnection",
            "source_bucket": "example-private-source",
        },
        "services": {
            "well_architected": {},
            "security_continuum": {
                "external_id": "fictional-external-id-private-0123456789"
            },
        },
    }


def args(tmp_path, config=None, action="apply", **changes):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(config or manifest()))
    return SimpleNamespace(
        config=path,
        action=action,
        platform_account="000000000000",
        environment="dev",
        receipt_dir=tmp_path / "receipts",
        publish_github=False,
        **changes,
    )


def operator():
    return {
        "account_id": "000000000000",
        "role_arn": "arn:aws:iam::000000000000:role/path/ExistingOperator",
        "principal_arn": "arn:aws:sts::000000000000:assumed-role/ExistingOperator/current",
    }


@pytest.mark.parametrize("mode", ["inline", "managed"])
def test_continuum_connection_policy_mode_is_explicit_and_keeps_other_sources(mode):
    config = manifest()
    config["services"]["security_continuum"]["connection_policy_mode"] = mode
    INSTALL.validate(config)
    compiled = INSTALL.compile_configs(config, operator()["role_arn"])
    assert compiled["security_continuum"]["selection"]["connection_policy_mode"] == mode
    assert "connection_policy_mode" not in compiled["well_architected"]["selection"]


@pytest.mark.parametrize("mode", ["automatic", None, True])
def test_invalid_connection_policy_mode_fails_before_operator_calls(tmp_path, monkeypatch, mode):
    config = manifest()
    config["services"]["security_continuum"]["connection_policy_mode"] = mode
    monkeypatch.setattr(OPERATOR, "active_operator", lambda *_: pytest.fail("invalid mode must precede AWS calls"))
    with pytest.raises(ValueError):
        INSTALL.setup(args(tmp_path, config))
    assert not (tmp_path / "receipts").exists()


def test_continuum_plan_review_rejects_other_policy_mode_and_unrelated_attachments():
    module = INSTALL.driver("security_continuum")

    def plan(address, actions=None):
        return {"resource_changes": [{"address": address, "change": {"actions": actions or ["create"]}}]}

    for mode, addresses in module.CONNECTION_ADDRESSES.items():
        for address in addresses:
            assert module.review(plan(address), {"connection_policy_mode": mode})
            other = "inline" if mode == "managed" else "managed"
            with pytest.raises(ValueError):
                module.review(plan(address), {"connection_policy_mode": other})
        with pytest.raises(ValueError):
            module.review(plan("aws_iam_role_policy_attachment.unrelated"), {"connection_policy_mode": mode})
    with pytest.raises(ValueError):
        module.review(plan("aws_iam_role_policy.connection[0]", ["delete"]), {"connection_policy_mode": "managed"})


def test_managed_source_denial_names_exact_policy_without_exposing_external_id(tmp_path):
    config = manifest()
    config["services"]["security_continuum"]["connection_policy_mode"] = "managed"
    compiled = INSTALL.compile_configs(config, operator()["role_arn"])["security_continuum"]
    OPERATOR.write_private(tmp_path / "failure-receipt.json", {"category": "access_denied", "actions": ["iam:AttachRolePolicy"]})
    diagnosis = OPERATOR.diagnose_failure(tmp_path, compiled, "security_continuum")
    assert len(diagnosis["selected_policy_arns"]) == 1
    assert diagnosis["selected_policy_arns"][0].startswith("arn:aws:iam::000000000000:policy/adp/l5/adp-continuum-")
    assert compiled["selection"]["external_id"] not in json.dumps(diagnosis)


@pytest.mark.parametrize(
    "change", ["platform", "product_profile", "service", "scope", "extra", "secret"]
)
def test_invalid_manifest_fails_before_identity_or_terraform(
    tmp_path, monkeypatch, change
):
    config = manifest()
    if change == "platform":
        config["platform_account_id"] = "000000000001"
    elif change == "product_profile":
        config["product_account_id"] = "000000000001"
    elif change == "service":
        config["services"]["gateway"] = {}
    elif change == "scope":
        config["selection"]["product_id"] = "../another"
    elif change == "extra":
        config["services"]["well_architected"]["policy"] = {"Action": "*"}
    else:
        config["services"]["security_continuum"]["external_id"] = "short"
    monkeypatch.setattr(
        OPERATOR,
        "active_operator",
        lambda *_: pytest.fail("invalid selection must precede identity"),
    )
    with pytest.raises(ValueError):
        INSTALL.setup(args(tmp_path, config))
    assert not (tmp_path / "receipts").exists()


def test_cross_account_requires_explicit_profile_and_clears_platform_credentials(
    monkeypatch,
):
    config = manifest()
    config.update(
        product_account_id="000000000001", operator_profile="selected-product-operator"
    )
    assert (
        INSTALL.validate(config)["product_account_id"] != config["platform_account_id"]
    )
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    ):
        monkeypatch.setenv(key, "platform-value")
    environment = INSTALL.operator_environment(config)
    assert (
        environment["AWS_PROFILE"]
        == environment["AWS_DEFAULT_PROFILE"]
        == "selected-product-operator"
    )
    assert "AWS_ACCESS_KEY_ID" not in environment and "AWS_ROLE_ARN" not in environment
    assert os.environ["AWS_ACCESS_KEY_ID"] == "platform-value"
    compiled = INSTALL.compile_configs(
        config, "arn:aws:iam::000000000001:role/ProductOperator"
    )
    assert all(
        value["account_id"] == value["selection"]["account_id"] == "000000000001"
        for value in compiled.values()
    )


def test_active_identity_recovers_original_role_path_and_rejects_other_account(
    monkeypatch,
):
    selected = operator()
    calls = []

    def aws(*arguments, **kwargs):
        calls.append(arguments)
        if arguments[0] == "sts":
            return {"Account": selected["account_id"], "Arn": selected["principal_arn"]}
        return {"Role": {"Arn": selected["role_arn"], "RoleName": "ExistingOperator"}}

    monkeypatch.setattr(OPERATOR, "aws", aws)
    assert OPERATOR.active_operator("000000000000") == selected
    assert calls[-1] == ("iam", "get-role", "--role-name", "ExistingOperator")
    with pytest.raises(ValueError, match="Product account"):
        OPERATOR.active_operator("000000000001")


def test_all_selected_plans_precede_apply_and_outputs_keep_external_id_private(
    tmp_path, monkeypatch
):
    selected = manifest()
    calls = []
    monkeypatch.setattr(OPERATOR, "active_operator", lambda *_: operator())
    monkeypatch.setattr(INSTALL, "runtime_python", lambda *_: "/example/python")

    def run(service, action, config_path, directory, environment, executable):
        config = json.loads(config_path.read_text())
        assert (
            config["role_arn"] == operator()["role_arn"]
            and config_path.stat().st_mode & 0o777 == 0o600
        )
        assert executable == "/example/python"
        calls.append((service, action))
        if action == "plan":
            return {"result": "planned"}
        return {
            "result": "applied",
            "outputs": {
                "execution_role_arn": {
                    "value": "arn:aws:iam::000000000000:role/NativeSource"
                },
                "source_bucket": {"value": selected["selection"]["source_bucket"]},
            },
            "continuum": {
                "source_bucket": selected["selection"]["source_bucket"],
                "integration_ref": {"record_id": "native-integration"},
            },
        }

    monkeypatch.setattr(INSTALL, "run_driver", run)
    result = INSTALL.setup(args(tmp_path, selected))
    assert calls == [
        (service, action)
        for action in ("plan", "apply-saved")
        for service in selected["services"]
    ]
    assert result["result"] == "applied"
    private = json.loads(Path(result["service_settings"]).read_text())
    assert set(private["services"]) == {"well_architected", "security"}
    secret = selected["services"]["security_continuum"]["external_id"]
    assert secret not in json.dumps(result) and secret not in json.dumps(private)
    assert operator()["role_arn"] not in json.dumps(result)


def test_later_bad_plan_prevents_every_apply(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(OPERATOR, "active_operator", lambda *_: operator())
    monkeypatch.setattr(INSTALL, "runtime_python", lambda *_: "/example/python")

    def run(service, action, *unused):
        calls.append((service, action))
        if service == "security_continuum":
            raise RuntimeError("unrelated resource plan rejected")
        return {"result": "planned"}

    monkeypatch.setattr(INSTALL, "run_driver", run)
    request = args(tmp_path)
    with pytest.raises(RuntimeError):
        INSTALL.setup(request)
    assert calls == [("well_architected", "plan"), ("security_continuum", "plan")]
    assert (
        json.loads((request.receipt_dir / "setup-receipt.json").read_text())["result"]
        == "failed"
    )


def test_source_driver_uses_active_operator_and_exact_retained_plan(
    tmp_path, monkeypatch
):
    module = INSTALL.driver("well_architected")
    config = INSTALL.compile_configs(manifest(), operator()["role_arn"])[
        "well_architected"
    ]
    config.pop("role_arn")  # No separately provisioned OIDC role is required.
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(module.OPERATOR, "active_operator", lambda account: operator())
    identities = []
    monkeypatch.setattr(
        module.INFRA.LIFECYCLE, "identity", lambda *target: identities.append(target)
    )
    calls = []

    def terraform(root, command, directory, environment):
        calls.append(command)
        if command[0] == "plan":
            (directory / "sources.tfplan").write_bytes(b"retained-plan")
        if command[0] == "show":
            return json.dumps(
                {
                    "resource_changes": [
                        {"address": value, "change": {"actions": ["create"]}}
                        for value in module.ADDRESSES
                    ]
                }
            )
        return "{}"

    monkeypatch.setattr(module.INFRA, "terraform", terraform)
    request = SimpleNamespace(
        config=path,
        receipt_dir=tmp_path / "source",
        action="plan",
        active_operator=True,
    )
    module.deploy(request)
    request.action = "apply-saved"
    module.deploy(request)
    assert len([item for item in calls if item[0] == "plan"]) == 1
    assert calls[-2] == [
        "apply",
        "-input=false",
        "-lock-timeout=60s",
        str(request.receipt_dir / "sources.tfplan"),
    ]
    assert identities == [("000000000000", operator()["role_arn"])] * 2


@pytest.mark.parametrize("change", ["bytes", "selection", "operator"])
def test_saved_plan_cannot_drift(tmp_path, change):
    config = INSTALL.compile_configs(manifest(), operator()["role_arn"])[
        "well_architected"
    ]
    plan = tmp_path / "sources.tfplan"
    plan.write_bytes(b"reviewed-plan")
    OPERATOR.write_private(
        tmp_path / "receipt.json",
        OPERATOR.stamp_plan({"result": "planned"}, config, plan),
    )
    if change == "bytes":
        plan.write_bytes(b"different-plan")
    elif change == "selection":
        config["selection"]["connection_role_name"] = "OtherConnection"
    else:
        config["role_arn"] = "arn:aws:iam::000000000000:role/OtherOperator"
    with pytest.raises(ValueError, match="Saved source plan differs"):
        OPERATOR.saved_receipt(tmp_path, config, plan)


def test_bootstrap_failure_names_only_selected_roles_and_keeps_release_diagnosis(
    tmp_path,
):
    module = INSTALL.driver("well_architected")
    config = INSTALL.compile_configs(manifest(), operator()["role_arn"])[
        "well_architected"
    ]
    failed = module.INFRA.failure_diagnosis("not authorized to perform: iam:CreateRole")
    assert failed["category"] == "access_denied"
    OPERATOR.write_private(tmp_path / "failure-receipt.json", failed)
    diagnosis = OPERATOR.diagnose_failure(tmp_path, config, "well_architected")
    assert diagnosis["category"] == "source_bootstrap_authority_missing" and diagnosis[
        "actions"
    ] == ["iam:CreateRole"]
    assert len(diagnosis["selected_role_arns"]) == 2
    assert diagnosis["selected_role_arns"][1].endswith("/ProductConnection")
    assert diagnosis["selected_role_arns"][0].startswith(
        "arn:aws:iam::000000000000:role/ADP-WellArchitected-"
    )
    assert "cannot grant itself" in diagnosis["next_action"]


def test_optional_github_publication_uses_preselected_oidc_and_secret_stdin(
    monkeypatch,
):
    config = manifest()
    oidc = "arn:aws:iam::000000000000:role/ExistingProtectedOidc"
    config["github"] = {
        "repository": "example/adp",
        "environment": "adp-gateway-deploy-dev",
        "operator_role_arn": oidc,
    }
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return SimpleNamespace(returncode=0, stdout=oidc + "\n")

    monkeypatch.setattr(INSTALL.subprocess, "run", run)
    INSTALL.publish_github(config)
    assert calls[1][0][:3] == ["gh", "variable", "set"]
    assert calls[2][0][:3] == ["gh", "secret", "set"]
    for command, options in calls[1:]:
        assert "ADP_L5_SOURCE_DEPLOY_ROLE_ARN" not in command
        assert json.loads(options["input"])["role_arn"] == oidc
        assert config["services"]["security_continuum"]["external_id"] not in " ".join(
            command
        )
    calls.clear()
    config["github"]["operator_role_arn"] = operator()["role_arn"]
    with pytest.raises(ValueError, match="local operator credentials"):
        INSTALL.publish_github(config)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "operation", ["ListIntegrations", "CreateIntegration", "GetIntegration"]
)
def test_native_access_denial_keeps_applied_iam_and_native_diagnosis(
    tmp_path, capsys, operation
):
    from botocore.exceptions import ClientError

    config = INSTALL.compile_configs(manifest(), operator()["role_arn"])[
        "security_continuum"
    ]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    request = SimpleNamespace(config=path, receipt_dir=tmp_path, active_operator=False)
    applied = {
        "result": "applied",
        "integration_submission": {
            "status": "rejected",
            "request_id": "native-request",
        },
    }
    OPERATOR.write_private(tmp_path / "receipt.json", applied)

    def denied(_):
        raise ClientError(
            {
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": "private-provider-details",
                },
                "ResponseMetadata": {
                    "HTTPStatusCode": 403,
                    "RequestId": "native-request",
                },
            },
            operation,
        )

    with pytest.raises(SystemExit, match="native_service_access_denied") as error:
        OPERATOR.main(denied, request, "security_continuum")
    assert "private-provider-details" not in str(error.value)
    assert "initial provisioning access" not in str(error.value)
    assert "source_bootstrap_authority_missing" not in str(error.value)
    assert not capsys.readouterr().out
    receipt = json.loads((tmp_path / "failure-receipt.json").read_text())
    assert receipt["actions"] == ["continuum:" + operation]
    assert receipt["phase"] == "native_integration"
    assert (
        receipt["aws_request_id"] == "native-request" and receipt["http_status"] == 403
    )
    assert json.loads((tmp_path / "receipt.json").read_text()) == applied
    assert receipt["selected_role_arns"][0].startswith(
        "arn:aws:iam::000000000000:role/continuum/integrations/ADP-Continuum-"
    )
    assert receipt["operator_role_arn"] == operator()["role_arn"]
    assert (tmp_path / "failure-receipt.json").stat().st_mode & 0o777 == 0o600


def test_driver_failure_cannot_reuse_old_diagnosis_or_change_compiled_operator(
    tmp_path, monkeypatch
):
    OPERATOR.write_private(
        tmp_path / "failure-receipt.json",
        {
            "category": "source_bootstrap_authority_missing",
            "next_action": "old failure",
        },
    )
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return SimpleNamespace(returncode=1, stdout="", stderr="new private failure")

    monkeypatch.setattr(INSTALL.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="source_setup_failed") as error:
        INSTALL.run_driver(
            "well_architected",
            "apply-saved",
            tmp_path / "config.json",
            tmp_path,
            {"AWS_PROFILE": "explicit-selection"},
            "/selected/python",
        )
    assert "old failure" not in str(error.value)
    assert "new private failure" not in str(error.value)
    command, options = calls[0]
    assert command[0] == "/selected/python" and "--active-operator" not in command
    assert options["env"] == {"AWS_PROFILE": "explicit-selection"}
    assert (tmp_path / "driver.log").stat().st_mode & 0o777 == 0o600
