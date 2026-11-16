"""Fresh recovery observations retain the original signed release selection."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.orchestration.deployment_runtime_contract import ReleaseArtifact, RuntimeComponent
from tests.e2e.product_onboarding import product_catalog_runtime as runtime_module
from tests.e2e.product_onboarding.test_product_catalog_release import LocalState, catalog_release_fixture


@pytest.mark.parametrize("drift", [False, True])
def test_recovery_reads_actual_runtime_without_replacing_original_evidence(monkeypatch, drift):
    state = LocalState()
    selection, store, _, artifact, runtime, _ = catalog_release_fixture(state)
    environment = {"ACCOUNT_ID": selection["account_id"], "AWS_REGION": "us-east-1",
                   "GITHUB_REPOSITORY": "aws-e/adp", "GITHUB_REPOSITORY_ID": "17"}
    session = SimpleNamespace(client=lambda name: SimpleNamespace(
        get_caller_identity=lambda: {"Account": selection["account_id"]},
        describe_cluster=lambda **kwargs: {"cluster": {"name": "example-cluster"}},
    ))
    reads = []

    def inspect(*args, **kwargs):
        reads.append(kwargs)
        return RuntimeComponent.model_validate({**runtime, "artifact_hash": kwargs["artifact_hash"]})

    monkeypatch.setattr(runtime_module, "latest_release", lambda *args, **kwargs: (ReleaseArtifact.model_validate(artifact), "", ""))
    provider = SimpleNamespace(state=state, binding=state.binding)
    reader = runtime_module.CatalogRuntime(provider, environment, session=session, store=store,
                                          reader=SimpleNamespace(inspect=inspect))
    original = reader.pin()
    baseline = deepcopy(state.document["catalog_release"])
    runtime["observed_at"] = "2026-10-20T00:02:00Z"
    if drift:
        runtime["tick_digest"] = "sha256:" + "f" * 64
        with pytest.raises(ValueError):
            reader(original)
        assert not state.document.get("catalog_runtime_observations")
    else:
        observed = reader(original)
        assert observed["observation_ref"] != original["observation_ref"]
        assert observed["release_ref"] == original["release_ref"]
        assert state.document["catalog_runtime_observations"] == [observed]
    assert state.document["catalog_release"] == baseline
    assert len(reads) == 2
