"""Native Sky placement discovery followed by the existing AWS hybrid backend."""

from copy import deepcopy
import re

from .aws_hybrid_backend import AWSHybridBackend
from .nebius_backend import require
from .plan import REGIONAL_BINDING_FIELDS
from .provider import verify_sky_identity


class NativeAWSBackend(AWSHybridBackend):
    def __init__(self, sky, plan, authorize, role_arn):
        require(plan.native_aws is not None and plan.hybrid is not None)
        self.sky, self.plan, self.authorize, self.role_arn = (
            sky,
            plan,
            authorize,
            role_arn,
        )
        self.selected = None
        self.policy = {
            "account_id": plan.data["provider_account_id"],
            "instance_profile": plan.native_aws["instance_profile"],
            **({"spot": False} if not plan.spot_only else {}),
            **{
                key: plan.data[key]
                for key in (
                    "node_count",
                    "disk_size",
                    "accelerators",
                    "max_gpus_per_node",
                )
            },
        }

    async def identity(self):
        await self.authorize()
        identity = await self.sky.identity()
        verify_sky_identity(identity, self.plan, self.role_arn)
        require(identity.get("native_placement_guard") == 1)
        if self.selected is not None:
            await super().identity()
        return identity

    def bind(self, binding):
        require(isinstance(binding, dict) and set(binding) == REGIONAL_BINDING_FIELDS)
        require(binding["instance_profile"] == self.policy["instance_profile"])
        for key, pattern in {
            "region": r"[a-z]{2}-[a-z]+-[0-9]",
            "image_id": r"ami-[0-9a-f]{8,17}",
            "vpc_id": r"vpc-[0-9a-f]{8,17}",
            "security_group_id": r"sg-[0-9a-f]{8,17}",
        }.items():
            require(
                isinstance(binding[key], str) and re.fullmatch(pattern, binding[key])
            )
        require(
            all(
                isinstance(binding[key], str) and 1 <= len(binding[key]) <= 255
                for key in ("vpc_name", "security_group")
            )
        )
        subnets = binding["subnet_ids"]
        require(
            isinstance(subnets, list)
            and 1 <= len(subnets) <= 8
            and all(
                isinstance(item, str) and re.fullmatch(r"subnet-[0-9a-f]{8,17}", item)
                for item in subnets
            )
            and len(set(subnets)) == len(subnets)
        )
        if self.selected is not None:
            require(self.selected["binding"] == binding)
        selected = {
            "provider": "aws",
            "account_id": self.policy["account_id"],
            "region": binding["region"],
            "binding": deepcopy(binding),
            **({"spot": False} if not self.plan.spot_only else {}),
            **{
                key: self.policy[key]
                for key in (
                    "node_count",
                    "disk_size",
                    "accelerators",
                    "max_gpus_per_node",
                )
            },
        }
        AWSHybridBackend.__init__(self, self.sky, selected, self.authorize)

    async def placement(self, scope, launch_request_id, down_request_id=None):
        return await self._request(
            "POST",
            "/placement",
            json={
                **scope,
                "policy": self.policy,
                "launch_request_id": launch_request_id,
                **({"down_request_id": down_request_id} if down_request_id else {}),
            },
        )
