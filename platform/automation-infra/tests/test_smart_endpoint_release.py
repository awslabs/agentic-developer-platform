"""The endpoint publisher can apply its manifests without borrowing gateway authority."""

from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[3]
DOCUMENTS = list(yaml.safe_load_all((ROOT / "platform/automation-infra/smart-endpoint-release-rbac.yaml").read_text()))


def allows(namespace, verb, group, resource, name=None):
    roles = [document for document in DOCUMENTS if document["kind"] == "ClusterRole" or
             (document["kind"] == "Role" and document["metadata"]["namespace"] == namespace)]
    return any(verb in rule["verbs"] and group in rule["apiGroups"] and resource in rule["resources"]
               and ("resourceNames" not in rule or name in rule["resourceNames"])
               for role in roles for rule in role["rules"])


@pytest.mark.parametrize("group,resource", [("eks.amazonaws.com", "nodeclasses"), ("karpenter.sh", "nodepools")])
def test_terraform_can_create_and_reconcile_only_the_named_gpu_resources(group, resource):
    assert allows(None, "create", group, resource)
    for verb in ("get", "patch", "update"):
        assert allows(None, verb, group, resource, "smart-gateway-von-gpu")
        assert not allows(None, verb, group, resource, "another-pool")
    assert not allows(None, "delete", group, resource, "smart-gateway-von-gpu")
    assert allows(None, "list", "apiextensions.k8s.io", "customresourcedefinitions")


def test_workflow_can_apply_each_manifest_and_read_its_inputs():
    manifests = ROOT / "modules/smart-gateway/endpoint/k8s"
    resources = {"Deployment": ("apps", "deployments"), "ServiceAccount": ("", "serviceaccounts"),
                 "Service": ("", "services"), "Role": ("rbac.authorization.k8s.io", "roles"),
                 "RoleBinding": ("rbac.authorization.k8s.io", "rolebindings"), "Namespace": ("", "namespaces"),
                 "NetworkPolicy": ("networking.k8s.io", "networkpolicies")}
    for manifest in manifests.glob("*.yaml"):
        for document in yaml.safe_load_all(manifest.read_text()):
            group, resource = resources[document["kind"]]
            metadata = document["metadata"]
            verbs = ("get", "patch") if document["kind"] == "Namespace" else ("get", "create", "patch")
            for verb in verbs:
                assert allows(metadata.get("namespace"), verb, group, resource, metadata["name"])
    assert allows("adp-gateway", "get", "", "configmaps", "bedrockgateway-config")
    for verb in ("list", "watch"):
        assert allows("adp-gateway", verb, "apps", "deployments", "smart-endpoint-reconciler")
    for verb in ("get", "patch"):
        assert allows("smart-gateway", verb, "apps", "deployments/scale", "von")


def test_publisher_cannot_change_gateway_workloads_secrets_or_its_own_authority():
    for resource in ("secrets", "pods", "pods/exec", "nodes"):
        for verb in ("get", "create", "patch", "delete"):
            assert not allows("adp-gateway", verb, "", resource)
    assert not allows("adp-gateway", "patch", "apps", "deployments", "bedrockgateway")
    assert not allows("adp-gateway", "patch", "", "configmaps", "bedrockgateway-config")
    for resource in ("clusterroles", "clusterrolebindings"):
        assert not allows(None, "create", "rbac.authorization.k8s.io", resource)
        assert not allows(None, "patch", "rbac.authorization.k8s.io", resource, "smart-endpoint-release")
    for document in DOCUMENTS:
        if document["kind"] in ("RoleBinding", "ClusterRoleBinding"):
            assert document["subjects"] == [{"kind": "Group", "name": "adp:smart-endpoint-release"}]


