"""Exercise the actual helper with provider operations whose acceptance is async."""

import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import Mock
from functools import partial

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "images/skypilot" / filename
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cleanup = load("cleanup", "nebius_cleanup.py")
installer = load("installer", "install_nebius_cleanup.py")


class ProviderError(Exception):
    def __init__(self, code, message="provider error"):
        super().__init__(message)
        self.status = NS(code=NS(name=code))


def missing():
    return ProviderError("NOT_FOUND")


@pytest.fixture
def provider(monkeypatch):
    compute = Mock()
    groups = Mock()
    rules = Mock()
    utils = ModuleType("sky.provision.nebius.utils")
    utils.list_security_rules = Mock(return_value=[])
    api = NS(
        InstanceServiceClient=lambda sdk: compute,
        SecurityGroupServiceClient=lambda sdk: groups,
        SecurityRuleServiceClient=lambda sdk: rules,
        GetInstanceRequest=lambda **args: NS(**args),
        GetSecurityGroupRequest=lambda **args: NS(**args),
        GetByNameRequest=lambda **args: NS(**args),
        DeleteSecurityGroupRequest=lambda **args: NS(**args),
        DeleteSecurityRuleRequest=lambda **args: NS(**args),
    )
    nebius = NS(
        compute=lambda: api,
        vpc=lambda: api,
        nebius_common=lambda: api,
        sdk=lambda: None,
        sync_call=lambda result: result,
        request_error=lambda: ProviderError,
    )
    utils.nebius = nebius
    sky = ModuleType("sky")
    adaptors = ModuleType("sky.adaptors")
    adaptors.nebius = nebius
    provision = ModuleType("sky.provision")
    provision_nebius = ModuleType("sky.provision.nebius")
    provision_nebius.utils = utils
    provision_nebius.adp_nebius_cleanup = cleanup
    for name, module in {
        "sky": sky,
        "sky.adaptors": adaptors,
        "sky.provision": provision,
        "sky.provision.nebius": provision_nebius,
        "sky.provision.nebius.utils": utils,
        "sky.provision.nebius.adp_nebius_cleanup": cleanup,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(cleanup, "POLL_ATTEMPTS", 3)
    monkeypatch.setattr(cleanup, "RULE_ATTEMPTS", 3)
    monkeypatch.setattr(cleanup, "DELETE_ATTEMPTS", 3)
    monkeypatch.setattr(cleanup.time, "sleep", Mock())
    return NS(compute=compute, groups=groups, rules=rules, utils=utils)


def original_sources():
    return {
        "instance.py": (
            ROOT / "tests/fixtures/nebius_0123_terminate.py.txt"
        ).read_text(),
        "utils.py": "def delete_security_group(sg_id: str) -> None:\n    pass\n",
    }


def terminate(provider, instances, config=None, worker_only=False):
    provider.utils.remove = Mock()
    provider.utils.delete_cluster = Mock()
    provider.utils.delete_security_group = cleanup.delete_security_group
    code = installer.patched_sources(original_sources())["instance.py"]
    namespace = dict(
        utils=provider.utils,
        _filter_instances=Mock(return_value=instances),
        logger=Mock(),
        ux_utils=Mock(),
        common_utils=Mock(),
        nebius_constants=NS(SECURITY_GROUP_TEMPLATE="sky-{}"),
    )
    exec(code, namespace)
    namespace["terminate_instances"](
        "example",
        {"region": "example-region", "project_id": "project-example", **(config or {})},
        worker_only,
    )


def test_original_vm_and_nic_must_disappear_before_sg_delete(provider):
    events = []
    checks = iter([NS(status="DELETING"), missing()])

    def instance_get(request, **kwargs):
        events.append("instance-get")
        result = next(checks)
        if isinstance(result, Exception):
            raise result
        return result

    provider.compute.get.side_effect = instance_get
    provider.groups.get_by_name.return_value = NS(metadata=NS(id="sg-example"))
    provider.groups.get.side_effect = [NS(), NS(), missing()]
    provider.groups.delete.side_effect = lambda *args, **kwargs: events.append(
        "sg-delete"
    )
    terminate(provider, {"vm-original": {"name": "example-head"}})
    assert events == ["instance-get", "instance-get", "sg-delete"]
    assert provider.groups.get.call_count == 3  # acceptance is not absence
    assert provider.compute.get.call_args.args[0].id == "vm-original"


def test_vm_wait_exhaustion_prevents_sg_lookup_and_delete(provider):
    provider.compute.get.return_value = NS(status="DELETING")
    with pytest.raises(TimeoutError, match="vm-original"):
        terminate(provider, {"vm-original": {"name": "example-head"}})
    assert provider.compute.get.call_count == 3
    provider.groups.get_by_name.assert_not_called()
    provider.groups.delete.assert_not_called()


def test_worker_only_preserves_head_and_shared_sg(provider):
    provider.compute.get.side_effect = missing()
    terminate(
        provider,
        {"head": {"name": "example-head"}, "worker": {"name": "example-worker"}},
        worker_only=True,
    )
    provider.utils.remove.assert_called_once_with("worker")
    assert provider.compute.get.call_args.args[0].id == "worker"
    provider.groups.get_by_name.assert_not_called()
    provider.utils.delete_cluster.assert_not_called()


def test_byo_group_is_untouched(provider):
    provider.compute.get.side_effect = missing()
    terminate(
        provider,
        {"head": {"name": "example-head"}},
        {"security_group": {"ManagedBySkyPilot": False, "GroupName": "customer-sg"}},
    )
    provider.groups.get_by_name.assert_not_called()
    provider.groups.delete.assert_not_called()


def test_retry_after_vms_gone_still_cleans_managed_sg(provider):
    provider.groups.get_by_name.return_value = NS(metadata=NS(id="sg-example"))
    provider.groups.get.side_effect = [NS(), missing()]
    terminate(provider, {})
    provider.groups.delete.assert_called_once()


def test_dependency_exhaustion_is_failure(provider):
    provider.groups.delete.side_effect = ProviderError("FAILED_PRECONDITION")
    with pytest.raises(RuntimeError, match="deletion exhausted"):
        cleanup.delete_security_group("sg-example")
    assert provider.groups.delete.call_count == 3


def test_dependency_retry_then_verified_absence(provider):
    provider.groups.delete.side_effect = [ProviderError("FAILED_PRECONDITION"), NS()]
    provider.groups.get.side_effect = [NS(), missing()]
    cleanup.delete_security_group("sg-example")
    assert provider.groups.delete.call_count == 2


def test_accepted_delete_still_present_is_failure(provider):
    with pytest.raises(TimeoutError, match="still present after delete"):
        cleanup.delete_security_group("sg-example")
    provider.groups.delete.assert_called_once()
    assert provider.groups.get.call_count == 4


def test_already_absent_group_is_idempotent(provider):
    provider.groups.get.side_effect = missing()
    cleanup.delete_security_group("sg-example")
    provider.groups.delete.assert_not_called()
    provider.utils.list_security_rules.assert_not_called()


def test_rules_must_drain_before_sg_deletion(provider):
    rule = NS(metadata=NS(id="rule-example"))
    provider.utils.list_security_rules.return_value = [rule]
    with pytest.raises(TimeoutError, match="rules did not drain"):
        cleanup.delete_security_group("sg-example")
    provider.rules.delete.assert_called_once()
    provider.groups.delete.assert_not_called()


def test_rule_drain_settles_then_sg_is_verified(provider):
    provider.utils.list_security_rules.side_effect = [
        [NS(metadata=NS(id="rule-example"))],
        [NS()],
        [],
    ]
    provider.groups.get.side_effect = [NS(), missing()]
    cleanup.delete_security_group("sg-example")
    assert provider.rules.delete.call_args.args[0].id == "rule-example"
    provider.groups.delete.assert_called_once()


@pytest.mark.parametrize("operation", ["vm", "lookup", "get", "delete", "rules"])
def test_permission_error_is_not_absence_or_retryable(provider, operation):
    error = ProviderError("PERMISSION_DENIED", "not found in permitted resources")
    action = partial(cleanup.delete_security_group, "sg-example")
    if operation == "vm":
        provider.compute.get.side_effect = error
        action = partial(cleanup.wait_instances, ["vm-original"])
    elif operation == "lookup":
        provider.groups.get_by_name.side_effect = error
        action = partial(
            cleanup.managed_security_group_id, "project-example", "sky-example"
        )
    elif operation == "get":
        provider.groups.get.side_effect = error
    elif operation == "delete":
        provider.groups.delete.side_effect = error
    else:
        provider.utils.list_security_rules.side_effect = error
    with pytest.raises(ProviderError) as failure:
        action()
    assert failure.value is error
    assert provider.groups.delete.call_count <= 1


def test_missing_managed_group_is_idempotent(provider):
    provider.groups.get_by_name.side_effect = missing()
    terminate(provider, {})
    provider.groups.delete.assert_not_called()


def test_missing_status_does_not_imply_absence():
    assert not cleanup.is_not_found(RuntimeError("NOT_FOUND"))


@pytest.mark.parametrize("version", ["0.14.3", "0.12.2", "0.12.3+unknown"])
def test_version_guard_precedes_any_file_write(tmp_path, version):
    with pytest.raises(RuntimeError, match="0.12.3"):
        installer.install(tmp_path, version)
    assert not list(tmp_path.iterdir())


def test_hash_guard_validates_both_files_before_any_write(tmp_path, monkeypatch):
    import hashlib

    package = tmp_path / "sky"
    directory = package / "provision/nebius"
    directory.mkdir(parents=True)
    sources = original_sources()
    for name, source in sources.items():
        (directory / name).write_text(source)
    hashes = {
        name: hashlib.sha256(source.encode()).hexdigest()
        for name, source in sources.items()
    }
    hashes["utils.py"] = "0" * 64
    monkeypatch.setattr(installer, "SOURCE_HASHES", hashes)
    with pytest.raises(RuntimeError, match="utils.py"):
        installer.install(package, "0.12.3")
    assert {name: (directory / name).read_text() for name in sources} == sources
    assert not (directory / "adp_nebius_cleanup.py").exists()


def test_installer_refuses_changed_termination_shape():
    sources = original_sources()
    sources["instance.py"] = sources["instance.py"].replace(
        "utils.remove(inst_id)", "utils.other(inst_id)"
    )
    with pytest.raises(RuntimeError, match="refusing to patch"):
        installer.patched_sources(sources)


def test_other_provider_lookups_remain_unchanged():
    sources = original_sources()
    unrelated = "\ndef unrelated(project_id, sg_name):\n    sg_id = utils.get_security_group_by_name(project_id, sg_name)\n    return sg_id\n"
    sources["instance.py"] += unrelated
    assert installer.patched_sources(sources)["instance.py"].endswith(unrelated)


def test_delete_not_found_still_requires_group_absence(provider):
    provider.groups.delete.side_effect = missing()
    # The group read still succeeds: the delete response cannot establish absence.
    with pytest.raises(ProviderError):
        cleanup.delete_security_group("sg-example")
    assert provider.groups.get.call_count == 2
