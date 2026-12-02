"""Fail-closed target and source binding checks for the optional Insights release."""

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path


SHA = re.compile(r"[a-f0-9]{40}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
CELL = re.compile(r"[a-zA-Z0-9_-]{1,36}\Z")
WORKLOAD = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?/[a-z0-9]([-a-z0-9]*[a-z0-9])?\Z")
CHECKS = tuple(f"CONT-0{index}" for index in range(1, 7))
FEEDS = frozenset(("github.story_history", "gitlab.story_history", "jira.issue_snapshot",
                   "github.pipeline_runs", "gitlab.pipeline_runs", "github.ci_reports",
                   "gitlab.ci_reports", "github.deployment_observation",
                   "gitlab.deployment_observation", "adp.delivery", "adp.usage"))
DEFAULT_PROVIDERS = "github,gitlab,jira"
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "gateway"))


def provider_scope(env):
    # The accepted delivery contract pins this workflow input. Never infer a
    # smaller scope from missing connections or observations.
    value = env.get("ADP_CONTINUOUS_PROVIDERS", DEFAULT_PROVIDERS)
    if value not in (DEFAULT_PROVIDERS, "github,gitlab"):
        raise ValueError("Unsupported continuous provider scope")
    providers = value.split(",")
    feeds = frozenset(feed for feed in FEEDS if feed.split(".", 1)[0] in [*providers, "adp"])
    return providers, feeds


def matches_provider_scope(document, providers):
    # Old full-coverage inputs remain valid; reduced coverage must be explicit
    # in both the source setup and the independently produced observations.
    return document.get("providers", DEFAULT_PROVIDERS.split(",")) == providers


def required(env, name, pattern=None):
    value = env.get(name, "")
    if not isinstance(value, str) or not value or (pattern and not pattern.fullmatch(value)):
        raise ValueError("Missing or invalid protected release input: " + name)
    return value


def read_command(arguments):
    return subprocess.check_output(arguments, timeout=30)


def json_command(read, *arguments):
    value = read(arguments)
    return json.loads(value)


def image_binding(env, read, name, revision, repository):
    account = env["ADP_ACCOUNT_ID"]
    region = env["AWS_REGION"]
    image = required(env, name, re.compile(
        rf"{account}\.dkr\.ecr\.{region}\.amazonaws\.com/{repository}@sha256:[a-f0-9]{{64}}\Z"))
    digest = image.rsplit("@", 1)[1]
    details = json_command(read, "aws", "ecr", "describe-images", "--region", region,
                           "--repository-name", repository, "--image-ids", "imageDigest=" + digest,
                           "--output", "json")["imageDetails"]
    tag = revision + "-worker" if name == "ADP_CONTINUOUS_COLLECTOR_IMAGE" else "source-" + revision
    if len(details) != 1 or details[0]["imageDigest"] != digest or tag not in details[0].get("imageTags", []):
        raise ValueError("Reviewed source tag and immutable image digest differ: " + name)
    return image


def observed_workload(read, kubeconfig, namespace, deployment, expected_image, *, allow_previous=False):
    observed = json_command(read, "kubectl", "--kubeconfig", kubeconfig, "-n", namespace,
                            "get", "deployment", deployment, "-o", "json")
    metadata = observed["metadata"]
    spec = observed["spec"]
    status = observed.get("status", {})
    images = [item["image"] for item in spec["template"]["spec"]["containers"]]
    if (metadata["namespace"] != namespace or metadata["name"] != deployment
            or spec.get("replicas", 0) < 1 or status.get("readyReplicas", 0) != spec["replicas"]
            or status.get("observedGeneration", 0) != metadata.get("generation")
            or (len(images) != 1 or not re.fullmatch(
                re.escape(expected_image.split("@", 1)[0]) + r"@sha256:[a-f0-9]{64}", images[0])
                if allow_previous else images != [expected_image])):
        raise ValueError("Selected workload is not ready on its pinned image: " + namespace + "/" + deployment)
    return observed


