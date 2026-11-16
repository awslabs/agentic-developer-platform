"""Execute the worker's admission expressions with authenticated request fixtures."""

import copy
from pathlib import Path

import celpy
import pytest
import yaml


ROOT = Path(__file__).resolve().parents[3]
WORKER = "system:serviceaccount:adp-gateway:smart-endpoint-reconciler"
CLAIM = "smart-endpoint.adp/claim"
DOCUMENTS = list(yaml.safe_load_all((ROOT / "platform/automation-infra/smart-endpoint-release-rbac.yaml").read_text()))
POLICY = next(document for document in DOCUMENTS if document["kind"] == "ValidatingAdmissionPolicy"
              and document["metadata"]["name"] == "smart-endpoint-worker-fence")
BINDING = next(document for document in DOCUMENTS if document["kind"] == "ValidatingAdmissionPolicyBinding"
               and document["metadata"]["name"] == "smart-endpoint-worker-fence")
WORKLOADS = list(yaml.safe_load_all((ROOT / "modules/smart-gateway/endpoint/k8s/reconciler.yaml").read_text()))
ROLE = next(document for document in WORKLOADS if document["kind"] == "Role")


@pytest.fixture(scope="module")
def programs():
    environment = celpy.Environment()

    def compile_expression(expression):
        return environment.program(environment.compile(expression))

    return {
        "matches": [compile_expression(condition["expression"]) for condition in POLICY["spec"]["matchConditions"]],
        "variables": [(variable["name"], compile_expression(variable["expression"])) for variable in POLICY["spec"]["variables"]],
        "validations": [compile_expression(validation["expression"]) for validation in POLICY["spec"]["validations"]],
    }


@pytest.fixture
def admission_request():
    return {"operation": "UPDATE", "namespace": "smart-gateway", "subResource": "",
            "resource": {"group": "apps", "version": "v1", "resource": "deployments"},
            "userInfo": {"username": WORKER, "groups": ["system:serviceaccounts", "system:serviceaccounts:adp-gateway", "system:authenticated"]}}


@pytest.fixture
def deployment():
    document = yaml.safe_load((ROOT / "modules/smart-gateway/endpoint/k8s/von-deployment.yaml").read_text())
    document["metadata"].update({"uid": "deployment-uid", "resourceVersion": "42", "generation": 2,
                                 "annotations": {"deployment.kubernetes.io/revision": "1", CLAIM: "operation:1"},
                                 "labels": {"app": "von"}})
    document["status"] = {"readyReplicas": 0}
    return document


def matches(programs, request):
    resource = request["resource"]["resource"]
    if request["subResource"]:
        resource += "/" + request["subResource"]
    rules = POLICY["spec"]["matchConstraints"]["resourceRules"]
    if not any(request["operation"] in rule["operations"] and resource in rule["resources"] and
               request["resource"]["group"] in rule["apiGroups"] and request["resource"]["version"] in rule["apiVersions"]
               for rule in rules):
        return False
    return all(bool(program.evaluate({"request": celpy.json_to_cel(request)})) for program in programs["matches"])


def admitted(programs, request, previous, proposed):
    assert matches(programs, request)
    context = {"request": celpy.json_to_cel(request), "object": celpy.json_to_cel(proposed),
               "oldObject": celpy.json_to_cel(previous), "variables": celpy.celtypes.MapType({})}
    try:
        for name, program in programs["variables"]:
            context["variables"][celpy.celtypes.StringType(name)] = program.evaluate(context)
        return all(bool(program.evaluate(context)) for program in programs["validations"])
    except celpy.CELEvalError:
        return False


def test_policy_is_fail_closed_and_cannot_be_edited_by_worker_or_publisher():
    assert POLICY["spec"]["failurePolicy"] == "Fail"
    assert POLICY["spec"]["matchConstraints"]["resourceRules"] == [
        {"apiGroups": ["apps"], "apiVersions": ["v1"], "operations": ["UPDATE"], "resources": ["deployments"], "scope": "Namespaced"}
    ]
    assert BINDING["spec"] == {"policyName": POLICY["metadata"]["name"], "validationActions": ["Deny"]}
    grants = [ROLE] + [document for document in DOCUMENTS if document["kind"] in ("Role", "ClusterRole")]
    assert all("admissionregistration.k8s.io" not in rule["apiGroups"] and "*" not in rule["apiGroups"]
               for role in grants for rule in role["rules"])
    assert DOCUMENTS.index(BINDING) < next(index for index, document in enumerate(DOCUMENTS) if document["kind"] == "ClusterRoleBinding")