def test_create_authority_is_paired_with_fail_closed_name_and_workload_admission():
    policy = next(document for document in DOCUMENTS if document["kind"] == "ValidatingAdmissionPolicy")
    binding = next(document for document in DOCUMENTS if document["kind"] == "ValidatingAdmissionPolicyBinding")
    assert policy["spec"]["failurePolicy"] == "Fail"
    assert policy["spec"]["matchConditions"][0]["expression"] == "'adp:smart-endpoint-release' in request.userInfo.groups"
    assert binding["spec"] == {"policyName": policy["metadata"]["name"], "validationActions": ["Deny"]}
    assert policy["spec"]["matchConstraints"]["resourceRules"][0]["operations"] == ["CREATE", "UPDATE"]
    expressions = "\n".join(validation["expression"] for validation in policy["spec"]["validations"])
    for constraint in ("object.metadata.name == 'smart-gateway-von-gpu'", "object.spec.limits == {'nvidia.com/gpu': '1'}",
                       "requirement.values == ['g5.xlarge']", "serviceAccountName == 'smart-endpoint-reconciler'",
                       "!object.spec.template.spec.hostNetwork", "has(volume.emptyDir)", "!has(variable.valueFrom)"):
        assert constraint in expressions


def test_workflow_selects_the_dedicated_profile_and_a_session_covering_build_timeout():
    workflow = yaml.safe_load((ROOT / ".github/workflows/smart-endpoint.yml").read_text())
    deploy = workflow["jobs"]["deploy"]
    assert deploy["environment"] == "adp-smart-endpoint-deploy-dev"
    identity = next(step for step in deploy["steps"] if step.get("uses") == "./.github/actions/trusted-deployment")
    assert identity["with"]["duration_seconds"] == "10800"
    assert deploy["timeout-minutes"] * 60 <= int(identity["with"]["duration_seconds"])


def test_classifier_network_policy_is_admitted_only_in_its_shipped_shape():
    """#9709: the publisher may create the von ingress policy, but only TCP 8000 to von with no egress."""
    import copy

    import celpy

    names = next(document for document in DOCUMENTS if document["kind"] == "ValidatingAdmissionPolicy"
                 and document["metadata"]["name"] == "smart-endpoint-release-names")
    expression = next(item["expression"] for item in names["spec"]["validations"] if "networkpolicies" in item["expression"])
    environment = celpy.Environment()
    program = environment.program(environment.compile(expression))
    request = {"resource": {"resource": "networkpolicies", "group": "networking.k8s.io"}, "namespace": "smart-gateway",
               "userInfo": {"groups": ["adp:smart-endpoint-release"]}}
    policy = yaml.safe_load((ROOT / "modules/smart-gateway/endpoint/k8s/von-networkpolicy.yaml").read_text())

    def admitted(candidate):
        # failurePolicy: Fail — an evaluation error denies the request, exactly like a false result.
        try:
            return bool(program.evaluate({"request": celpy.json_to_cel(request), "object": celpy.json_to_cel(candidate)}))
        except celpy.CELEvalError:
            return False

    assert admitted(policy)
    for verb in ("get", "create", "patch"):
        assert allows("smart-gateway", verb, "networking.k8s.io", "networkpolicies", policy["metadata"]["name"])
    extra_port = copy.deepcopy(policy)
    extra_port["spec"]["ingress"][0]["ports"].append({"protocol": "TCP", "port": 22})
    with_egress = copy.deepcopy(policy)
    with_egress["spec"]["policyTypes"] = ["Ingress", "Egress"]
    with_egress["spec"]["egress"] = [{}]
    other_pods = copy.deepcopy(policy)
    other_pods["spec"]["podSelector"] = {}
    from_anywhere_named = copy.deepcopy(policy)
    from_anywhere_named["spec"]["ingress"][0]["from"] = [{"namespaceSelector": {}}]
    # Review R1: an added matchExpressions requirement would make the selector match no pod,
    # silently lifting the restriction while matchLabels still reads app=von.
    deselected_von = copy.deepcopy(policy)
    deselected_von["spec"]["podSelector"]["matchExpressions"] = [{"key": "app", "operator": "DoesNotExist"}]
    for candidate in (extra_port, with_egress, other_pods, from_anywhere_named, deselected_von):
        assert not admitted(candidate)
