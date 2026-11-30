"""Real gateway storage/lifecycle -> TaskHost -> official SDK, fixture inference.

Run separately from worker tests: their Python packages both use the name tests.
Default scenarios use fixture inference and providers. Explicit live scenarios
may call the model gateway and GitHub. DynamoDB and S3 always use Moto.
"""

# ruff: noqa: E402, F811
import asyncio
import hashlib
import base64
import importlib.util
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from planning_fixture import planning_output

os.environ.setdefault("BG_TOKEN_SECRET_KEY", "codex-seam-fixture-only-not-a-live-secret")
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "modules/agent-factory/agent-worker-image"))
sys.path.insert(0, str(ROOT / "modules/gateway"))
from lib.run_identity import CONTROL_ENDPOINT_ENV
from lib.task_dispatch import parse_task_envelope
from lib.task_host import TaskHost
from lib.task_run_client import TaskRunClient
from src.agentauth import task_model
from src.agentauth.bootstrap import envelope_digest
from src.agentauth.task_admission import TaskAdmission
from src.agentauth.task_responses_contract import TASK_RESPONSES_REQUEST_SHAPE, TaskResponsesResult
from src.agentauth.task_runtime import TaskRuntime
from src.agentauth.task_runtime_routes import ModelBody
from src.agentauth.task_turns import TaskTurnStore
from src.budget.reservations import ReservationTarget
from src.tasks.dynamo_read_store import DynamoTaskReadStore
from src.tasks.task_commands import TaskCommands

from tests.agentauth.test_task_model import Price
from tests.agentauth.test_task_runtime import runtime as credential_runtime  # noqa: F401
from tests.tasks import test_store as storage
from tests.tasks.test_store import client  # noqa: F401
from tests.tasks.test_store import concurrent_store as store  # noqa: F401

spec = importlib.util.spec_from_file_location(
    "worker_fixture", ROOT / "modules/agent-factory/agent-worker-image/tests/test_task_host.py"
)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


