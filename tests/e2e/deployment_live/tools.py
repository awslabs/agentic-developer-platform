"""Search, Answer and Browser through the agent-visible ADP stdio MCP surface."""
import base64
import hashlib
import json
import os
import sys

from tests.e2e.tools.runner import MCPClient
from .common import require, poll


def objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def unique(value, field):
    values = {item[field] for item in objects(value) if isinstance(item.get(field), str) and item[field]}
    require(len(values) == 1, "ambiguous_tool_" + field)
    return values.pop()


class Tools:
    def __init__(self, context):
        self.c = context
        self.config = context.target["tools"]
        self.client = None

    def __enter__(self):
        environment = {**os.environ, "LIVE_MCP_BUCKET": self.c.journal.bucket,
                       "LIVE_MCP_PREFIX": self.c.journal.prefix + "/mcp"}
        self.client = MCPClient([sys.executable, "-m", "tests.e2e.deployment_live.mcp_stdio"], environ=environment)
        self.client.__enter__()
        return self

    def __exit__(self, *args):
        self.client.__exit__(*args)

    def read(self, name, arguments):
        response = self.client.request("tools/call", {"name": name, "arguments": arguments})
        texts = [item["text"] for item in response.get("content", []) if item.get("type") == "text"]
        require(len(texts) == 1, "mcp_receipt_missing")
        value = json.loads(texts[0])
        pending_close = (name == "adp___execution_close" and value.get("execution_id")
                         and value.get("state") in {"closing", "closed"}
                         and value.get("cleanup_status") in {"pending", "unknown", "confirmed"})
        require(not response.get("isError") or value.get("status") in {"pending", "unknown"} or pending_close,
                "mcp_tool_refused")
        return value

    def settled(self, receipt):
        reference = receipt.get("operation_ref")
        require(reference, "missing_original_mcp_reference")

        def status():
            nonlocal receipt
            if receipt.get("status") == "confirmed":
                require(receipt.get("result_status") == "success", "tool_operation_unsuccessful")
                return receipt
            require(receipt.get("status") in {"pending", "unknown"}, "tool_operation_rejected")
            receipt = self.read("adp___operation_status", {"operation_ref": reference})
            return None

        return poll(status, seconds=180, interval=5)

    def call(self, name, arguments, stage):
        operation = self.c.journal.value["operations"].get("tools." + stage)
        if operation and operation["status"] != "confirmed":
            # The canonical MCP store is durable even if stdout was lost. Recover
            # its original ID by exact tool/arguments, never by most-recent run.
            records = self.records()
            matches = [r for r in records if r["tool"] == name
                       and r.get("client_arguments", r["arguments"]) == arguments]
            require(len(matches) == 1, "original_mcp_operation_ambiguous")
            # With no execution ID, canonical operation_retry(ref ONLY) performs
            # recovery; its explicit replay arm requires tool+arguments, which we
            # deliberately never supply.
            helper = "adp___operation_status" if matches[0].get("execution_id") else "adp___operation_retry"
            receipt = self.settled(self.read(helper, {"operation_ref": matches[0]["request_id"]}))
            operation.update(status="confirmed", result=receipt)
            self.c.journal.flush()
        receipt = self.c.journal.once("tools." + stage, {"name": name, "arguments": arguments},
                                      lambda: self.read(name, arguments))
        # Reattach to the original ID; never invoke the tool again after uncertainty.
        receipt = self.settled(receipt)
        self.c.journal.record("tools." + stage + ".receipt", receipt)
        return receipt

    def records(self):
        return [json.loads(p.read_text()) for p in (self.c.selected.config_dir / "tool-operations").glob("*.json")]

    def artifact(self, receipt):
        content = bytearray()
        offset, total, checksum = 0, None, None
        while total is None or offset < total:
            chunk = self.read("adp___artifact_read", {"operation_ref": receipt["operation_ref"],
                              "offset": offset, "length": 8192})
            data = base64.b64decode(chunk["data_base64"], validate=True)
            require(chunk["offset"] == offset and chunk["length"] == len(data) and len(data) > 0,
                    "invalid_tool_artifact_page")
            require(0 < chunk["total_length"] <= 256000, "oversized_tool_artifact")
            if total is not None:
                require(total == chunk["total_length"] and checksum == chunk["sha256"], "artifact_changed")
            total, checksum = chunk["total_length"], chunk["sha256"]
            content.extend(data)
            offset += len(data)
        require(len(content) == total and hashlib.sha256(content).hexdigest() == checksum, "artifact_checksum_mismatch")
        return json.loads(content)

    def preflight(self):
        access = self.c.api.request("GET", "/auth/tools/access")
        owner = self.c.target["owner"]
        require(access.get("tenant_id") == owner["org_id"] and access.get("user_id") == owner["user_id"]
                and access.get("team_id") == self.config["team_id"], "tools_access_owner_changed")
        tools = {item["name"]: item for item in access["tools"]}
        for name in ("websearch.search", "websearch.answer", "browser.start", "browser.inspect", "browser.step", "browser.close"):
            require(tools.get(name, {}).get("ready") is True, "tool_not_ready_" + name.replace(".", "_"))
        self.runtime_bindings()
        listing = self.client.request("tools/list")
        required = {"websearch___search", "websearch___answer", "browser___start", "browser___inspect",
                    "browser___step", "browser___close", "adp___operation_status", "adp___artifact_read",
                    "adp___execution_close", "adp___operation_retry"}
        require(required <= {tool["name"] for tool in listing["tools"]}, "required_mcp_tools_not_advertised")
        self.c.journal.record("tools.discovery", {"version": self.client.version, "required": sorted(required)})

    def runtime_bindings(self):
        components = {c["module"]: c for c in self.c.target["provenance"]}
        control = self.c.client("bedrock-agentcore-control")
        gateway = control.get_gateway(gatewayIdentifier=self.config["agentcore_gateway_id"])
        require(gateway["status"] == "READY", "tools_gateway_not_ready")
        facade = components["tools-facade"]
        deployment = self.c.kube(facade["cluster"], facade["namespace"], "deployment", facade["id"])
        container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == facade["container"])
        env = {v["name"]: v.get("value") for v in container.get("env", [])}
        require(env.get("ADP_TOOLS_AGENTCORE_URL") == gateway["gatewayUrl"]
                and env.get("ADP_TOOLS_EXECUTION_TABLE") == self.config["facade_execution_table"],
                "tools_facade_runtime_binding_changed")
        shared = self.c.client("lambda").get_function(FunctionName=components["tools-shared"]["id"])
        require(shared["Configuration"]["Environment"]["Variables"]["BROWSER_OPERATIONS_TABLE"]
                == self.config["browser_operations_table"], "tools_shared_store_binding_changed")
        require(set(self.config["agentcore_targets"]) == {"websearch", "browser"}, "tools_target_selection_incomplete")
        for name, identifier in self.config["agentcore_targets"].items():
            target = control.get_gateway_target(gatewayIdentifier=self.config["agentcore_gateway_id"], targetId=identifier)
            require(target["status"] == "READY" and target["targetId"] == identifier
                    and target["name"] == name
                    and target["targetConfiguration"]["mcp"]["lambda"]["lambdaArn"] == shared["Configuration"]["FunctionArn"],
                    "tools_provider_target_changed")
        browser = components["tools-browser"]
        deployment = self.c.kube(browser["cluster"], browser["namespace"], "deployment", browser["id"])
        container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == browser["container"])
        env = {v["name"]: v.get("value") for v in container.get("env", [])}
        require(env.get("BROWSER_OPERATIONS_TABLE") == self.config["browser_operations_table"],
                "tools_browser_store_binding_changed")
        self.c.journal.record("tools.runtime_bindings", {"facade_to_gateway": True,
            "gateway_to_shared_lambda": True, "browser_to_execution_store": True})

    def run(self):
        search = self.call("websearch___search", {"query": self.config["search_query"]}, "search")
        search_result = self.artifact(search)
        require(any(isinstance(v.get("url"), str) and v["url"].startswith("https://")
                    for v in objects(search_result)), "search_has_no_source_results")
        answer = self.call("websearch___answer", self.config["answer_arguments"], "answer")
        answer_result = self.artifact(answer)
        require(any(isinstance(v.get("answer"), str) and len(v["answer"].strip()) > 10
                    for v in objects(answer_result)), "answer_has_no_text")
        require(any(v.get("citations") or v.get("sources") for v in objects(answer_result)), "answer_has_no_sources")
        start = self.call("browser___start", {"url": self.config["browser_url"], "ttl_seconds": 300}, "browser_start")
        binding = {"execution_ref": start["operation_ref"], "session_id": unique(start, "session_id")}
        self.c.journal.record("tools.browser_binding", binding)
        inspected = self.call("browser___inspect", {**binding, "view_id": unique(start, "view_id")}, "browser_inspect")
        page = self.artifact(inspected)
        require(any(self.config["browser_expected_text"] in v.get("visible_text", "") for v in objects(page)),
                "browser_page_content_not_observed")
        choices = [v for v in objects(page) if v.get("action") == "follow" and v.get("url") == self.config["browser_link_url"]]
        require(len(choices) == 1 and choices[0].get("id"), "browser_navigation_candidate_missing")
        followed = self.call("browser___step", {**binding, "view_id": unique(start, "view_id"),
                            "action": "follow", "candidate_id": choices[0]["id"]}, "browser_follow")
        final = self.call("browser___inspect", {**binding, "view_id": unique(followed, "view_id")}, "browser_destination")
        require(any(self.config["browser_destination_text"] in v.get("visible_text", "") for v in objects(self.artifact(final))),
                "browser_destination_content_not_observed")
        self.c.journal.record("tools.assertions", {"search_sources": True, "answer_sources": True,
                               "browser_content_and_navigation": True, "authenticated_browser_login": "not_supported_by_mcp"})

    def execution_closed(self, receipt, tool):
        execution = receipt["execution_id"]
        row = self.c.client("dynamodb").get_item(TableName=self.config["facade_execution_table"],
            Key={"execution_id": {"S": execution}}, ConsistentRead=True).get("Item", {})
        owner = self.c.target["owner"]
        require(all(row.get(key, {}).get("S") == value for key, value in {
            "execution_id": execution, "tenant_id": owner["org_id"], "owner_id": owner["user_id"],
            "team_id": self.config["team_id"], "binding": "human", "tool": tool,
        }.items()), "original_tool_execution_owner_changed")
        if row.get("state", {}).get("S") != "closed" or row.get("cleanup_status", {}).get("S") != "confirmed":
            return None
        if tool in {"websearch___search", "websearch___answer"}:
            require(row.get("cleanup_evidence", {}).get("S") == "all_operations_settled"
                    and row.get("operation_tracking", {}).get("S") == "1"
                    and int(row.get("accepted_operations", {}).get("N", "0")) > 0
                    and row.get("unresolved_operations", {}).get("N") == "0", "tool_operations_not_settled")
        else:
            require(row.get("cleanup_evidence", {}).get("S") == "provider_terminated", "tool_provider_not_terminated")
        return {"execution_id": execution, "state": "closed", "cleanup_status": "confirmed",
                "cleanup_evidence": row["cleanup_evidence"]["S"]}

    def close_execution(self, stage, receipt, tool):
        def readback(_=None):
            return poll(lambda: self.execution_closed(receipt, tool), seconds=180, interval=5)
        self.c.journal.once("tools.close_execution." + stage,
            {"ref": receipt["operation_ref"], "execution_id": receipt["execution_id"], "tool": tool},
            lambda: self.read("adp___execution_close", {"operation_ref": receipt["operation_ref"]}),
            reconcile=readback)
        # Pending close responses and lost replies both reattach to this exact
        # execution's owner-bound store. They never send another close/prompt.
        self.c.journal.record("tools." + stage + ".closed", readback())

    def cleanup(self):
        state = self.c.journal.value
        for stage, name, args in (
            ("search", "websearch___search", {"query": self.config["search_query"]}),
            ("answer", "websearch___answer", self.config["answer_arguments"]),
            ("browser_start", "browser___start", {"url": self.config["browser_url"], "ttl_seconds": 300}),
        ):
            if "tools." + stage in state["operations"] and not state.get("tools." + stage + ".receipt"):
                receipt = self.call(name, args, stage)
                if stage == "browser_start":
                    self.c.journal.record("tools.browser_binding", {"execution_ref": receipt["operation_ref"],
                                                                   "session_id": unique(receipt, "session_id")})
        binding = state.get("tools.browser_binding")
        if binding:
            closed = self.call("browser___close", binding, "browser_close")
            require(any(item.get("termination_confirmed") is True for item in objects(closed)),
                    "browser_provider_termination_unconfirmed")
        for stage, tool in (("search", "websearch___search"), ("answer", "websearch___answer"),
                            ("browser_start", "browser___start")):
            receipt = state.get("tools." + stage + ".receipt")
            if receipt:
                self.close_execution(stage, receipt, tool)
        # Independent provider and execution-store readback, using the same owner
        # partition as GatewayBrowser, verifies actual termination. Operation settlement is not invoice reconciliation.
        start = state.get("tools.browser_start.receipt")
        if start:
            owner = self.c.target["owner"]
            execution = start["execution_id"]
            material = json.dumps([owner["org_id"], owner["user_id"], self.config.get("team_id"), None, None, execution],
                                  sort_keys=True, separators=(",", ":")).encode()
            partition = "GATEWAY_BROWSER#" + hashlib.sha256(material).hexdigest()
            row = self.c.client("dynamodb").get_item(TableName=self.config["browser_operations_table"],
                Key={"event_id": {"S": partition}, "arrived_at": {"S": "SESSION"}}, ConsistentRead=True,
                ProjectionExpression="provider_id, execution_id, cleanup_status, #state",
                ExpressionAttributeNames={"#state": "state"})["Item"]
            require(row["execution_id"]["S"] == execution and row["state"]["S"] == "closed"
                    and row["cleanup_status"]["S"] == "confirmed", "browser_store_cleanup_unconfirmed")
            provider = self.c.client("bedrock-agentcore").get_browser_session(
                browserIdentifier="aws.browser.v1", sessionId=row["provider_id"]["S"])
            require(provider["status"] == "TERMINATED", "browser_provider_still_running")
            self.c.journal.record("tools.provider_termination", {"provider_id": row["provider_id"]["S"], "status": provider["status"]})
        self.c.journal.record("tools.cleanup", "confirmed")

    def observe(self):
        for name, operation in self.c.journal.value["operations"].items():
            if name.startswith("tools.") and isinstance(operation.get("result"), dict) and operation["result"].get("operation_ref"):
                self.settled(self.read("adp___operation_status", {"operation_ref": operation["result"]["operation_ref"]}))
        require(self.c.journal.value.get("tools.assertions"), "tools_acceptance_incomplete_no_replay")
