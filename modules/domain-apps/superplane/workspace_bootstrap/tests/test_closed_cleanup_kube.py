"""The service transport cannot turn the observer into arbitrary Kubernetes access."""

import copy
import json
from types import SimpleNamespace

import pytest
from superplane_bootstrap import closed_cleanup_kube as transport
from superplane_bootstrap.errors import BootstrapRefused
from superplane_bootstrap.kube_grants import GENERATION_ANNOTATION, KubeGrants


@pytest.fixture
def scoped(monkeypatch):
    body = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {
            "name": "original",
            "namespace": "workspace",
            "annotations": {GENERATION_ANNOTATION: "generation"},
        },
        "rules": [{"verbs": ["get"], "resources": ["pods"], "apiGroups": [""]}],
    }
    observed = copy.deepcopy(body)
    observed["metadata"].update(uid="original-uid", resourceVersion="7")
    spec = {"body": body, "generation": "generation", "cluster_arn": "cluster"}
    identity = KubeGrants._identity(None, spec, observed)
    key = transport.ScopedKubernetes.key(body)
    monkeypatch.setattr(
        transport, "object_scope", lambda permit: ({key: body}, {key: identity})
    )
    monkeypatch.setattr(
        transport.ssl, "create_default_context", lambda **kw: "pinned-ca"
    )
    monkeypatch.setattr(
        transport,
        "token",
        lambda session, target: "reader" if session == "read" else "registrar",
    )
    calls, status = [], [200]

    class Connection:
        def __init__(self, host, port, **kw):
            assert (
                host == "test.eks.amazonaws.com"
                and port == 443
                and kw["context"] == "pinned-ca"
            )

        def request(self, method, path, **kw):
            calls.append((method, path, kw))

        def getresponse(self):
            return SimpleNamespace(
                status=status[0], read=lambda limit: json.dumps(observed).encode()
            )

        def close(self):
            pass

    kube = transport.ScopedKubernetes(
        {},
        SimpleNamespace(
            endpoint="https://test.eks.amazonaws.com",
            certificate_authority_data="Y2E=",
            cluster_arn="cluster",
        ),
        lambda: "read",
        lambda: "delete",
        lambda: None,
        connection_factory=Connection,
    )
    return kube, spec, identity, observed, calls, status


def test_delete_is_bound_to_uid_version_and_separate_session(scoped):
    kube, spec, identity, _, calls, _ = scoped
    kube.delete(spec, identity)
    assert [c[0] for c in calls] == ["GET", "DELETE"]
    assert calls[0][2]["headers"]["Authorization"] == "Bearer reader"
    assert calls[1][2]["headers"]["Authorization"] == "Bearer registrar"
    assert (
        calls[1][1]
        == "/apis/rbac.authorization.k8s.io/v1/namespaces/workspace/roles/original"
    )
    assert json.loads(calls[1][2]["body"])["preconditions"] == {
        "uid": "original-uid",
        "resourceVersion": "7",
    }


@pytest.mark.parametrize("change", ["uid", "rules", "finalizers", "resourceVersion"])
def test_delete_refuses_drift_and_finalizers(scoped, change):
    kube, spec, identity, observed, calls, _ = scoped
    if change == "rules":
        observed["rules"] = []
    elif change == "finalizers":
        observed["metadata"][change] = ["unknown-owner"]
    else:
        observed["metadata"][change] = "replacement" if change == "uid" else None
    with pytest.raises(BootstrapRefused):
        kube.delete(spec, identity)
    assert all(c[0] == "GET" for c in calls)


@pytest.mark.parametrize(
    "method,kind,name",
    [
        ("LIST", "Role", "original"),
        ("POST", "Role", "original"),
        ("GET", "Secret", "credentials"),
        ("GET", "Role", "../secrets"),
        ("DELETE", "Namespace", "workspace"),
    ],
)
def test_unlisted_reads_writes_and_url_traversal_never_reach_network(
    scoped, method, kind, name
):
    kube, spec, _, _, calls, _ = scoped
    body = copy.deepcopy(spec["body"])
    body["kind"], body["metadata"]["name"] = kind, name
    with pytest.raises(BootstrapRefused):
        kube.request(method, body)
    assert calls == []


@pytest.mark.parametrize("status", [301, 302, 307, 401, 403, 409, 500])
def test_errors_and_redirects_are_refused_without_server_body(scoped, status):
    kube, spec, _, _, calls, current = scoped
    current[0] = status
    with pytest.raises(BootstrapRefused) as caught:
        kube.observe(spec)
    assert "Bearer" not in str(caught.value) and "original-uid" not in str(caught.value)
    assert len(calls) == 1


def test_reader_propagation_probe_never_mutates(scoped, monkeypatch):
    kube = scoped[0]
    body = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "workspace"}}
    kube.reads[("v1", "Namespace", "", "workspace")] = body
    methods = []

    def request(method, selected):
        methods.append(method)
        assert selected == body
        if len(methods) == 1:
            raise BootstrapRefused("reader association still propagating")
        return body

    monkeypatch.setattr(kube, "request", request)
    monkeypatch.setattr(transport.time, "sleep", lambda _: None)
    kube.wait_ready()
    assert methods == ["GET", "GET"]
