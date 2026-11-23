"""Exact ownership contract for the selected canonical context-mcp builder."""
import json


ADDRESSES = {
    f'module.images_build.{kind}.agent_context_images["context-mcp"]'
    for kind in ("aws_ecr_repository", "aws_ecr_lifecycle_policy", "aws_codebuild_project")
}


def lifecycle_policy():
    return {"rules": [
        {"rulePriority": 1, "description": "Expire untagged images older than 7 days",
         "selection": {"tagStatus": "untagged", "countType": "sinceImagePushed", "countUnit": "days", "countNumber": 7},
         "action": {"type": "expire"}},
        {"rulePriority": 2, "description": "Keep last 10 tagged images",
         "selection": {"tagStatus": "any", "countType": "imageCountMoreThan", "countNumber": 10},
         "action": {"type": "expire"}},
    ]}


def resources(state):
    result = {}
    for resource in state.get("resources", []):
        if resource.get("mode", "managed") != "managed":
            continue
        for item in resource.get("instances", []):
            address = resource.get("module", "") + "." + resource["type"] + "." + resource["name"]
            if "index_key" in item:
                address += "[" + json.dumps(item["index_key"]) + "]"
            if address not in ADDRESSES or address in result or item.get("deposed"):
                raise ValueError("Agent-context state contains resources outside the selected original image builder")
            result[address] = item["attributes"]
    return result


def build_only_state(state, *, account, region, environment):
    """Identify completed image prerequisites without selecting the full runtime.

    Runtime/mixed ownership is never exempted from the existing module gates.
    A subset of the exact builder cannot be treated as an installed runtime or
    completed prerequisites: it must first be reconciled by its own installer.
    This is state classification, not a substitute for the builder's live checks.
    """
    if any(resource.get("module") != "module.images_build" or resource.get("name") != "agent_context_images"
           or resource.get("type") not in {"aws_ecr_repository", "aws_ecr_lifecycle_policy", "aws_codebuild_project"}
           for resource in state.get("resources", []) if resource.get("mode", "managed") == "managed"):
        return False
    owned = resources(state)
    if not owned:
        return False
    if set(owned) != ADDRESSES:
        raise ValueError("Partial context-mcp image builder requires canonical reconciliation")
    name = f"adp-{environment}-agent-context-context-mcp"
    repository = owned['module.images_build.aws_ecr_repository.agent_context_images["context-mcp"]']
    lifecycle = owned['module.images_build.aws_ecr_lifecycle_policy.agent_context_images["context-mcp"]']
    project = owned['module.images_build.aws_codebuild_project.agent_context_images["context-mcp"]']
    if not (repository.get("id") == repository.get("name") == name
            and repository.get("arn") == f"arn:aws:ecr:{region}:{account}:repository/{name}"
            and lifecycle.get("id") == lifecycle.get("repository") == name
            and json.loads(lifecycle.get("policy", "null")) == lifecycle_policy()
            and project.get("name") == name + "-build"
            and project.get("id") == project.get("arn") == f"arn:aws:codebuild:{region}:{account}:project/{name}-build"
            and project.get("service_role") == f"arn:aws:iam::{account}:role/adp-{environment}-codebuild-agent-context-context-mcp"):
        raise ValueError("Context-mcp image builder differs from its original target identity")
    return True


def role_binding(platform):
    roles, policies = [], []
    for resource in platform.get("resources", []):
        if resource.get("mode", "managed") != "managed" or resource.get("module") != "module.codebuild" or resource.get("name") != "agent_context_image":
            continue
        for item in resource.get("instances", []):
            if item.get("index_key") == "context-mcp" and not item.get("deposed"):
                if resource["type"] == "aws_iam_role":
                    roles.append(item["attributes"])
                if resource["type"] == "aws_iam_role_policy":
                    policies.append(item["attributes"])
    if len(roles) != 1 or len(policies) != 1:
        raise ValueError("Original platform state must own the exact context-mcp build role and scope")
    role = roles[0]
    output = platform.get("outputs", {}).get("agent_context_codebuild_role_arns", {}).get("value", {})
    if output.get("context-mcp") != role["arn"] or policies[0]["role"] != role["name"] or policies[0]["name"] != "build-scope":
        raise ValueError("Context-mcp build-role outputs differ from their original owner state")
    return {"role": role, "policy": json.loads(policies[0]["policy"])}


