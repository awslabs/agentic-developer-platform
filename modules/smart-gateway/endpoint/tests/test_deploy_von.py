import copy
from pathlib import Path

import pytest
import yaml
from kubernetes.client.exceptions import ApiException

from deploy_von import publish


MANIFEST = yaml.safe_load((Path(__file__).parents[1] / "k8s/von-deployment.yaml").read_text())


class Api:
    def __init__(self, existing=None, concurrent_replicas=None):
        self.deployment = existing
        self.concurrent_replicas = concurrent_replicas

    def create_namespaced_deployment(self, namespace, body, **kwargs):
        if self.deployment is not None:
            raise ApiException(status=409)
        self.deployment = copy.deepcopy(body)

    def patch_namespaced_deployment(self, name, namespace, body, **kwargs):
        assert "replicas" not in body["spec"]
        assert "annotations" not in body["metadata"]
        if self.concurrent_replicas is not None:
            self.deployment["spec"]["replicas"] = self.concurrent_replicas
        self.deployment["spec"].update(body["spec"])


def test_create_starts_disabled():
    api = Api()
    publish(api, MANIFEST)
    assert api.deployment["spec"]["replicas"] == 0


def test_enabled_image_rollout_does_not_require_a_second_gpu():
    assert MANIFEST["spec"]["strategy"] == {
        "type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}
    }


@pytest.mark.parametrize("concurrent_replicas", [None, 0, 1])
def test_redeploy_never_writes_replicas_even_with_legacy_apply_and_concurrent_toggle(concurrent_replicas):
    existing = copy.deepcopy(MANIFEST)
    existing["spec"]["replicas"] = 1
    existing["metadata"]["annotations"] = {"kubectl.kubernetes.io/last-applied-configuration": "legacy replicas: 0"}
    existing["spec"]["template"]["spec"]["containers"][0]["image"] = "old"
    api = Api(existing, concurrent_replicas)
    publish(api, MANIFEST)
    assert api.deployment["spec"]["replicas"] == (1 if concurrent_replicas is None else concurrent_replicas)
    assert api.deployment["metadata"]["annotations"] == existing["metadata"]["annotations"]
    assert api.deployment["spec"]["template"] == MANIFEST["spec"]["template"]


def test_create_failure_does_not_attempt_update():
    class ForbiddenApi(Api):
        def create_namespaced_deployment(self, *args, **kwargs):
            raise ApiException(status=403)

    with pytest.raises(ApiException) as failure:
        publish(ForbiddenApi(), MANIFEST)
    assert failure.value.status == 403