def source_config(env, read):
    providers, feeds = provider_scope(env)
    location = required(env, "ADP_CONTINUOUS_SOURCE_CONFIG", re.compile(
        r"s3://adp-dev-insights-evidence/continuous/v1/[A-Za-z0-9/_=.\-]+\Z"))
    raw = read(("aws", "s3", "cp", location, "-", "--region", env["AWS_REGION"], "--no-progress"))
    if len(raw) > 65536:
        raise ValueError("Source setup exceeds its configured bound")
    config = json.loads(raw)
    bindings = config.get("feed_bindings", [])
    if (config.get("cell_id") != env["TF_VAR_insights_cell_id"]
            or config.get("source_revision") != env["ADP_SOURCE_REVISION"]
            or config.get("contract_digest") != env["ADP_CONTRACT_DIGEST"]
            or config.get("checks_source") != required(env, "ADP_CONTINUOUS_CHECKS_SOURCE",
                re.compile(r"s3://adp-dev-insights-evidence/continuous/v1/[A-Za-z0-9/_=.\-]+\Z"))
            or config.get("native_service_admission") is not True
            or not matches_provider_scope(config, providers)
            or not isinstance(bindings, list) or len(bindings) != len(feeds)
            or any(not isinstance(item, dict) for item in bindings)
            or {item.get("feed") for item in bindings} != feeds
            or any(not isinstance(item.get("connection_id"), str) or not item["connection_id"]
                   or not isinstance(item.get("definition_revision"), str)
                   or not SHA.fullmatch(item["definition_revision"]) for item in bindings)):
        raise ValueError("Collector cell and current source-definition bindings are incomplete")
    return config


