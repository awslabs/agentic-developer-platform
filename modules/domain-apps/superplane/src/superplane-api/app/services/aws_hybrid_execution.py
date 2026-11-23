"""AWS compute in one admitted remote region, joined to the registered EKS target."""

from superplane_executor.aws_hybrid_backend import AWSHybridBackend
from superplane_executor.provider import launch_overrides

from app.services import nebius_execution as hybrid
from app.services.failed_launch import reconcile_empty


class IssueAWSHybridProvider(hybrid.IssueNebiusProvider):
    compute_provider = "aws"
    metadata_key = "aws_hybrid_execution"
    kinds = {
        **hybrid.KINDS,
        "spot_requests": ("spot_request_ids", "spot-instances-request"),
        "network_interfaces": ("network_interface_ids", "network-interface"),
    }

    @property
    def compute_region(self):
        return self.plan.region_bindings[0]["region"]

    def make_backend(self, sky, plan, context):
        return AWSHybridBackend.from_plan(sky, plan, context.verify)

    def launch_config(self):
        return launch_overrides(self.plan)

    async def reconcile_failure(self, observations):
        resolved, changed = await super().reconcile_failure(observations)
        if resolved:
            return resolved, changed
        context = self.context
        rows = await context.journal()
        resolved = await reconcile_empty(
            context,
            self,
            self.finalizer(),
            self.plan,
            rows,
            observations,
            verify_identity=self.backend.identity,
        )
        # Empty proof is minted by the existing finalizer only after another
        # complete, fenced provider discovery. No historical membership is invented.
        return resolved, False


async def execute(context, action):
    return await hybrid.execute(context, action, provider_type=IssueAWSHybridProvider)
