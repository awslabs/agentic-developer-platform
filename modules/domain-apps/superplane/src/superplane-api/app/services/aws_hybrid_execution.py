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

    async def expected_gpus(self, index):
        instance_id = self.allocated(index)
        observation = await self.inventory(fresh=True)
        matches = [row for row in observation["instances"] if row["id"] == instance_id]
        hybrid.require(
            len(matches) == 1
            and matches[0]["state"] == "RUNNING"
            and type(matches[0].get("gpu_count")) is int,
            "Original AWS physical GPU count is unavailable; refresh provider inventory support",
        )
        # AWSHybridBackend already validated model, minimum requested sizing and
        # approved ceiling against the actual EC2 instance type.
        return matches[0]["gpu_count"]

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


class IssueNativeAWSProvider(IssueAWSHybridProvider):
    @property
    def compute_region(self):
        return getattr(self, "meta", {}).get("native_binding", {}).get("region")

    def make_backend(self, sky, plan, context):
        from superplane_executor.native_aws_backend import NativeAWSBackend

        return NativeAWSBackend(
            sky, plan, context.verify, context.target["registered_binding"]["role_arn"]
        )

    async def load(self):
        await super().load()
        if "native_binding" in self.meta:
            self.backend.bind(self.meta["native_binding"])

    async def inventory(self, *, fresh=False, allow_pending=False):
        if self.observation is not None and not fresh:
            return self.observation
        await self.backend.identity()
        if self.backend.selected is None:
            rows = await self.context.journal()
            launch = next(
                (row for row in rows if row["operation_kind"] == "launch"), None
            )
            if launch is not None:
                hybrid.require(
                    launch["request_id"], "Original native launch handle is unavailable"
                )
                status = await self.sky.status(launch["request_id"])
                hybrid.require(
                    status not in hybrid.ACTIVE,
                    "Native Sky placement is still in progress",
                )
                down = next(
                    (row for row in rows if row["operation_kind"] == "delete_cluster"),
                    None,
                )
                placement = await self.backend.placement(
                    self.scope,
                    launch["request_id"],
                    down["request_id"] if down else None,
                )
                hybrid.require(
                    set(placement)
                    == {
                        "provider",
                        "account_id",
                        "operation_id",
                        "cluster_name",
                        "cloud_cluster_name",
                        "region",
                        "binding",
                        "proof",
                        "state",
                    }
                    and placement.get("provider") == "aws"
                    and placement.get("account_id")
                    == self.plan.data["provider_account_id"]
                    and placement.get("operation_id") == self.scope["operation_id"]
                    and placement.get("cluster_name") == self.plan.cluster_name
                    and placement.get("state")
                    in {"selected", "empty", "missing", "pending"}
                )
                if (
                    placement.get("binding") is not None
                    or placement["state"] == "pending"
                ):
                    hybrid.require(
                        placement["cloud_cluster_name"] == self.plan.cloud_cluster_name
                    )
                if placement["state"] == "pending" and allow_pending:
                    return None
                if (
                    placement["state"] in {"selected", "empty"}
                    and placement.get("binding") is not None
                ):
                    self.backend.bind(placement["binding"])
                    hybrid.require(
                        placement["region"] == self.backend.selected["region"]
                    )
                    self.meta["native_binding"] = self.backend.selected["binding"]
                    await self.save()
                    await self.remember(
                        hybrid.SimpleNamespace(
                            **{
                                **dict(launch),
                                **{
                                    key: self.scope[key]
                                    for key in (
                                        "operation_id",
                                        "org_id",
                                        "workspace_id",
                                    )
                                },
                            }
                        ),
                        self.plan,
                        launch["request_id"],
                        self.compute_region,
                    )
                else:
                    # Only the new native request's enforced cleanup protocol may
                    # prove empty. Arbitrary absent Sky state is never absence.
                    hybrid.require(
                        placement["state"] == "empty"
                        and placement.get("proof")
                        in {"native-launch-exhausted", "native-down-succeeded"}
                        and status in {"FAILED", "CANCELLED", "SUCCEEDED"},
                        "Native allocation absence has not been verified",
                    )
            if self.backend.selected is None:
                self.observation = {key: [] for key in self.kinds}
                self.observation.update(provider="aws", region=None, complete=True)
                return self.observation
        return await super().inventory(fresh=True)

    async def capture_before_down(self, rows, statuses):
        await self.inventory(fresh=True, allow_pending=True)
        if self.backend.selected is not None:
            await super().capture_before_down(rows, statuses)

    async def reconcile_failure(self, observations):
        # Idempotent cleanup of a new native request that never acquired an
        # instance. Keep the actual failed Sky request status; record ABSENT in
        # the existing operation journal only after fresh native empty proof.
        if (
            self.backend.selected is None
            and {item["action"] for item in observations} == {"launch", "down"}
            and len(observations) == 2
        ):
            states = {item["action"]: item["status"] for item in observations}
            if states["launch"] in {"FAILED", "CANCELLED"} and states["down"] in {
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
            }:
                rows = await self.context.journal()
                expected = {item["action"]: item["request_id"] for item in observations}
                hybrid.require(
                    len(rows) == 2
                    and {row["operation_kind"] for row in rows}
                    == {"launch", "delete_cluster"}
                    and all(
                        row["request_id"]
                        and row["request_id"]
                        == expected[
                            "down"
                            if row["operation_kind"] == "delete_cluster"
                            else "launch"
                        ]
                        for row in rows
                    ),
                    "Original native launch/down requests changed",
                )
                await self.context.verify()
                async with self.context.owner.operation_connect() as connection:
                    calls = [
                        await hybrid.read_call(
                            connection, idempotency_key=row["idempotency_key"]
                        )
                        for row in rows
                    ]
                if all(
                    call is not None and call.outcome is hybrid.CallOutcome.ABSENT
                    for call in calls
                ):
                    # The original proof already resolved these exact calls.
                    # The finalizer still performs fresh fenced discovery; do
                    # not spend its request deadline repeating this earlier step.
                    return True, False
                await self.inventory(fresh=True)
                if self.backend.selected is None:
                    changed = False
                    for row in rows:
                        async with self.context.owner.operation_connect() as connection:
                            call = await hybrid.read_call(
                                connection, idempotency_key=row["idempotency_key"]
                            )
                        hybrid.require(call is not None)
                        if call.outcome is None:
                            await self.context.verify()
                            await self.context.runtime.observe(
                                idempotency_key=row["idempotency_key"],
                                outcome=hybrid.CallOutcome.ABSENT,
                                detail="Original native Sky request and current allocation absence verified",
                            )
                            changed = True
                        else:
                            hybrid.require(
                                call.outcome
                                in {
                                    hybrid.CallOutcome.ABSENT,
                                    hybrid.CallOutcome.SUCCEEDED,
                                }
                            )
                    return True, changed
        return await super().reconcile_failure(observations)

    def retained_resources(self):
        if self.backend.selected is None:
            return
        yield from super().retained_resources()

    def allocated(self, index):
        hybrid.require(
            self.backend.selected is not None,
            "Native Sky placement has not been observed",
        )
        return super().allocated(index)


async def execute(context, action):
    from superplane_executor.plan import Plan

    plan = Plan.read(context.operation, context.target)
    provider_type = (
        IssueNativeAWSProvider if plan.native_aws else IssueAWSHybridProvider
    )
    return await hybrid.execute(context, action, provider_type=provider_type)
