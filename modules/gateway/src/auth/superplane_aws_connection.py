"""Target metadata and read-only checks for Product Superplane AWS connections.

Infrastructure definitions are owned by the Superplane module. This adapter only
validates the saved connection target; it does not establish network or RBAC access.
"""

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class SuperplaneTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    region: str = Field(pattern=r"^(us|eu|ap|ca|sa|me|af|il|mx)-[a-z]+-[0-9]+$")
    cluster_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
    vpc_id: str = Field(pattern=r"^vpc-(?:[0-9a-f]{8}|[0-9a-f]{17})$")
    cluster_security_group_id: str = Field(pattern=r"^sg-(?:[0-9a-f]{8}|[0-9a-f]{17})$")
    connection_name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")

    @classmethod
    def from_scopes(cls, scopes):
        return cls.model_validate({key: scopes.get(f"superplane_{key}") for key in cls.model_fields})


def verify_superplane_target(assumed, scopes: dict, account_id: str) -> str | None:
    """Verify exact EKS identity, placement and private-endpoint prerequisite."""
    try:
        target = SuperplaneTarget.from_scopes(scopes)
    except ValidationError:
        return "superplane_target_invalid"
    credentials = dict(
        aws_access_key_id=assumed.access_key_id,
        aws_secret_access_key=assumed.secret_access_key,
        aws_session_token=assumed.session_token,
        region_name=target.region,
        config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}),
    )
    try:
        cluster = boto3.client("eks", **credentials).describe_cluster(name=target.cluster_name)["cluster"]
        vpc = cluster.get("resourcesVpcConfig", {})
        if (
            cluster.get("arn") != f"arn:aws:eks:{target.region}:{account_id}:cluster/{target.cluster_name}"
            or cluster.get("name") != target.cluster_name
            or vpc.get("vpcId") != target.vpc_id
            or vpc.get("clusterSecurityGroupId") != target.cluster_security_group_id
        ):
            return "superplane_target_mismatch"
        if cluster.get("status") != "ACTIVE" or not vpc.get("endpointPrivateAccess"):
            return "superplane_target_not_ready"
    except (ClientError, BotoCoreError):
        return "superplane_target_unavailable"
    return None