@pytest.fixture(autouse=True)
def sdk_otel_collector(request, monkeypatch):
    if getattr(request.node, "callspec", None) is None or request.node.callspec.params.get("scenario") not in {"success_otel", "tools_developer_otel"}:
        yield
        return
    developer = request.node.callspec.params["scenario"] == "tools_developer_otel"
    if developer and not os.environ.get("ADP_CODEX_DETACHED_IMAGE"):
        pytest.skip("requires explicit immutable Docker validation image")
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    documents = []
    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Transfer-Encoding") == "chunked":
                chunks = []
                while True:
                    size = int(self.rfile.readline().strip(), 16)
                    if not size:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    assert self.rfile.read(2) == b"\r\n"
                raw = b"".join(chunks)
            else:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
            documents.append((self.path, json.loads(raw)))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ADP_CODEX_OTEL_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
    try:
        yield
        spans = [span for path, doc in documents if path == "/v1/traces"
            for resource in doc["resourceSpans"] for scope in resource["scopeSpans"] for span in scope["spans"]]
        run = next(span for span in spans if span["name"] == "adp.codex.run")
        turns = [span for span in spans if span["name"] == "adp.codex.turn"]
        assert turns and all(span["traceId"] == run["traceId"] for span in turns)
        assert any(path == "/v1/metrics" for path, _ in documents)
        required = {"adp.codex.model", "adp.codex.tool", "adp.codex.completion"} if developer else {"adp.codex.model"}
        assert required <= {span["name"] for span in spans}
        records = [record for path, doc in documents if path == "/v1/logs"
            for resource in doc["resourceLogs"] for scope in resource["scopeLogs"] for record in scope["logRecords"]]
        assert records and all(record["traceId"] == run["traceId"] and record["spanId"] for record in records)
        serialized = json.dumps(documents).lower()
        assert all(secret not in serialized for secret in ("run-secret", "source.txt", "authorization", "access_token"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "success_otel",
        "repair",
        "steer",
        "cancel",
        "unknown",
        "tools",
        "tools_repair",
        "tools_docker",
        "tools_workspace",
        "tools_edit_validate",
        "tools_edit_validate_publish",
        "tools_developer",
        "tools_developer_moved",
        "tools_developer_otel",
        "tools_developer_many_turns",
        "tools_developer_board",
        "tools_developer_board_milestones",
        "tools_developer_board_legacy",
        "tools_developer_docker_missing",
        "tools_developer_live",
        "tools_developer_live_retry",
        "tools_developer_live_github",
        "tools_developer_live_github_repair",
    ],
)
def test_real_gateway_worker_sdk_completion(client, store, tmp_path, monkeypatch, request, scenario, caplog):
    clock_offset = timedelta()

    def now():
        return datetime.now(UTC) + clock_offset

    store._clock = now
    missing_milestones = scenario == "tools_developer_board_milestones"
    board_mode = scenario in {"tools_developer_board", "tools_developer_board_legacy"} or missing_milestones
    missing_docker = scenario == "tools_developer_docker_missing"
    http_mode = board_mode or missing_docker
    many_turns = scenario == "tools_developer_many_turns"
    live_repair = scenario == "tools_developer_live_github_repair"
    live_github = scenario == "tools_developer_live_github" or live_repair
    retry_story = scenario == "tools_developer_live_retry" or live_github
    actual_live = scenario in {"tools_developer_live", "tools_developer_live_retry"} or live_github
    if actual_live and not os.environ.get("ADP_CODEX_LIVE_CONFIG_SOURCE"):
        pytest.skip("requires explicit isolated live gateway qualification")
    if actual_live:
        monkeypatch.syspath_prepend(str(Path(__file__).parent))
    github = None
    if live_github:
        if not os.environ.get("ADP_CODEX_LIVE_GITHUB_BINDING"):
            pytest.skip("requires explicit repository and operator credential for real GitHub publication")
        from live_github import LiveGitHub
        github = LiveGitHub(monkeypatch)
    live_metrics = []
    live_messages = []
    runtime_source = None
    if actual_live:
        difference = subprocess.check_output(["git", "diff", "HEAD", "--binary"], cwd=ROOT)
        runtime_source = {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
            "diff_sha256": hashlib.sha256(difference).hexdigest()}
    actual_developer = scenario.startswith("tools_developer")
    persona = "agent-task-gpt-developer" if actual_developer else "agent-task-gpt-intent-refinement"
    golden = json.loads(
        (
            ROOT / "docs/task-api/contracts/v1/fixtures/valid/bootstrap-codex-response.json"
        ).read_text()
    )
    # The schema-only golden uses an illustrative revision; runtime admission
    # must carry the actual inline profile, just like tool/board profiles below.
    golden["model_binding"]["request_shape_version"] = TASK_RESPONSES_REQUEST_SHAPE
    tool_mode = scenario.startswith("tools")
    actual_validation = scenario == "tools_docker"
    actual_publication = scenario == "tools_edit_validate_publish" or actual_developer
    actual_workflow = scenario in {"tools_edit_validate", "tools_edit_validate_publish"} or actual_developer
    actual_workspace = scenario == "tools_workspace" or actual_workflow
    workflow_calls = 39 if missing_milestones else 37 if board_mode else 12 if many_turns else 5 if actual_publication else 4
    workflow = {}
    image = os.environ.get("ADP_CODEX_RETRY_IMAGE" if retry_story else "ADP_CODEX_DETACHED_IMAGE" if actual_developer else "ADP_CODEX_VALIDATION_IMAGE")
    docker_failures = []
    if missing_docker:
        from lib.codex_validation import DockerValidationExecutor

        # This negative case fails before image lookup or container creation.
        image = image or "sha256:" + "0" * 64
        execute_validation = DockerValidationExecutor.run
        def missing_executable(self, **kwargs):
            self.docker = str(tmp_path / "missing-docker")
            try:
                return execute_validation(self, **kwargs)
            except FileNotFoundError as error:
                docker_failures.append(error.filename)
                raise
        monkeypatch.setattr(DockerValidationExecutor, "run", missing_executable)
    if (actual_validation or actual_workflow) and not image:
        pytest.skip("requires an explicitly provisioned immutable Docker image")
    tool_arguments = {}
    if actual_validation:
        repository = tmp_path / "validation-repository"
        repository.mkdir()

        def git(*args):
            return subprocess.check_output(
                [
                    "/usr/bin/git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@localhost",
                    *args,
                ],
                cwd=repository,
                text=True,
            ).strip()

        git("init", "-q")
        (repository / "test.sh").write_text('test "$(cat value.txt)" = expected\n')
        (repository / "value.txt").write_text("expected\n")
        git("add", "test.sh", "value.txt")
        git("commit", "-qm", "Task validation fixture")
        validation_head = git("rev-parse", "HEAD")
        tool_arguments = {"check": "acceptance", "commit": validation_head}
        validation_binding = tmp_path / "validation-binding.json"
        monkeypatch.setenv("ADP_CODEX_VALIDATION_BINDING_FILE", str(validation_binding))
        monkeypatch.setenv(
            "ADP_TASK_TOOL_ROUTES",
            json.dumps({"validation.run": "local:lib.codex_validation_tool.create"}),
        )
    from src.agentauth.task_tool_policy import codex_tool_name
    from src.agentauth.task_model_binding import TASK_RESPONSES_TOOLS_REQUEST_SHAPE
    import rfc8785

    tool = {
        "permission": "validation.run",
        "capability": "tests.run",
        "definition": {
            "type": "function",
            "name": codex_tool_name("validation.run"),
            "description": "Validate the bound fixture workspace.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            "strict": False,
        },
    }
    if actual_validation:
        tool["definition"]["parameters"] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {"check": {"type": "string"}, "commit": {"type": "string"}},
            "required": ["check", "commit"],
        }
    if actual_workspace:
        tool.update(permission="repository.read", capability="repository.read")
        tool["definition"].update(
            name=codex_tool_name("repository.read"),
            description="Read a file in the authorized repository.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        )
        tool_arguments = {"path": "source.txt"}
    tools = [tool]
    if actual_workflow:
        for permission, capability, properties in [
            (
                "repository.write",
                "repository.write",
                {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "expected_sha256": {"type": ["string", "null"]},
                },
            ),
            ("repository.commit", "repository.write", {"message": {"type": "string"}}),
            (
                "validation.run",
                "tests.run",
                {"check": {"type": "string"}, "commit": {"type": "string"}},
            ),
        ]:
            tools.append(
                {
                    "permission": permission,
                    "capability": capability,
                    "definition": {
                        "type": "function",
                        "name": codex_tool_name(permission),
                        "description": "Run the admitted " + permission + " operation.",
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": list(properties),
                            "additionalProperties": False,
                        },
                        "strict": False,
                    },
                }
            )
    if actual_publication:
        tools.append({"permission": "change.create", "capability": "change.create", "definition": {
            "type": "function", "name": codex_tool_name("change.create"), "description": "Publish validated change.",
            "parameters": {"type": "object", "properties": {key: {"type": "string"} for key in ("commit", "title", "body")},
                           "required": ["commit", "title", "body"], "additionalProperties": False}, "strict": False}})
    if live_repair:
        tools.append({"permission": "repository.state", "capability": "repository.read", "definition": {
            "type": "function", "name": codex_tool_name("repository.state"), "description": "Read the current clean workspace commit and tree.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}, "strict": False}})
    if tool_mode:
        definition = json.loads(golden["harness"]["snapshot"]["definition"])
        definition["optionalCapabilities"] = sorted({entry["capability"] for entry in tools})
        if actual_developer:
            definition = json.loads((ROOT / "modules/agent-factory/codex-harness/personas/developer.json").read_text())
            golden["harness"]["snapshot"]["instructions"] = definition["instructions"]
        raw = rfc8785.dumps(definition).decode()
        golden["harness"]["snapshot"].update(
            definition=raw, digest=hashlib.sha256(raw.encode()).hexdigest()
        )
        from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE
        golden["model_binding"]["request_shape_version"] = TASK_MODEL_INPUT_REQUEST_SHAPE if board_mode else TASK_RESPONSES_TOOLS_REQUEST_SHAPE
        monkeypatch.setenv(
            "ADP_TASK_PERSONA_TOOLS",
            json.dumps({persona: [entry["permission"] for entry in tools]}),
        )
    catalogue = tmp_path / "catalogue.json"
    catalogue.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "snapshots": [golden["harness"]["snapshot"]],
                **({"tools": tools} if tool_mode else {}),
            }
        )
    )
    if board_mode:
        from src.tasks.board_tools import runtime_tools
        tools.extend(runtime_tools())
    monkeypatch.setenv("ADP_CODEX_PERSONA_CATALOG_FILE", str(catalogue))
    monkeypatch.setenv("ADP_CODEX_TASK_PERSONAS", persona)
    client.update_item(
        TableName=storage.AUTHORITY_TABLE,
        Key={"pk": {"S": "TENANT#tenant-a"}, "sk": {"S": "TASK_POLICY#svc-principal-1"}},
        UpdateExpression="SET personas = :p",
        ExpressionAttributeValues={":p": {"SS": [persona]}},
    )
    binding = golden["model_binding"]
    if actual_live:
        binding["model_id"] = os.environ["ADP_CODEX_LIVE_MODEL"]
    policy = {
        "status": "active",
        "allowed_personas": [persona],
        "task_scopes": ["submit"],
        "version": 1,
        "model_policy_version": "1",
        "limits": {
            "max_duration_minutes": 5,
            "max_turns": 8 if actual_workflow else 4,
            "max_output_tokens_per_turn": 4096,
            "max_usd_per_task": 1,
        },
    }
    if many_turns or actual_live:
        policy["limits"]["codex_max_turns"] = 20
    if board_mode:
        policy["limits"].update(max_turns=100, codex_max_turns=100)
    if actual_workspace:
        policy["repositories"] = {
            "application": {
                "provider": "github",
                "connection_id": "installation:123",
                "repository_id": "456",
                "repository": "org/repo",
                "base_branch": "main",
            }
        }
    if github:
        policy["repositories"]["application"].update({key: value for key, value in github.binding.items() if key != "source_revision"})
    if actual_workflow:
        policy["repositories"]["application"]["validation_checks"] = [
            {
                "name": "acceptance",
                "image": image,
                "argv": ["/opt/adp-checks/acceptance"] if actual_developer else ["/bin/sh", "test.sh"],
                "max_output_bytes": 8192,
            }
        ]
    if actual_developer:
        criterion = (
            "Implement CommonJS retryDelay(options) in retry-delay.js. attempt must be a nonnegative integer; "
            "baseMs and maxMs must be finite nonnegative numbers, defaulting to 100 and 30000. "
            "Reject invalid attempt/baseMs/maxMs with RangeError. attempt=0 returns 0 without sampling. "
            "For positive attempts call options.random (default Math.random) exactly once; require a finite numeric sample in [0,1), "
            "otherwise throw RangeError. Return floor(sample * min(maxMs, baseMs * 2**(attempt-1))), "
            "including finite correct results for huge attempts and zero base/cap. Do not mutate options."
        ) if retry_story else "source.txt contains exactly expected followed by a newline."
        policy["repositories"]["application"]["acceptance_checks"] = {
            hashlib.sha256(("0\0" + criterion).encode()).hexdigest(): "acceptance"}
    if tool_mode:
        policy["allowed_tools"] = [entry["permission"] for entry in tools]
        monkeypatch.setattr(
            "src.agentauth.task_service_policy.TaskServicePolicyStore.get",
            lambda self, **kwargs: policy,
        )
    admission_budget = SimpleNamespace(
        reserve_admission=AsyncMock(
            return_value={"status": "reserved", "reservation_id": "fixture-admission"}
        ),
        settle_admission=AsyncMock(),
    )
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="codex-fixture-artifacts")
    reads = DynamoTaskReadStore(store, s3_client=s3, artifact_bucket="codex-fixture-artifacts")
    task_inputs = {"repository_binding": "application"} if actual_workspace else {}
    task_artifacts = []
    board_evidence = []
    if board_mode:
        from src.tasks.events import format_timestamp
        from src.tasks.read_store import ArtifactRecord
        # Seven independently addressable finding records, 139 KiB in total.
        # The fixture rereads each selection during compatibility review so the
        # genuine SDK history also crosses its former 256 KiB envelope ceiling.
        board_evidence = [(f"finding-{index}:" + "e" * 19850) for index in range(7)]
        bundle = rfc8785.dumps({"patches": board_evidence})
        bundle_id = "art_" + str(uuid.uuid4())
        bundle_digest = hashlib.sha256(bundle).hexdigest()
        board_definition = {
            "schema_version": "1.0", "kind": "task_board", "title": "Seven finding fixture",
            "acceptance_criteria": [criterion],
            "items": [{"id": f"finding-{index}", "title": f"Finding {index}", "description": "Review supplied evidence and repair the shared source.",
                "dependencies": [], "input_refs": [{"artifact_id": bundle_id, "content_sha256": bundle_digest, "pointer": f"/patches/{index}"}],
                "acceptance_criteria": [criterion]} for index in range(7)],
        }
        board_bytes = rfc8785.dumps(board_definition)
        board_id = "art_" + str(uuid.uuid4())
        for identifier, content in [(bundle_id, bundle), (board_id, board_bytes)]:
            reads.put_artifact(record=ArtifactRecord(artifact_id=identifier, version=1, tenant_id="tenant-a", owner_principal_id="svc-principal-1",
                content_type="application/json", content_sha256=hashlib.sha256(content).hexdigest(), content_length=len(content),
                created_at=format_timestamp(now()), expires_at=format_timestamp(now() + timedelta(hours=24))), content=content)
            task_artifacts.append(identifier)
        task_inputs["task_board"] = {"artifact_id": board_id, "version": 1, "content_sha256": hashlib.sha256(board_bytes).hexdigest()}
    # This isolated lifecycle fixture represents a ready runtime. Open its new
    # Task intake explicitly; production admission remains closed by default.
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    admission = TaskAdmission(
        store,
        policies=SimpleNamespace(get=lambda **kw: policy),
        budget=admission_budget,
        model_resolver=AsyncMock(return_value=binding),
        artifacts=reads,
        clock=now,
    )
    receipt = asyncio.run(
        admission.admit(
            caller=SimpleNamespace(
                tenant_id="tenant-a", principal_id="svc-principal-1", require=lambda scope: None
            ),
            submit={
                "persona": persona,
                "instructions": (criterion + (" Before editing, read repository.state and run the named acceptance check on its localHead to establish the known-broken baseline. Then repair the module and validate the final commit; do not stop at the expected baseline failure." if live_repair else "") + " Read the existing retry-delay.js, implement only this module, commit, run the named acceptance check, and create a ready PR after it passes.") if retry_story else (
                    "Fix source.txt so it contains exactly expected followed by a newline. Read the file before editing, "
                    "commit the change, run the named acceptance validation check on that commit, then create a ready PR. "
                    "Use the tool receipts to cite the final result. The check is supplied by the trusted host. "
                    "Do not alter other files."
                ) if actual_developer else "Inspect the supplied task; report missing implementation evidence.",
                "acceptance_criteria": [criterion] if actual_developer else ["State evidence limitations."],
                **({"inputs": task_inputs} if task_inputs else {}),
                **({"artifact_ids": task_artifacts} if task_artifacts else {}),
            },
            idempotency_key="sdk-gateway-fixture",
            db=None,
        )
    )
    work = store.resolve_work(store.read_task(receipt["task_id"])["dispatch_id"])
    envelope = work["envelope"]
    assignment = parse_task_envelope(envelope)
    pod = SimpleNamespace(uid=str(uuid.uuid4()), namespace="adp-agents", name="fixture-pod")
    runtime = TaskRuntime(
        store,
        env={"AGENT_RUN_CREDENTIAL_KEY": "fixture-key-012345678901234567890123456789"},
        clock=now,
    )
    delivery = SimpleNamespace(
        require_assignment=lambda *args: None, read=lambda uid: {"body": json.dumps(envelope)}
    )
    from src.tasks.store import _serialize
    client.put_item(TableName=store.authority_table_name, Item=_serialize({
        "pk": f"PODTASK#{pod.uid}", "sk": "DELIVERY", **delivery.read(pod.uid),
    }))
    events = []
    validated_receipts = []
    budget = SimpleNamespace(
        _target=lambda **kw: ReservationTarget(
            org_id="fixture",
            entity_type="run",
            entity_id="task",
            period_type="lifetime",
            period_start="now",
            headroom_usd=Decimal("1"),
        ),
        _initialize=AsyncMock(),
        verify_settlement=AsyncMock(),
    )
    enforcement = SimpleNamespace(
        prepare_enforcement_context=AsyncMock(return_value=None),
        check_budget_hierarchy=AsyncMock(return_value=SimpleNamespace(allowed=True)),
        reconcile_reservation=AsyncMock(),
    )
    model_requests = []
    report = {
        "summary": "Implementation evidence is unavailable.",
        "findings": [
            {
                "statement": "The request asks for evidence limitations.",
                "evidence_refs": ["instructions"],
            }
        ],
        "uncertainties": ["No implementation or test output was supplied."],
        "recommendations": ["Provide implementation evidence."],
        "evidence_refs": [{"ref": "instructions", "source": "instructions"}],
    }

    def board_operation(index):
        if missing_milestones:
            if index == 2:
                assert events.count("tool-effect") == 1
                return "repository.write", {"path": "source.txt", "content": "expected\n",
                    "expected_sha256": hashlib.sha256(b"Task SDK workspace fixture source").hexdigest()}
            if index == 35:
                assert not validated_receipts
                return "validation.run", {"check": "acceptance", "commit": workflow["commit"]}
            # A new model turn observes the actual corrective tool result before
            # reporting the missing milestone through the real board route.
            if index in {3, 36}:
                output = next(item for item in reversed(model_requests[-1]["input"]) if item.get("type") == "function_call_output")
                correction = json.loads(output["output"][-1]["text"])["result"]
                assert correction["code"] == "task_board_update_required" and correction["operation_started"] is False
                assert correction["required_status"] == ("in_progress" if index == 3 else "validating")
            index -= (2 if index > 35 else 1 if index > 2 else 0)
        def updates(revision, status, evidence=None):
            return {"expected_revision": revision, "updates": [{"item_id": f"finding-{item}", "status": status,
                "activity": "Reviewing finding evidence" if status == "in_progress" else "Running independent acceptance" if status == "validating" else "Validated final commit",
                "evidence_refs": evidence or []} for item in range(7)]}
        if index == 1:
            return "task_board.read", {"offset": 0, "limit": 32}
        if index == 2:
            return "task_board.update", updates(1, "in_progress")
        if index <= 30:
            selection = (index - 3) % 14
            return "task_artifacts.read", {"artifact_id": bundle_id, "content_sha256": bundle_digest,
                "pointer": f"/patches/{selection // 2}", "offset": 0 if selection % 2 == 0 else 12288, "limit": 12288}
        if index == 31:
            return "repository.read", {"path": "source.txt"}
        if index == 32:
            return "repository.write", {"path": "source.txt", "content": "expected\n", "expected_sha256": hashlib.sha256(b"Task SDK workspace fixture source").hexdigest()}
        if index == 33:
            return "repository.commit", {"message": "Repair findings"}
        if index == 34:
            return "task_board.update", updates(2, "validating")
        if index == 35:
            return "validation.run", {"check": "acceptance", "commit": workflow["commit"]}
        if index == 36:
            return "task_board.update", updates(3, "done", [workflow["validation_artifact"]])
        return "change.create", {"commit": workflow["commit"], "title": "Repair findings", "body": "All seven findings were reviewed and independent acceptance passed."}

    async def provider(_db, **kwargs):
        model_requests.append(kwargs["request"])
        if scenario == "unknown":
            raise TimeoutError("fixture unknown provider outcome")
        if len(model_requests) == 1 and scenario in {"steer", "cancel"}:
            commands.admit(
                task_id=assignment.task_id,
                command_id=str(uuid.uuid4()),
                kind="input" if scenario == "steer" else "cancel",
                payload={"text": "Also inspect the retry configuration."}
                if scenario == "steer"
                else {},
                principal="svc-principal-1",
                tenant="tenant-a",
                expires_at=now() + timedelta(minutes=5),
            )
        if actual_live:
            from live_gateway import invoke_live_gateway
            try:
                document, measurement = await invoke_live_gateway(kwargs["request"], model=binding["model_id"])
            except Exception as error:
                events.append("live-inference-refused:" + type(error).__name__ + (":" + str(error) if isinstance(error, RuntimeError) else ""))
                raise
            live_metrics.append(measurement)
            live_messages.extend(part["text"] for item in document.get("output", []) if item.get("type") == "message"
                for part in item.get("content", []) if part.get("type") == "output_text")
            from src.agentauth.task_responses_tools_contract import TaskToolsResponsesResult
            try:
                from src.agentauth.task_responses_contract import normalize_provider_result
                result = TaskToolsResponsesResult.model_validate(normalize_provider_result(document)).model_dump(exclude_none=True)
            except Exception as error:
                events.append("live-contract-error:" + json.dumps(error.errors(include_input=False, include_context=False)))
                raise
            return {"content": [], "stop_reason": "completed", "responses_response": result, "usage": result["usage"],
                    "price": Price(), "provider_request_id": measurement["provider_request_id"]}
        if actual_developer:
            for item in kwargs["request"]["input"]:
                if item.get("type") == "function_call_output":
                    output = item["output"]
                    content = output[-1]["text"] if isinstance(output, list) else output
                    artifact_id = json.loads(content).get("artifact", {}).get("artifact_id")
                    if artifact_id:
                        report["findings"] = [{"statement": "The host returned an execution artifact.", "evidence_refs": [artifact_id]}]
                        report["evidence_refs"] = [{"ref": artifact_id, "source": "artifact", "artifact_id": artifact_id}]
        text = (
            "invalid first report"
            if (scenario == "repair" and len(model_requests) == 1)
            or (scenario == "tools_repair" and len(model_requests) == 2)
            else json.dumps(report if actual_developer else planning_output("intent-refinement"))
        )
        response = {
            "content": [],
            "stop_reason": "completed",
            "responses_response": {
                "id": "resp_fixture",
                "status": "completed",
                "output": [
                    {
                        "id": "msg_fixture",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "price": Price(),
            "provider_request_id": "provider-fixture",
        }
        selected_tool, selected_args = tool, tool_arguments
        if actual_workflow and len(model_requests) <= workflow_calls:
            selected_tool = tools[min(len(model_requests), 5) - 1]
            selected_args = [
                {"path": "source.txt"},
                {
                    "path": "source.txt",
                    "content": "expected\n",
                    "expected_sha256": hashlib.sha256(
                        b"Task SDK workspace fixture source"
                    ).hexdigest(),
                },
                {"message": "Repair fixture value"},
                {"check": "acceptance", "commit": workflow.get("commit", "")},
                {"commit": workflow.get("commit", ""), "title": "Repair source", "body": "Validation passed."},
            ][min(len(model_requests), 5) - 1]
            if many_turns and len(model_requests) > 5:
                selected_tool, selected_args = tools[0], {"path": "source.txt"}
        if board_mode and len(model_requests) <= workflow_calls:
            selected_permission, selected_args = board_operation(len(model_requests))
            selected_tool = next(entry for entry in tools if entry["permission"] == selected_permission)
        if tool_mode and (
            len(model_requests) == 1 or (actual_workflow and len(model_requests) <= workflow_calls)
        ):
            response["responses_response"]["output"] = [
                {
                    "type": "function_call",
                    "id": "item_tool_" + str(len(model_requests)),
                    "namespace": "mcp__adp",
                    "call_id": "fixture_call_" + str(len(model_requests))
                    if actual_workflow
                    else "fixture_call",
                    "name": selected_tool["definition"]["name"],
                    "arguments": json.dumps(selected_args),
                }
            ]
        from src.agentauth.task_responses_tools_contract import TaskToolsResponsesResult

        contract = TaskToolsResponsesResult if tool_mode else TaskResponsesResult
        response["responses_response"] = contract.model_validate(
            response["responses_response"]
        ).model_dump(exclude_none=True)
        return response

    monkeypatch.setattr(
        task_model,
        "quote_request",
        AsyncMock(return_value=SimpleNamespace(total_usd=Decimal("0.01"), maximum_cost_usd=Decimal("0.01"))),
    )
    monkeypatch.setattr(task_model, "confirm_quote_spendable", AsyncMock(return_value=None))
    if board_mode:
        monkeypatch.setattr("src.agentauth.task_model_input.require_context_capacity", lambda *_: None)
    model = task_model.TaskModel(
        store,
        db=object(),
        budget=budget,
        provider=provider,
        enforcement=enforcement,
        readiness=AsyncMock(
            return_value=(
                binding,
                SimpleNamespace(context=SimpleNamespace(_budget_enforcement_enabled=True)),
                SimpleNamespace(region="us-east-1", account_id="123456789012"),
            )
        ),
        usage_writer=AsyncMock(),
        event_writer=AsyncMock(),
        clock=now,
    )
    commands = TaskCommands(store)

    monkeypatch.setenv(CONTROL_ENDPOINT_ENV, "https://fixture.execute-api.us-east-1.amazonaws.com/internal/v1/agent")
    monkeypatch.setattr(
        "lib.task_run_client.read_workload_token", lambda: "fixture-projected-workload"
    )
    monkeypatch.setattr(
        "lib.task_run_client.workload_identity",
        lambda token=None: {"pod_uid": pod.uid, "namespace": pod.namespace},
    )

    class Gateway(TaskRunClient):
        finalize_body = None
        settlement_bodies = []

        def _post(self, action, body, *, run_bound, **kwargs):
            if http_mode:
                # Exercise the real signing, status/body checks and renewal in
                # the long SDK workflow, not only individual client unit tests.
                return super()._post(action, body, run_bound=run_bound, **kwargs)
            if run_bound:
                self._renew_for(action, body)
            # Substitute HTTP/IAM delivery only. Actual client bootstrap/renewal,
            # credential validation, gateway models and durable services run.
            try:
                return getattr(self, "gateway_" + action.replace("-", "_"))(
                    json.loads(json.dumps(body))
                )
            except Exception as error:
                events.append(f"fixture-gateway-error:{action}:{type(error).__name__}:{error}")
                raise

        def validation_service(self, body):
            if not hasattr(self, "qualification_validation_service"):
                from validation_service_fixture import ValidationServiceFixture
                self.qualification_validation_service = ValidationServiceFixture(self)
            return self.qualification_validation_service.call(body)

        def identity(self, require_attempt=True):
            return runtime.authenticate(
                credential=self._run_credential, pod=pod, require_attempt=require_attempt
            )

        def gateway_bootstrap(self, body):
            assert body["envelope_digest"] == envelope_digest(envelope)
            result = runtime.bootstrap(body=body, pod=pod, delivery=delivery)
            return result

        def gateway_attempt(self, body):
            runtime.register_attempt(identity=self.identity(False), body=body)
            if actual_validation:
                identity = self.identity()
                validation_binding.write_text(
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "attempt": {
                                "run": {
                                    key: getattr(identity, key)
                                    for key in ("task_id", "invocation_id", "generation")
                                },
                                "runtime_attempt_id": identity.runtime_attempt_id,
                            },
                            "repository_path": str(repository),
                            "checks": [
                                {
                                    "name": "acceptance",
                                    "image": image,
                                    "argv": ["/bin/sh", "test.sh"],
                                    "max_output_bytes": 8192,
                                }
                            ],
                        }
                    )
                )
            return {
                "schema_version": "1.0",
                "operation_status": "confirmed",
                "request_id": body["runtime_attempt_id"],
            }

        def gateway_control(self, body):
            return commands.control(self.identity())

        def gateway_turn(self, body):
            return TaskTurnStore(store, clock=now).commit(
                identity=self.identity(),
                request_id=body["request_id"],
                expected_transcript_version=body["expected_transcript_version"],
                allow_autonomous=body.get("allow_autonomous", False),
            )

        def gateway_model(self, body):
            parsed = ModelBody.model_validate(body)
            return asyncio.run(
                model.execute(
                    identity=self.identity(),
                    turn_id=parsed.turn_id,
                    request_digest=parsed.request_digest,
                    request=parsed.invocation(),
                    responses_request=True,
                    input_transport=parsed.model_input_transport.model_dump() if parsed.model_input_transport else None,
                )
            )

        def gateway_tool_operation(self, body):
            from src.agentauth import task_tool_routes as routes
            from src.agentauth.task_tool_receipts import TaskToolReceipts

            journal = TaskToolReceipts(
                store,
                authorize=lambda identity, permission: routes.authorize_tool(
                    store, SimpleNamespace(get=lambda **kwargs: policy), identity, permission
                ),
                catalogue={entry["permission"]: entry["definition"]["name"] for entry in tools},
                clock=now,
            )
            monkeypatch.setattr(
                routes,
                "authenticate_task_attempt",
                AsyncMock(side_effect=lambda request: self.identity()),
            )
            monkeypatch.setattr(routes, "tool_journal", lambda identity: journal)
            parsed = (
                routes.ToolClaimBody if body["action"] == "claim" else routes.ToolSettleBody
            ).model_validate(body)
            return asyncio.run(routes.tool_operation(parsed, SimpleNamespace()))

        def gateway_repository_source(self, body):
            import io
            import tarfile
            from src.agentauth.github_provider import ArchiveSlice
            from src.agentauth.task_source_staging import TaskSourceStaging
            from src.agentauth.task_tool_routes import authorize_tool

            identity = self.identity()
            staging = TaskSourceStaging(
                store,
                s3=s3,
                bucket=reads.bucket,
                authorize=lambda current, permission: authorize_tool(
                    store, SimpleNamespace(get=lambda **kw: policy), current, permission
                ),
            )
            if github and staging.read(identity) is None:
                async def authorize_live_source():
                    authorize_tool(store, SimpleNamespace(get=lambda **kw: policy), identity, "repository.read")
                archive = asyncio.run(github.source(policy["repositories"]["application"], authorize_live_source))
                staging.stage(identity, archive)
                events.append("source-staged")
            if staging.read(identity) is None:
                source = io.BytesIO()
                with tarfile.open(fileobj=source, mode="w:gz") as archive:
                    entry = tarfile.TarInfo("provider-root/" + ("retry-delay.js" if retry_story else "source.txt"))
                    content = (ROOT / "modules/agent-factory/codex-harness/test/fixtures/retry-story/retry-delay.js").read_bytes() if retry_story else b"Task SDK workspace fixture source"
                    entry.size = len(content)
                    archive.addfile(entry, io.BytesIO(content))
                    if actual_workflow:
                        check = b'test "$(cat source.txt)" = expected\n'
                        entry = tarfile.TarInfo("provider-root/test.sh")
                        entry.size = len(check)
                        archive.addfile(entry, io.BytesIO(check))
                content = source.getvalue()
                staging.stage(
                    identity,
                    ArchiveSlice(
                        commit_sha="b" * 40,
                        total_bytes=len(content),
                        digest=hashlib.sha256(content).hexdigest(),
                        content=content,
                    ),
                )
                events.append("source-staged")
            return staging.chunk(identity, index=body["index"])

        def gateway_repository_publication(self, body):
            from src.agentauth.task_publication_service import TaskPublicationService
            from src.agentauth.task_source_staging import TaskSourceStaging
            from src.agentauth.task_validation_evidence import TaskValidationEvidence
            from src.agentauth.task_tool_routes import authorize_tool
            def authorize(current, permission):
                return authorize_tool(store, SimpleNamespace(get=lambda **kwargs: policy), current, permission)
            async def publish(**kwargs):
                await kwargs["reauthorize"]()
                proposal = kwargs["manifest"]
                workflow["manifest"] = proposal
                events.append("publication-effect")
                if github:
                    return await github.publish(**kwargs)
                return {"schema_version": "1.0", "task_id": assignment.task_id, "provider": "github",
                        "repository_id": proposal["repository_id"], "source_revision": proposal["source_revision"],
                        "local_head": proposal["local_head"], "tree": proposal["tree"], "provider_head": "e" * 40,
                        "branch": "adp-task-" + assignment.task_id.removeprefix("tsk_"), "number": 7,
                        "url": "https://github.com/" + proposal["repository"] + "/pull/7", "state": "open", "draft": False}
            service = TaskPublicationService(store, artifacts=reads,
                staging=TaskSourceStaging(store, s3=reads.s3, bucket=reads.bucket, authorize=authorize),
                validations=TaskValidationEvidence(store, artifacts=reads, authorize=authorize), authorize=authorize, publisher=publish)
            arguments = {key: body[key] for key in ("artifact_id", "digest", "commit", "title", "body")}
            result = asyncio.run(service.execute(self.identity(), **arguments))
            assert result == asyncio.run(service.execute(self.identity(), **arguments))
            workflow["publication"] = service.read(self.identity())
            return result

        def gateway_repository_completion(self, body, *, operation="repository-completion", request_digest=None):
            from src.agentauth.task_completion_service import TaskCompletionService
            from src.agentauth.task_publication_service import TaskPublicationService
            from src.agentauth.task_source_staging import TaskSourceStaging
            from src.agentauth.task_validation_evidence import TaskValidationEvidence
            from src.agentauth.task_tool_routes import authorize_tool
            def authorize(current, permission):
                return authorize_tool(store, SimpleNamespace(get=lambda **kwargs: policy), current, permission)
            async def observe(**kwargs):
                await kwargs["reauthorize"]()
                events.append("completion-observed")
                if github:
                    return await github.observe(**kwargs)
                receipt = dict(kwargs["receipt"])
                if scenario == "tools_developer_moved":
                    receipt["provider_head"] = "f" * 40
                return receipt
            publication = TaskPublicationService(store, artifacts=reads,
                staging=TaskSourceStaging(store, s3=reads.s3, bucket=reads.bucket, authorize=authorize),
                validations=TaskValidationEvidence(store, artifacts=reads, authorize=authorize), authorize=authorize, publisher=None)
            from src.tasks.store import TaskStoreError
            try:
                return asyncio.run(TaskCompletionService(publication, observe=observe).execute(
                    self.identity(), operation=operation, request_digest=request_digest))
            except TaskStoreError:
                return {"schema_version": "1.0", "task_id": self.identity().task_id, "status": "unverified"}

        def gateway_tool_authorize(self, body):
            from src.agentauth.task_tool_routes import ToolAuthorizationBody, authorize_tool
            from src.agentauth.task_runtime_routes import require_body_attempt

            parsed = ToolAuthorizationBody.model_validate(body)
            identity = self.identity()
            require_body_attempt(identity, parsed.attempt)
            return authorize_tool(
                store, SimpleNamespace(get=lambda **kwargs: policy), identity, parsed.tool, cleanup=parsed.cleanup
            )

        def tool(self, name, body):
            assert name in {entry["permission"] for entry in tools}
            events.append("tool-effect")
            if actual_validation or actual_workspace:
                try:
                    result = super().tool(name, body)
                except Exception as error:
                    events.append(f"fixture-tool-error:{name}:{type(error).__name__}:{error}")
                    raise
                if actual_live:
                    workflow.setdefault("tool_results", []).append({"tool": name, "status": result.get("result", {}).get("status"),
                        **({"execution": result["result"]} if name == "validation.run" else {})})
                if board_mode and name == "validation.run":
                    workflow["validation_artifact"] = {key: result["artifact"][key] for key in ("artifact_id", "content_sha256")} | {"pointer": ""}
                if board_mode and name == "task_artifacts.read":
                    workflow.setdefault("artifact_reads", []).append(result["result"])
                if actual_workflow and name == "repository.commit":
                    workflow["commit"] = result["result"]["localHead"]
                return result
            content = b'{"validated":true}'
            record = reads.put_run_artifact(
                attempt=self.identity(),
                content=content,
                content_type="application/json",
                digest=hashlib.sha256(content).hexdigest(),
            )
            return {
                "schema_version": "1.0",
                "task_id": assignment.task_id,
                "operation_id": body["operation_id"],
                "operation_status": "confirmed",
                "result": {"validated": True},
                "artifact": {
                    "artifact_id": record.artifact_id,
                    "content_type": "application/json",
                    "content_sha256": record.content_sha256,
                    "byte_length": len(content),
                },
            }

        def gateway_report(self, body):
            identity = self.identity()
            result = reads.append_event(
                task_id=identity.task_id,
                report_id=body["report_id"],
                event_type=body["event_type"],
                data=body["data"],
                producer_timestamp=body.get("producer_timestamp"),
                timestamp=now(),
                expect_generation=identity.generation,
                expect_runtime_attempt_id=identity.runtime_attempt_id,
            )
            return {
                "schema_version": "1.0",
                "report_id": body["report_id"],
                "sequence": result.event.sequence,
                "event_id": result.event.event_id,
            }

        def gateway_artifact(self, body):
            if body.get("operation") in {"read", "list", "read_range", "board_read", "board_update"}:
                from fastapi import FastAPI
                from httpx import ASGITransport, AsyncClient
                from src.tasks import http, internal_artifacts
                monkeypatch.setenv(http.FLAG_WORKER, "true")
                from src.agentauth import task_runtime_routes
                from src.agentauth.routes import require_agent_transport
                monkeypatch.setattr(internal_artifacts, "get_store", lambda: reads)
                monkeypatch.setattr(task_runtime_routes, "authenticate_task_attempt", AsyncMock(side_effect=lambda request: self.identity()))
                app = FastAPI()
                app.dependency_overrides[require_agent_transport] = lambda: None
                app.include_router(internal_artifacts.router)
                async def read():
                    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
                        response = await client.post("/internal/v1/agent/task/artifact", json=body)
                        assert response.status_code == 200, response.text
                        return response.json()
                return asyncio.run(read())
            record = reads.put_run_artifact(
                attempt=self.identity(),
                content=base64.b64decode(body["content_base64"]),
                content_type=body["content_type"],
                digest=body["content_sha256"],
            )
            return {
                "schema_version": "1.0",
                "artifact_id": record.artifact_id,
                "version": record.version,
                "content_type": record.content_type,
                "content_sha256": record.content_sha256,
                "expires_at": None,
            }

        def inspect_finalization_evidence(self, body):
            self.finalize_body = body
            identity = self.identity()
            if actual_validation or (actual_workflow and "commit" in workflow):
                final_head = workflow["commit"] if actual_workflow else validation_head
                from src.agentauth.task_validation_evidence import TaskValidationEvidence
                from src.agentauth.task_tool_routes import authorize_tool

                reader = TaskValidationEvidence(
                    store,
                    artifacts=reads,
                    authorize=lambda current, permission: authorize_tool(
                        store, SimpleNamespace(get=lambda **kwargs: policy), current, permission
                    ),
                )
                validated_receipts.extend(reader.read(identity=identity, commit=final_head))
                assert reader.read(identity=identity, commit="f" * 40) == []
                from src.tasks.store import TaskStoreError

                with monkeypatch.context() as altered:
                    altered.setattr(
                        reads, "read_artifact", lambda **kwargs: b"forged execution bytes"
                    )
                    with pytest.raises(TaskStoreError, match="artifact"):
                        reader.read(identity=identity, commit=final_head)
            return identity

        def gateway_finalize(self, body):
            from src.agentauth.task_budget_settlement import settle_task_admission
            from src.tasks.records import payload_digest

            identity = self.inspect_finalization_evidence(body)
            if actual_developer and body["outcome"] == "completed":
                self.gateway_repository_completion({"schema_version": "1.0", "attempt": body["attempt"]},
                    operation="finalize", request_digest=payload_digest(body))
            result = commands.finalize(identity, body)
            settled = asyncio.run(settle_task_admission(store, identity, budget=admission_budget))
            assert actual_live or settled is (scenario != "unknown")
            return result

        def gateway_settlement(self, body):
            from src.agentauth.task_budget_settlement import settle_task_admission
            from src.tasks.command_routes import Settlement
            from src.tasks.records import task_authority_partition, task_run_grant_sort_key

            parsed = Settlement.model_validate(body)
            identity = runtime.authenticate_settlement(pod=pod)
            assert parsed.workload.pod_uid == identity.pod_uid
            assert parsed.assignment.model_dump() == {
                "grant_pk": task_authority_partition(identity.tenant),
                "grant_sk": task_run_grant_sort_key(invocation_id=identity.invocation_id, generation=identity.generation),
                "generation": identity.generation,
            }
            self.settlement_bodies.append(body)
            result = commands.settlement(identity, parsed.model_dump(exclude_unset=True))
            asyncio.run(settle_task_admission(store, identity, budget=admission_budget))
            return result

    gateway = Gateway()
    if http_mode:
        from board_http_fixture import install_board_http_transport

        http_exchanges = install_board_http_transport(
            gateway, monkeypatch=monkeypatch, request=request, runtime=runtime, pod=pod,
            reads=reads, policy=policy, events=events, workflow=workflow, admission_budget=admission_budget,
            asynchronous=scenario != "tools_developer_board_legacy",
        )
    renewed_control_headers = []
    if scenario == "tools_developer_board":
        import botocore.auth

        sign = botocore.auth.SigV4Auth.add_auth

        def renew_after_header_capture(signer, outgoing):
            nonlocal clock_offset
            if outgoing.url.endswith("/task/control") and not renewed_control_headers:
                # Force the production ordering: control already captured its
                # header while a provider request renews the same run's token.
                renewed_control_headers.append(False)
                captured = outgoing.headers["X-Adp-Run-Credential"]
                clock_offset += timedelta(seconds=2)
                gateway.bootstrap(gateway._bootstrap_body)
                assert captured != gateway._run_credential
                renewed_control_headers[0] = True
            return sign(signer, outgoing)

        monkeypatch.setattr(botocore.auth.SigV4Auth, "add_auth", renew_after_header_capture)
    monkeypatch.setattr(
        "lib.task_host.workload_identity", lambda: {"pod_uid": pod.uid, "namespace": pod.namespace}
    )
    node = os.environ.get("ADP_CODEX_TEST_NODE", "node")
    entry = ROOT / "modules/agent-factory/codex-harness/dist/task-entry.mjs"
    from lib.task_commands import task_agent_command
    def packaged_command(selected):
        command = task_agent_command(selected)
        assert command == ["node", "/app/codex-harness/dist/task-entry.mjs", "--embedded"]
        # Relocate only the packaged executable; exercise the real command registry.
        return [node, str(entry), command[2]]
    host = TaskHost(
        client=gateway,
        work_root=tmp_path / "work",
        command_resolver=packaged_command,
    )
    try:
        result = host.run(
            assignment,
            envelope,
            heartbeat=worker.FakeHeartbeat(events),
            acknowledge=lambda: events.append("ack"),
        )
        if scenario == "tools_developer_board":
            assert renewed_control_headers == [True]
    except Exception:
        if board_mode:
            print(json.dumps({"events": events, "model_requests": len(model_requests), "tool_results": len(workflow.get("artifact_reads", []))}))
        raise
    task = store.read_task(assignment.task_id)
    if missing_docker:
        from src.agentauth.task_tool_receipts import TaskToolReceipts
        from src.tasks.records import task_ops_partition
        from lib.task_host import TASK_EXIT_RETRYABLE

        assert docker_failures == [str(tmp_path / "missing-docker")]
        assert result == TASK_EXIT_RETRYABLE and len(model_requests) == 4
        assert events.count("tool-effect") == 4 and "ack" not in events
        assert "publication-effect" not in events and "completion-observed" not in events
        assert task["state"] == "running" and task.get("result") is None
        assert task.get("terminal_event_id") is None and gateway.finalize_body is None
        receipt = store._get(task_ops_partition(assignment.task_id), TaskToolReceipts._key("fixture_call_4"))
        assert receipt["operation_status"] == "unknown" and receipt["automatic_replay_permitted"] is False
        assert len(gateway.settlement_bodies) == 1
        assert [exchange for exchange in http_exchanges if exchange[0] == "settlement"] == [
            ("settlement", None, 200)
        ]
        assert not any(exchange[0] == "finalize" for exchange in http_exchanges)
        stop = gateway.settlement_bodies[0]
        assert stop["stop_evidence"]["child_exit_confirmed"] is False
        assert stop["stop_evidence"]["workload_terminated"] is False
        assert gateway.gateway_settlement(stop)["operation_status"] == "unknown"
        assert store.read_task(assignment.task_id).get("terminal_event_id") is None
        grant = store._get_authority(assignment.grant_pk, assignment.grant_sk)
        assert grant.get("execution_capacity_released") is not True
        assert len(grant["execution_capacity_keys"]) == 3
        assert all(store._get_authority(key, "ACTIVE")["active_count"] == 1 for key in grant["execution_capacity_keys"])
        admission_budget.settle_admission.assert_not_awaited()
        assert not list((tmp_path / "work").iterdir())
        return
    if actual_live:
        destination = os.environ.get("ADP_CODEX_LIVE_EVIDENCE")
        if destination:
            Path(destination).write_text(json.dumps({"model": binding["model_id"], "effort": "medium",
                "status": task["state"], "error": task.get("error"), "final_messages": live_messages,
                "runtime_source": runtime_source, "validation_image": image, "model_calls": live_metrics, "tool_effects": events.count("tool-effect"),
                "publication": workflow.get("publication", {}).get("result"), "manifest": workflow.get("manifest"), "tool_results": workflow.get("tool_results"),
                "limitations": ["Task admission identity and ledger use Moto fixtures", "GitHub source/publication/observation are live; Task and installation authorization use fixtures with an operator credential" if github else "provider source and PR publication use fixtures", "gateway inference is live and charged to the authenticated user"]}, indent=2))
    expected_state = {"cancel": "cancelled", "unknown": "failed", "tools_developer_moved": "failed"}.get(scenario, "completed")
    if (actual_live or board_mode) and task["state"] != expected_state:
        print(json.dumps({"events": events, "error": task.get("error"), "model_requests": len(model_requests), "responses": len(live_metrics)}))
    assert task["state"] == expected_state, (
        result,
        task.get("error"),
        gateway.finalize_body,
        events,
        [(record.message, getattr(record, "exception_type", "")) for record in caplog.records],
        len(model_requests), len(live_metrics),
    )
    assert actual_live or len(model_requests) == (
        workflow_calls + (3 if scenario == "tools_developer_moved" else 1)
        if actual_workflow
        else 3
        if scenario == "tools_repair"
        else 2
        if scenario in {"repair", "steer", "tools", "tools_docker", "tools_workspace"}
        else 1
    )
    if actual_validation:
        from src.agentauth.task_tool_receipts import TaskToolReceipts
        from src.tasks.records import task_ops_partition

        stored = store._get(
            task_ops_partition(assignment.task_id), TaskToolReceipts._key("fixture_call")
        )
        assert stored["operation_status"] == "confirmed"
        execution = json.loads(stored["content"])["result"]
        assert execution["status"] == "passed" and execution["commit"] == validation_head
        assert execution["check"] == "acceptance" and execution["exitCode"] == 0
        assert len(validated_receipts) == 1
        assert (
            validated_receipts[0]["commit"] == validation_head
            and validated_receipts[0]["status"] == "passed"
        )
    if actual_workspace and not actual_live:
        from src.agentauth.task_tool_receipts import TaskToolReceipts
        from src.tasks.records import task_ops_partition

        row = store._get(
            task_ops_partition(assignment.task_id),
            TaskToolReceipts._key("fixture_call_32" if missing_milestones else "fixture_call_31" if board_mode else "fixture_call_1" if actual_workflow else "fixture_call"),
        )
        assert row["operation_status"] == "confirmed"
        execution = json.loads(row["content"])["result"]
        assert (
            execution["status"] == "completed"
            and execution["content"] == "Task SDK workspace fixture source"
        )
        assert events.count("source-staged") == 1
        assert not list((tmp_path / "work").iterdir())
        assert gateway._workspace_tools is None
    if actual_workflow:
        assert len(validated_receipts) == 1
        assert (
            validated_receipts[0]["status"] == "passed"
            and validated_receipts[0]["commit"] == workflow["commit"]
        )
        assert gateway._validation_tool is None
    if actual_developer:
        assert events.count("completion-observed") == (3 if scenario == "tools_developer_moved" else 2)
    if live_repair:
        validations = [row["status"] for row in workflow["tool_results"] if row["tool"] == "validation.run"]
        assert validations[0] == "failed" and validations[-1] == "passed", validations
    if actual_publication:
        assert events.count("publication-effect") == 1
        assert workflow["publication"]["operation_status"] == "confirmed"
        assert workflow["publication"]["result"]["local_head"] == workflow["commit"]
        assert gateway._publication_tool is None
    if tool_mode and not actual_live:
        assert events.count("tool-effect") == (workflow_calls - (2 if missing_milestones else 0) if actual_workflow else 1)
        for index, invocation in enumerate(model_requests[1:], 1):
            assert len(
                [item for item in invocation["input"] if item.get("type") == "function_call_output"]
            ) == (min(index, workflow_calls) if actual_workflow else 1)
    if board_mode:
        first_receipt = store._get(task_ops_partition(assignment.task_id), TaskToolReceipts._key("fixture_call_1"))
        first_output = next(item for item in model_requests[1]["input"] if item.get("type") == "function_call_output")
        assert first_receipt["tool"] == "task_board.read" and first_receipt["operation_status"] == "confirmed"
        assert first_output["call_id"] == first_receipt["call_id"]
        assert first_output["output"][-1]["text"] == first_receipt["content"]
        artifact_exchanges = [exchange for exchange in http_exchanges if exchange[0] == "artifact"]
        assert {operation for _, operation, _ in artifact_exchanges} == {None, "read", "board_read", "board_update", "read_range"}
        assert all(status == (201 if operation is None else 200) for _, operation, status in artifact_exchanges)
        assert {action for action, _, status in http_exchanges if status == 200} >= {
            "tool-operation", "tool-authorize", "repository-source", "repository-publication", "repository-completion",
        }
        for action in ("repository-source", "repository-publication", "repository-completion", "finalize"):
            statuses = [status for operation, _, status in http_exchanges if operation == action]
            if scenario == "tools_developer_board_legacy":
                assert statuses and set(statuses) == {200}
            else:
                assert statuses[0] == 202 and statuses[-1] == 200 and set(statuses) == {200, 202}
        assert task["task_board"]["revision"] == 4
        assert len(task["task_board"]["items"]) == 7
        assert all(item["status"] == "done" and item["evidence_refs"] == [workflow["validation_artifact"]] for item in task["task_board"]["items"])
        assert len(model_requests) > 20
        assert max(len(rfc8785.dumps(request)) for request in model_requests) > 262144
        assert len(rfc8785.dumps(model_requests[0])) < 65536
        assert board_evidence[0] not in json.dumps(model_requests[0])
        assert len(bundle) > 139000
        for phase in range(2):
            windows = workflow["artifact_reads"][phase * 14:(phase + 1) * 14]
            for index, expected in enumerate(board_evidence):
                first, last = windows[index * 2:index * 2 + 2]
                assert first["content"] + last["content"] == expected
                assert first["next_offset"] == 12288 and last["next_offset"] is None
                assert last["selected_sha256"] == hashlib.sha256(expected.encode()).hexdigest()
        updates = [event for event in store.read_events(task_id=assignment.task_id, limit=1000) if event["type"] == "board.item.updated"]
        assert [event["data"]["board_revision"] for event in updates] == [2, 3, 4]
        if missing_milestones:
            for call in (2, 35):
                refused = store._get(task_ops_partition(assignment.task_id), TaskToolReceipts._key(f"fixture_call_{call}"))
                assert refused["operation_status"] == "confirmed" and refused["is_error"] is True
                assert json.loads(refused["content"])["result"]["operation_started"] is False
            stages = {event["data"].get("stage") for event in store.read_events(task_id=assignment.task_id, limit=1000)
                      if event["type"] == "progress.updated"}
            assert {"implementation", "validation", "publication"} <= stages
    if scenario == "unknown":
        enforcement.reconcile_reservation.assert_not_awaited()
        admission_budget.settle_admission.assert_not_awaited()
    else:
        assert enforcement.reconcile_reservation.await_count == len(model_requests)
        admission_budget.settle_admission.assert_awaited_once_with(
            {"status": "reserved", "reservation_id": "fixture-admission"},
            actual_usd=Decimal("0.001") * len(model_requests),
        )
    if expected_state == "completed":
        assert result == 0
        assert task["result"]["process_exit_validated"] is True
        for artifact_id in task["result"]["artifact_ids"]:
            record = reads.load_artifact(artifact_id=artifact_id)
            stored_report = json.loads(reads.read_artifact(record=record))
            if not actual_live and actual_developer:
                assert stored_report == report
            elif not actual_live:
                expected = planning_output("intent-refinement")["artifact"]
                assert stored_report["summary"] == expected["summary"]
                assert stored_report["findings"] == [{"statement": "Inspect supplied evidence", "evidence_refs": ["instructions"]}]
                assert stored_report["evidence_refs"] == [{"ref": "instructions", "source": "instructions"}]
                assert stored_report["documents"][0]["name"] == "intent-refinement.json"
                assert json.loads(stored_report["documents"][0]["content"]) == expected
    else:
        assert result == 1 and task["result"] is None
    if scenario == "steer":
        assert "Also inspect the retry configuration." in json.dumps(model_requests[1])
    assert "ack" in events
    assert not list((tmp_path / "work").iterdir())


@pytest.fixture
def credential_delivery(credential_runtime):
    from board_http_fixture import RequestCredentialIdentity

    runtime, pod, body, delivery = credential_runtime
    initial = runtime.bootstrap(body=body, pod=pod, delivery=delivery)
    captured = initial["run_credential"]
    identity = runtime.authenticate(credential=captured, pod=pod, require_attempt=False)
    runtime.register_attempt(identity=identity, body={
        "task_id": identity.task_id, "invocation_id": identity.invocation_id,
        "generation": identity.generation, "runtime_attempt_id": str(uuid.uuid4()),
    })
    captured_at = runtime.clock()
    runtime.clock = lambda: captured_at + timedelta(seconds=2)
    renewed = runtime.bootstrap(body=body, pod=pod, delivery=delivery)["run_credential"]
    assert captured != renewed
    gateway = SimpleNamespace(_run_credential=renewed)
    gateway.identity = lambda require_attempt=True: runtime.authenticate(
        credential=gateway._run_credential, pod=pod, require_attempt=require_attempt
    )
    request_identity = RequestCredentialIdentity(gateway, runtime, pod)
    gateway.identity = request_identity
    return runtime, pod, gateway, request_identity, captured


def test_http_fixture_authenticates_header_captured_before_renewal(credential_delivery):
    runtime, pod, gateway, request_identity, captured = credential_delivery
    expected = runtime.authenticate(credential=captured, pod=pod)
    with request_identity.bind(captured):
        assert gateway.identity() == expected
    assert gateway.identity() == expected


@pytest.mark.parametrize("wire_case", ["tampered", "wrong_invocation", "expired", "missing", "empty"])
def test_http_fixture_rejects_invalid_wire_token_despite_valid_cache(credential_delivery, wire_case):
    from src.agentauth.bootstrap import BootstrapRefusedError
    from src.agentauth.run_credential import CredentialError, mint_credential, verify_credential

    runtime, pod, gateway, request_identity, captured = credential_delivery
    expected = gateway.identity()
    if wire_case == "tampered":
        prefix, mac = captured.rsplit(".", 1)
        supplied = prefix + "." + ("A" if mac[0] != "A" else "B") + mac[1:]
    elif wire_case in {"wrong_invocation", "expired"}:
        claims = verify_credential(captured, now=runtime.clock(), env=runtime.env)
        supplied = mint_credential(
            invocation_id=str(uuid.uuid4()) if wire_case == "wrong_invocation" else claims.invocation_id,
            attempt=claims.attempt, tenant_id=claims.tenant_id, credential_epoch=claims.credential_epoch,
            now=runtime.clock() - timedelta(seconds=5) if wire_case == "expired" else runtime.clock(),
            ttl_seconds=1 if wire_case == "expired" else 60, env=runtime.env,
        )
    else:
        supplied = None if wire_case == "missing" else ""
    with pytest.raises((CredentialError, BootstrapRefusedError)):
        with request_identity.bind(supplied):
            gateway.identity()
    assert gateway.identity() == expected


def test_http_fixture_request_identities_are_thread_local(credential_delivery):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from src.agentauth.run_credential import CredentialError

    _, _, gateway, request_identity, captured = credential_delivery
    expected = gateway.identity()
    ready = Barrier(2)

    def valid_request():
        with request_identity.bind(captured):
            ready.wait(timeout=5)
            assert gateway.identity() == expected

    def invalid_request():
        with request_identity.bind(None):
            ready.wait(timeout=5)
            with pytest.raises(CredentialError):
                gateway.identity()

    with ThreadPoolExecutor(max_workers=2) as threads:
        valid = threads.submit(valid_request)
        invalid = threads.submit(invalid_request)
        valid.result(timeout=10)
        invalid.result(timeout=10)
    assert gateway.identity() == expected