def frontend_release(env, read, store=None):
    from deployment_evidence.store import EvidenceStore
    from src.orchestration.deployment_runtime_contract import ReleaseArtifact

    repository = required(env, "GITHUB_REPOSITORY", re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z"))
    run_id = required(env, "ADP_CONTINUOUS_FRONTEND_RUN_ID", re.compile(r"[1-9][0-9]*\Z"))
    attempt = required(env, "ADP_CONTINUOUS_FRONTEND_RUN_ATTEMPT", re.compile(r"[1-9][0-9]*\Z"))
    revision = required(env, "ADP_CONTINUOUS_FRONTEND_REVISION", SHA)
    document = (store or EvidenceStore()).read(
        account=env["ADP_ACCOUNT_ID"], environment="dev", region=env["AWS_REGION"],
        repository=repository, repository_id=int(required(env, "GITHUB_REPOSITORY_ID", re.compile(r"[1-9][0-9]*\Z"))),
        run_id=int(run_id), attempt=int(attempt), kind="release", name="gateway-frontend",
        workflow_path=".github/workflows/gateway-frontend-deploy.yml",
        workflow_revision=required(env, "ADP_CONTINUOUS_FRONTEND_DEFINITION_REVISION", SHA))
    if document is None:
        raise ValueError("Frontend release receipt is missing")
    receipt = ReleaseArtifact.model_validate_json(document[0])
    if (receipt.component != "gateway-frontend" or receipt.source_revision != revision
            or receipt.run_id != int(run_id) or receipt.run_attempt != int(attempt)
            or receipt.repository_id != int(required(env, "GITHUB_REPOSITORY_ID", re.compile(r"[1-9][0-9]*\Z")))
            or receipt.workflow_path != ".github/workflows/gateway-frontend-deploy.yml"
            or receipt.workflow_revision != env["ADP_CONTINUOUS_FRONTEND_DEFINITION_REVISION"]
            or receipt.account_id != env["ADP_ACCOUNT_ID"] or receipt.region != env["AWS_REGION"]):
        raise ValueError("Frontend release identity differs from the selected target")
    domain = read(("aws", "ssm", "get-parameter", "--name", "/adp/dev/gateway/cloudfront-domain",
                   "--region", env["AWS_REGION"], "--query", "Parameter.Value", "--output", "text")).decode().strip()
    if not re.fullmatch(r"[a-zA-Z0-9.-]+\Z", domain) or not domain:
        raise ValueError("Frontend serving address unavailable")
    served = read(("curl", "-fsS", "--max-time", "20", "https://" + domain + "/settings/agent-models"))
    if hashlib.sha256(served).hexdigest() != receipt.assets["index.html"]:
        raise ValueError("Frontend served asset differs from its release receipt")
    return {"source_revision": revision, "index_sha256": receipt.assets["index.html"]}


def preflight(env, read=read_command, *, after_apply=False):
    if env.get("ADP_STAGE") != "continuous" or env.get("ADP_ENVIRONMENT") != "dev" or env.get("ADP_MODE") != "apply":
        raise ValueError("Continuous release requires the accepted dev/apply target")
    account = required(env, "ADP_ACCOUNT_ID", re.compile(r"[0-9]{12}\Z"))
    region = required(env, "AWS_REGION", re.compile(r"[a-z]{2}-[a-z-]+-[0-9]+\Z"))
    required(env, "ADP_SOURCE_REVISION", SHA)
    required(env, "ADP_WORKFLOW_REVISION", SHA)
    required(env, "ADP_CONTRACT_DIGEST", DIGEST)
    cell = required(env, "TF_VAR_insights_cell_id", CELL)
    authority = re.compile(r"https://[a-z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9_-]+)*\Z")
    required(env, "TF_VAR_insights_service_gateway_url", authority)
    required(env, "TF_VAR_insights_export_gateway_url", authority)
    if env.get("TF_VAR_enable_worker_repository") != "true":
        raise ValueError("Worker repository has not been admitted")
    if json_command(read, "aws", "sts", "get-caller-identity", "--output", "json")["Account"] != account:
        raise ValueError("Selected deployment account differs from workload target")
    source = source_config(env, read)
    emitter = image_binding(env, read, "ADP_CONTINUOUS_EMITTER_IMAGE",
                            required(env, "ADP_CONTINUOUS_EMITTER_REVISION", SHA), "adp-dev-insights-emitter")
    worker = image_binding(env, read, "ADP_CONTINUOUS_WORKER_IMAGE",
                           required(env, "ADP_CONTINUOUS_WORKER_REVISION", SHA), "adp-dev-insights-worker")
    collector = image_binding(env, read, "ADP_CONTINUOUS_COLLECTOR_IMAGE",
                              required(env, "ADP_CONTINUOUS_COLLECTOR_REVISION", SHA), "adp-dev-insights-collector")
    kubeconfig = required(env, "KUBECONFIG")
    observed_workload(read, kubeconfig, "adp-insights", "insights-emitter", emitter)
    observed_workload(read, kubeconfig, "adp-insights", "insights-worker", worker, allow_previous=not after_apply)
    observed_workload(read, kubeconfig, "adp-insights-devlake-" + cell, "devlake-" + cell + "-worker", collector)
    workload = required(env, "ADP_CONTINUOUS_GATEWAY_WORKLOAD", WORKLOAD)
    namespace, deployment = workload.split("/", 1)
    gateway_revision = required(env, "ADP_CONTINUOUS_GATEWAY_REVISION", SHA)
    gateway = required(env, "ADP_CONTINUOUS_GATEWAY_IMAGE", re.compile(
        rf"{account}\.dkr\.ecr\.{region}\.amazonaws\.com/adp-gateway@sha256:[a-f0-9]{{64}}\Z"))
    digest = gateway.rsplit("@", 1)[1]
    details = json_command(read, "aws", "ecr", "describe-images", "--region", region,
                           "--repository-name", "adp-gateway", "--image-ids", "imageDigest=" + digest,
                           "--output", "json")["imageDetails"]
    if len(details) != 1 or details[0]["imageDigest"] != digest or gateway_revision not in details[0].get("imageTags", []):
        raise ValueError("Gateway deployed image lacks its reviewed source tag")
    observed_workload(read, kubeconfig, namespace, deployment, gateway)
    frontend = frontend_release(env, read)
    return {"cell_id": cell, "images": {"emitter": emitter, "worker": worker, "collector": collector},
            "providers": provider_scope(env)[0],
            "source_revision": env["ADP_SOURCE_REVISION"], "definition_revision": env["ADP_WORKFLOW_REVISION"],
            "deployed_components": {"gateway": {"source_revision": gateway_revision, "image": gateway},
                                    "frontend": frontend}}


def verify(env, read=read_command):
    binding = preflight(env, read, after_apply=True)
    providers, feeds = provider_scope(env)
    observed = json_command(read, "kubectl", "--kubeconfig", required(env, "KUBECONFIG"), "-n", "adp-insights",
                            "get", "cronjob", "insights-continuous", "-o", "json")
    template = observed["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    containers = template["containers"]
    environment = {item["name"]: item["value"] for item in containers[0]["env"]} if len(containers) == 1 else {}
    if (observed["metadata"]["name"] != "insights-continuous" or observed["metadata"]["namespace"] != "adp-insights"
            or observed["spec"]["schedule"] != "* * * * *" or observed["spec"].get("suspend") is True
            or template["serviceAccountName"] != "insights-worker-reader"
            or len(containers) != 1 or containers[0]["image"] != binding["images"]["worker"]
            or containers[0]["command"] != ["python", "/app/controller.py"]
            or environment.get("INSIGHTS_CELL_ID") != binding["cell_id"]
            or environment.get("INSIGHTS_SOURCE_REFRESH_ENABLED") != "true"
            or environment.get("INSIGHTS_NATIVE_REFRESH_ENABLED") != "true"
            or environment.get("INSIGHTS_SERVICE_GATEWAY_URL") != env["TF_VAR_insights_service_gateway_url"]
            or environment.get("INSIGHTS_EXPORT_GATEWAY_URL") != env["TF_VAR_insights_export_gateway_url"]
            or environment.get("INSIGHTS_NATIVE_ADMISSION_URL") != "https://insights.invalid"):
        raise ValueError("Continuous controller differs from the admitted workload")
    location = required(env, "ADP_CONTINUOUS_CHECKS_SOURCE", re.compile(
        r"s3://adp-dev-insights-evidence/continuous/v1/[A-Za-z0-9/_=.\-]+\Z"))
    raw = read(("aws", "s3", "cp", location, "-", "--region", env["AWS_REGION"], "--no-progress"))
    if len(raw) > 65536:
        raise ValueError("Qualification observations exceed their configured bound")
    checks = json.loads(raw)
    if (checks.get("cell_id") != binding["cell_id"] or checks.get("source_revision") != binding["source_revision"]
            or checks.get("definition_revision") != binding["definition_revision"]
            or checks.get("contract_digest") != env["ADP_CONTRACT_DIGEST"]
            or not matches_provider_scope(checks, providers)
            or checks.get("cleanup") != "passed"
            or not isinstance(checks.get("observations"), dict)
            or set(checks["observations"]) != set(CHECKS)
            or any(not isinstance(checks["observations"][name], dict)
                   or checks["observations"][name].get("state") != "passed"
                   or checks["observations"][name].get("evidence_verified") is not True
                   or not isinstance(checks["observations"][name].get("evidence"), str)
                   or not checks["observations"][name]["evidence"]
                   for name in CHECKS)
            or not isinstance(checks.get("feeds"), list)
            or len(checks["feeds"]) != len(feeds)
            or {item.get("id") for item in checks["feeds"] if isinstance(item, dict)} != feeds
            or any(not isinstance(item, dict) or item.get("outcome") != "passed"
                   or item.get("evidence_verified") is not True
                   or not isinstance(item.get("evidence_ref"), str) or not item["evidence_ref"]
                   for item in checks["feeds"])):
        raise ValueError("Independent continuous qualification observations are incomplete")
    return binding | {"observations": checks["observations"], "feeds": checks["feeds"], "checks_source": location}


def evidence_documents(env, result):
    from src.orchestration.delivery_contract import WorkflowDeliveryEvidence
    from src.orchestration.repository_evaluation_contract import Predicate, predicate_passes

    providers, feeds = provider_scope(env)
    if result.get("providers") != providers:
        raise ValueError("Continuous result differs from the accepted provider scope")
    source = result["source_revision"]
    run_id = int(required(env, "GITHUB_RUN_ID", re.compile(r"[1-9][0-9]*\Z")))
    attempt = int(required(env, "GITHUB_RUN_ATTEMPT", re.compile(r"[1-9][0-9]*\Z")))
    checks = [{"id": name, "outcome": "passed", "evidence_ref": result["observations"][name]["evidence"]}
              for name in CHECKS]
    delivery = {"schema_version": 2, "contract_digest": env["ADP_CONTRACT_DIGEST"],
                "correlation": required(env, "ADP_CORRELATION"),
                "repository_id": int(required(env, "GITHUB_REPOSITORY_ID", re.compile(r"[1-9][0-9]*\Z"))),
                "run_id": run_id, "run_attempt": attempt,
                "workflow_path": ".github/workflows/insights-deploy.yml",
                "workflow_revision": result["definition_revision"],
                "source_revision": source, "actual_revision": source,
                "account_id": env["ADP_ACCOUNT_ID"], "region": env["AWS_REGION"],
                "resource_kind": "eks-namespace", "resource_id": "adp-dev-eks-cluster/adp-insights",
                "component": "insights", "checks": checks, "cleanup": "passed",
                "produced_at": datetime.now(UTC).isoformat()}
    WorkflowDeliveryEvidence.model_validate(delivery)
    summary = {"outcome": "passed", "evidence_verified": True, "source_revision": source,
               "providers": providers,
               "definition_revision": result["definition_revision"], "gateway_revision": source,
               "run_id": str(run_id), "run_attempt": str(attempt),
               "checks": [{"id": item["id"], "outcome": item["outcome"], "evidence_verified": True}
                          for item in checks],
               "feeds": [{key: row[key] for key in ("id", "outcome", "evidence_verified")}
                         for row in result["feeds"]], "deployed_components": result["deployed_components"]}
    for pointer, expected in (("/checks", list(CHECKS)), ("/feeds", sorted(feeds))):
        predicate = Predicate(criterion_id="continuous-release", pointer=pointer, operation="records",
                              expected=expected, id_field="id",
                              required_fields={"outcome": ["passed"], "evidence_verified": [True]})
        if not predicate_passes(predicate, summary):
            raise ValueError("Native continuous qualification predicate failed")
    return delivery, summary


def main():
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("preflight", "verify"):
            raise ValueError("Continuous runner requires a supported stage")
        if sys.argv[1] == "preflight":
            preflight(os.environ)
        else:
            delivery, summary = evidence_documents(os.environ, verify(os.environ))
            root = Path(os.environ["RUNNER_TEMP"])
            for directory, name, document in (("insights-continuous-delivery", "delivery.json", delivery),
                                              ("insights-continuous", "summary.json", summary)):
                destination = root / directory
                destination.mkdir(parents=True, exist_ok=True)
                (destination / name).write_text(json.dumps(document, sort_keys=True) + "\n")
    except Exception as error:
        message = str(error)
        if not (isinstance(error, ValueError) and message.startswith("Missing or invalid protected release input: ")
                and re.fullmatch(r"Missing or invalid protected release input: [A-Z_]+", message)):
            message = "required private readback unavailable or incomplete"
        print("Continuous release blocked: " + message, file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
