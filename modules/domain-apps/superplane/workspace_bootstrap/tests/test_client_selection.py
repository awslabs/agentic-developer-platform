"""Cluster commands use the client compatible with the fresh provider observation."""

from copy import deepcopy
from dataclasses import replace

import pytest

from superplane_bootstrap.errors import BootstrapRefused
from superplane_bootstrap.target import verify_target

from .conftest import CA_DATA, ENDPOINT
from .test_adapters import _access, _Scripted


SELECTOR = {
    "clientVersion": {"gitVersion": "v1.31.4+adp.security.3"},
    "adpClientSelector": {
        "version": 1,
        "supportedServerMinors": ["1.31", "1.32", "1.33", "1.34", "1.35"],
    },
}
CONFIG = {
    "clusters": [
        {"cluster": {"server": ENDPOINT, "certificate-authority-data": CA_DATA}}
    ]
}
VERSION_COMMAND = ("kubectl", "version", "--client", "-o", "json")


@pytest.fixture
def target(binding, provider_identity, observed_cluster, expected_target):
    return verify_target(
        binding=binding,
        provider=provider_identity,
        observed=observed_cluster,
        cluster_ownership="adp-created",
        **expected_target,
    )


def runner_for(metadata):
    return _Scripted(
        {
            "version --client -o json": metadata,
            "config view": CONFIG,
            "get crd": {"items": []},
            "create": "created",
        }
    )


@pytest.mark.parametrize("server", ["1.31", "1.32", "1.33", "1.34", "1.35"])
def test_packaged_client_selects_observed_minor_for_config_reads_and_writes(
    target, binding, server
):
    runner = runner_for(SELECTOR)
    access = _access(runner)
    try:
        access.bind_target(replace(target, version=server), binding)
        access.custom_resource_definitions()
        assert access._kube("create", "-f", "-", data="{}").returncode == 0
        assert runner.calls[0] == (VERSION_COMMAND, None)
        assert len(runner.calls) == 4
        for argv, _ in runner.calls[1:]:
            assert argv[:2] == ("kubectl", f"--adp-server-version={server}")
            assert argv.count(f"--adp-server-version={server}") == 1
    finally:
        access.close()


@pytest.mark.parametrize("server", [31, 32, 33, 34, 35])
@pytest.mark.parametrize("skew", [-1, 0, 1])
def test_public_upstream_client_with_supported_skew_uses_ordinary_argv(
    target, binding, server, skew
):
    runner = runner_for({"clientVersion": {"gitVersion": f"v1.{server + skew}.7"}})
    access = _access(runner)
    try:
        access.bind_target(replace(target, version=f"1.{server}"), binding)
        access.custom_resource_definitions()
        assert len(runner.calls) == 3
        assert runner.calls[0] == (VERSION_COMMAND, None)
        assert all(
            not any(arg.startswith("--adp-") for arg in argv)
            for argv, _ in runner.calls
        )
    finally:
        access.close()


@pytest.mark.parametrize(
    "server,client", [("1.35", "v1.31.4"), ("1.31", "v1.34.1"), ("1.35", "v2.35.0")]
)
def test_upstream_unsupported_skew_refuses_before_config_or_network(
    target, binding, server, client
):
    runner = runner_for({"clientVersion": {"gitVersion": client}})
    access = _access(runner)
    with pytest.raises(BootstrapRefused, match="supported server version skew"):
        access.bind_target(replace(target, version=server), binding)
    assert runner.calls == [(VERSION_COMMAND, None)]
    with pytest.raises(BootstrapRefused, match="transport is closed"):
        access.custom_resource_definitions()
    assert runner.calls == [(VERSION_COMMAND, None)]


@pytest.mark.parametrize(
    "version",
    [
        None,
        "",
        "1",
        "v1.35",
        "1.35.1",
        "1.035",
        "1.35 --context=other",
        "1.30",
        "1.36",
        "2.35",
        1.35,
    ],
)
def test_missing_malformed_or_unsupported_server_version_never_runs_a_command(
    target, binding, version
):
    runner = runner_for(SELECTOR)
    access = _access(runner)
    with pytest.raises(BootstrapRefused):
        access.bind_target(replace(target, version=version), binding)
    assert not runner.calls


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        {},
        {"clientVersion": None},
        {"clientVersion": {}},
        {"clientVersion": {"gitVersion": "unknown"}},
        "not-json",
    ],
)
def test_malformed_client_version_never_inspects_config_or_contacts_cluster(
    target, binding, metadata
):
    runner = runner_for(metadata)
    with pytest.raises(BootstrapRefused):
        _access(runner).bind_target(target, binding)
    assert runner.calls == [(VERSION_COMMAND, None)]


@pytest.mark.parametrize(
    "fault",
    [
        "missing-minor",
        "extra-minor",
        "wrong-client",
        "wrong-protocol",
        "boolean-protocol",
        "extra-field",
        "non-object",
    ],
)
def test_changed_packaged_selector_contract_is_refused(target, binding, fault):
    metadata = deepcopy(SELECTOR)
    selector = metadata["adpClientSelector"]
    if fault == "missing-minor":
        selector["supportedServerMinors"].remove("1.35")
    elif fault == "extra-minor":
        selector["supportedServerMinors"].append("1.36")
    elif fault == "wrong-client":
        metadata["clientVersion"]["gitVersion"] = "v1.34.1"
    elif fault == "wrong-protocol":
        selector["version"] = 2
    elif fault == "boolean-protocol":
        selector["version"] = True
    elif fault == "extra-field":
        selector["fallback"] = "latest"
    else:
        metadata["adpClientSelector"] = None
    runner = runner_for(metadata)
    with pytest.raises(BootstrapRefused, match="selector differs"):
        _access(runner).bind_target(target, binding)
    assert runner.calls == [(VERSION_COMMAND, None)]


def test_failed_rebind_cannot_reuse_old_cluster_transport(target, binding):
    runner = runner_for(SELECTOR)
    access = _access(runner)
    access.bind_target(target, binding)
    pinned = access._transport_path
    with pytest.raises(BootstrapRefused):
        access.bind_target(replace(target, version=""), binding)
    assert not pinned.exists()
    calls = list(runner.calls)
    with pytest.raises(BootstrapRefused, match="transport is closed"):
        access.custom_resource_definitions()
    assert runner.calls == calls


def test_failed_local_client_inspection_keeps_redacted_refusal(target, binding):
    runner = _Scripted({}, fail=("version --client",))
    with pytest.raises(
        BootstrapRefused, match="reading local Kubernetes client version"
    ) as error:
        _access(runner).bind_target(target, binding)
    assert "synthetic failure" not in str(error.value)
    assert runner.calls == [(VERSION_COMMAND, None)]
