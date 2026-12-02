"""Bind catalog recovery to a signed Gateway deployment and fresh runtime reads."""

import hashlib
import json
from functools import partial

from tests.e2e.product_onboarding.product_catalog_release import pin_catalog_release
from tests.e2e.product_onboarding.product_completion_observe import latest_release


class CatalogRuntime:
    def __init__(self, provider, environment, *, session=None, store=None, reader=None):
        import boto3
        from deployment_evidence.store import EvidenceStore
        from src.orchestration.deployment_runtime_reader import KubernetesRuntime, PilotRuntimeReader

        self.provider, self.environment = provider, environment
        self.session = session or boto3.Session(region_name=environment["AWS_REGION"])
        if self.session.client("sts").get_caller_identity()["Account"] != environment["ACCOUNT_ID"]:
            raise ValueError("Catalog runtime reader is in another AWS account")
        self.store = store or EvidenceStore(s3=self.session.client("s3"))
        self.reader = reader or PilotRuntimeReader(kubernetes=partial(
            KubernetesRuntime, proof_invoke_url=environment["ADP_RUNTIME_PROOF_INVOKE_URL"]))

    def observe(self, artifact, digest, reference):
        cluster, namespace = artifact.resource_id.split("/", 1)
        description = self.session.client("eks").describe_cluster(name=cluster)["cluster"]
        runtime = self.reader.inspect(self.session, description, namespace, artifact=artifact,
            artifact_hash=digest, evidence_ref=reference, environment="dev")
        # PilotRuntimeReader verifies every ready serving pod's SQL and image
        # heads before returning this common head and the exact checked UIDs.
        return {"runtime_receipt": runtime.model_dump(mode="json"),
                "source_revision": runtime.actual_revision, "pod_uids": runtime.pod_uids,
                "tick_verified": runtime.tick_digest == artifact.image_digest,
                "tick_digest": runtime.tick_digest,
                "database_heads": [runtime.migration_head] * len(runtime.pod_uids),
                "image_heads": [runtime.migration_head] * len(runtime.pod_uids),
                "observation_ref": "runtime:sha256:" + hashlib.sha256(
                    json.dumps(runtime.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()}

    def pin(self):
        source = self.provider.binding["source_revision"]
        release, _, _ = latest_release("gateway-backend", source=source,
            account=self.environment["ACCOUNT_ID"], region=self.environment["AWS_REGION"],
            environment="dev", repository=self.environment["GITHUB_REPOSITORY"],
            repository_id=int(self.environment["GITHUB_REPOSITORY_ID"]), store=self.store)
        selection = {"repository": self.environment["GITHUB_REPOSITORY"], "repository_id": release.repository_id,
                     "environment": "dev", "workflow_path": release.workflow_path,
                     "source_revision": release.source_revision, "workflow_revision": release.workflow_revision,
                     "run_id": release.run_id, "attempt": release.run_attempt,
                     "account_id": release.account_id, "region": release.region,
                     "resource_id": release.resource_id, "schema_head": release.migration_head,
                     "image_digest": release.image_digest}
        state = self.provider.state
        previous = state.document.get("catalog_runtime_selection")
        if previous is not None and previous != selection:
            raise ValueError("Catalog recovery cannot replace its selected deployment")
        # Persist the selected native identity before the independent observation.
        state.save({**state.document, "catalog_runtime_selection": selection})
        return pin_catalog_release(state, selection, self.store, self.observe)

    def __call__(self, original):
        state = self.provider.state
        if original != state.document.get("catalog_release"):
            raise ValueError("Catalog release read differs from original pinned receipt")
        selection = state.document["catalog_runtime_selection"]
        # Re-read the same signed artifact and actual runtime, never infer
        # recovery from the earlier successful observation or a later release.
        observations = list(state.document.get("catalog_runtime_observations", []))
        if len(observations) >= 12:
            raise ValueError("Catalog runtime recovery exceeded its observation bound")
        observed = pin_catalog_release(state, selection, self.store, self.observe, persist=False)
        state.save({**state.document, "catalog_runtime_observations": [*observations, observed]})
        return observed