def verify_role(client, binding):
    role = binding["role"]
    live = client.get_role(RoleName=role["name"])["Role"]
    policy = client.get_role_policy(RoleName=role["name"], PolicyName="build-scope")["PolicyDocument"]
    attached = client.list_attached_role_policies(RoleName=role["name"])["AttachedPolicies"]
    inline = client.list_role_policies(RoleName=role["name"])["PolicyNames"]
    if not (live["Arn"] == role["arn"] and live["RoleId"] == role["unique_id"]
            and live["AssumeRolePolicyDocument"] == json.loads(role["assume_role_policy"])
            and live.get("PermissionsBoundary", {}).get("PermissionsBoundaryArn") == role.get("permissions_boundary")
            and policy == binding["policy"] and not attached and inline == ["build-scope"]):
        raise ValueError("Platform-owned context-mcp build role changed from its exact reviewed state")


def verify_resources(client, state, *, account, region, environment, role_arn):
    owned = resources(state)
    if set(owned) != ADDRESSES:
        raise ValueError("Original context-mcp build state is incomplete")
    name = f"adp-{environment}-agent-context-context-mcp"
    expected_arn = f"arn:aws:ecr:{region}:{account}:repository/{name}"
    repo = client("ecr").describe_repositories(repositoryNames=[name])["repositories"]
    if len(repo) != 1 or repo[0]["repositoryArn"] != expected_arn or repo[0]["imageTagMutability"] != "IMMUTABLE":
        raise ValueError("Selected image repository identity or immutability changed")
    if repo[0]["encryptionConfiguration"]["encryptionType"] != "KMS" or repo[0]["imageScanningConfiguration"]["scanOnPush"] is not True:
        raise ValueError("Selected image repository encryption changed")
    recorded = owned['module.images_build.aws_ecr_repository.agent_context_images["context-mcp"]']
    if recorded.get("arn") != expected_arn or recorded.get("name") != name:
        raise ValueError("Image repository differs from its original state")
    actual_policy = json.loads(client("ecr").get_lifecycle_policy(repositoryName=name)["lifecyclePolicyText"])
    if actual_policy != lifecycle_policy() or actual_policy != json.loads(owned['module.images_build.aws_ecr_lifecycle_policy.agent_context_images["context-mcp"]']["policy"]):
        raise ValueError("Image lifecycle policy differs from its original state")
    project_name = name + "-build"
    projects = client("codebuild").batch_get_projects(names=[project_name])["projects"]
    expected_project = f"arn:aws:codebuild:{region}:{account}:project/{project_name}"
    recorded = owned['module.images_build.aws_codebuild_project.agent_context_images["context-mcp"]']
    if len(projects) != 1 or projects[0]["arn"] != expected_project or recorded.get("arn") != expected_project:
        raise ValueError("Image build project differs from its original state")
    project = projects[0]
    values = {row["name"]: (row["type"], row["value"]) for row in project["environment"]["environmentVariables"]}
    expected_values = {"BUILD_DIR": ("PLAINTEXT", "modules/agent-context/images/context-mcp"),
                       "ECR_REPO": ("PLAINTEXT", f"{account}.dkr.ecr.{region}.amazonaws.com/{name}"),
                       "AWS_REGION": ("PLAINTEXT", region)}
    if not (project["serviceRole"] == role_arn and values == expected_values
            and len(project["environment"]["environmentVariables"]) == 3
            and project["source"]["type"] == "S3"
            and project["source"]["location"] == f"adp-terraform-state-{account}/codebuild/src/{project_name}/explicit-source-required.zip"
            and project["source"]["buildspec"] == "codebuild/bs-agent-context-image.yml"
            and project["environment"]["privilegedMode"] is True and not project.get("vpcConfig")
            and project["environment"]["type"] == "LINUX_CONTAINER"
            and project["environment"]["image"] == "aws/codebuild/amazonlinux2-x86_64-standard:5.0"
            and project["environment"]["computeType"] == "BUILD_GENERAL1_MEDIUM"
            and project["environment"]["imagePullCredentialsType"] == "CODEBUILD"
            and project["artifacts"]["type"] == "NO_ARTIFACTS"
            and project["logsConfig"]["cloudWatchLogs"]["status"] == "ENABLED"
            and project["logsConfig"]["cloudWatchLogs"]["groupName"] == "/aws/codebuild/" + project_name
            and project["timeoutInMinutes"] == 60):
        raise ValueError("Image build project has unreviewed source, role, environment or network settings")