@pytest.mark.parametrize("existing_annotations", [None, {}, {"deployment.kubernetes.io/revision": "1"}, {CLAIM: "operation:1", "other": "unchanged"}])
def test_worker_claim_annotation_update_passes(programs, admission_request, deployment, existing_annotations):
    if existing_annotations is None:
        deployment["metadata"].pop("annotations")
    else:
        deployment["metadata"]["annotations"] = existing_annotations
    proposed = copy.deepcopy(deployment)
    proposed["metadata"].setdefault("annotations", {})[CLAIM] = "operation:2"
    proposed["metadata"]["generation"] += 1
    proposed["metadata"]["managedFields"] = [{"manager": "OpenAPI-Generator", "operation": "Update"}]
    assert admitted(programs, admission_request, deployment, proposed)


@pytest.mark.parametrize("path,value", [
    (("spec", "template", "spec", "containers", 0, "image"), "untrusted-image"),
    (("spec", "template", "spec", "containers", 0, "command"), ["sh", "-c", "unexpected"]),
    (("spec", "template", "spec", "serviceAccountName"), "another-service-account"),
    (("spec", "template", "spec", "volumes"), [{"name": "secret", "secret": {"secretName": "private"}}]),
    (("spec", "template", "spec", "securityContext"), {"runAsUser": 0}),
    (("spec", "template", "spec", "containers", 0, "securityContext"), {"privileged": True}),
    (("spec", "replicas"), 1),
    (("spec", "template", "metadata", "labels"), {"app": "different"}),
    (("metadata", "labels"), {"app": "different"}),
    (("metadata", "ownerReferences"), [{"apiVersion": "v1", "kind": "Secret", "name": "other", "uid": "other", "controller": True}]),
    (("metadata", "finalizers"), ["example.com/hold"]),
    (("metadata", "generateName"), "different-"),
    (("metadata", "annotations", "other"), "unexpected"),
    (("metadata", "annotations", "deployment.kubernetes.io/revision"), "99"),
    (("status", "readyReplicas"), 1),
])
def test_worker_configuration_and_unrelated_metadata_changes_fail(programs, admission_request, deployment, path, value):
    proposed = copy.deepcopy(deployment)
    proposed["metadata"]["annotations"][CLAIM] = "operation:2"
    parent = proposed
    for part in path[:-1]:
        parent = parent[part] if isinstance(part, int) else parent.setdefault(part, {})
    parent[path[-1]] = value
    assert not admitted(programs, admission_request, deployment, proposed)


@pytest.mark.parametrize("field", ["labels", "finalizers", "ownerReferences"])
def test_worker_cannot_remove_existing_metadata(programs, admission_request, deployment, field):
    deployment["metadata"][field] = {"keep": "value"} if field == "labels" else ["keep"]
    proposed = copy.deepcopy(deployment)
    proposed["metadata"].pop(field)
    proposed["metadata"]["annotations"][CLAIM] = "operation:2"
    assert not admitted(programs, admission_request, deployment, proposed)


@pytest.mark.parametrize("annotation", [CLAIM, "deployment.kubernetes.io/revision"])
def test_worker_cannot_remove_claim_or_other_annotations(programs, admission_request, deployment, annotation):
    proposed = copy.deepcopy(deployment)
    proposed["metadata"]["annotations"].pop(annotation)
    assert not admitted(programs, admission_request, deployment, proposed)


def test_empty_claim_and_missing_old_object_fail_closed(programs, admission_request, deployment):
    proposed = copy.deepcopy(deployment)
    proposed["metadata"]["annotations"][CLAIM] = ""
    assert not admitted(programs, admission_request, deployment, proposed)
    proposed["metadata"]["annotations"][CLAIM] = "operation:2"
    assert not admitted(programs, admission_request, None, proposed)


def test_exact_worker_identity_is_guarded_even_without_publisher_group(programs, admission_request):
    assert "adp:smart-endpoint-release" not in admission_request["userInfo"]["groups"]
    assert matches(programs, admission_request)
    admission_request["userInfo"]["groups"].append("adp:smart-endpoint-release")
    assert matches(programs, admission_request)
    admission_request["userInfo"]["username"] = "system:serviceaccount:another-namespace:smart-endpoint-reconciler"
    assert not matches(programs, admission_request)


def test_worker_scale_access_is_preserved_but_direct_replica_patch_is_guarded(programs, admission_request):
    for resource in ("deployments", "deployments/scale"):
        assert any("patch" in rule["verbs"] and resource in rule["resources"] and rule["resourceNames"] == ["von"]
                   for rule in ROLE["rules"])
    assert matches(programs, admission_request)
    admission_request["subResource"] = "scale"
    assert not matches(programs, admission_request)


def test_worker_cannot_use_the_fence_on_another_target(programs, admission_request, deployment):
    proposed = copy.deepcopy(deployment)
    proposed["metadata"]["annotations"][CLAIM] = "operation:2"
    admission_request["namespace"] = "another-namespace"
    assert not admitted(programs, admission_request, deployment, proposed)
    admission_request["namespace"] = "smart-gateway"
    proposed["metadata"]["name"] = "another-deployment"
    assert not admitted(programs, admission_request, deployment, proposed)
