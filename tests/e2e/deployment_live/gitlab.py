"""A new native GitLab AI-DLC inception and code-only delivery each run.

The planner is the actual catalogue agent. The test never manufactures its
proposal, invokes a model directly, merges a merge request or substitutes a prior
completed flow. Gate decisions use the dedicated owner and published digests.
"""
import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
import re
from urllib.parse import quote, urlencode, urlsplit

from .common import command, digest, module, poll, require, Refused

STAGES = ("intent-capture", "requirements-analysis", "delivery-planning", "loop-proposal")


def artifact_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def validate_stage(stage, value, config, output, bounds):
    require(value.get("stage") == stage, "aidlc_stage_changed")
    plan = value.get("approved_plan", {}) if stage == "loop-proposal" else value
    require(not plan.get("questions"), "aidlc_has_unresolved_questions")
    require(plan.get("execution_bounds") == bounds, "aidlc_execution_bounds_changed")
    require(output in json.dumps(plan, ensure_ascii=False), "aidlc_lost_fixture_scope")
    if stage in {"delivery-planning", "loop-proposal"}:
        require(len(plan["stories"]) == 1 and plan["stories"][0]["repository"] == config["repository"],
                "aidlc_delivery_scope_changed")
    if stage == "loop-proposal":
        validate_proposal(value["proposal"], config, output)


def validate_proposal(document, config, output):
    policy = document.get("proposed_execution_policy") or document.get("execution_policy")
    require(isinstance(policy, dict), "flow_has_no_bounded_policy")
    require(set(policy["allowed_actions"]) <= {"develop", "review", "repair", "merge"}
            and {"develop", "review", "merge"} <= set(policy["allowed_actions"]), "flow_actions_changed")
    require(policy["repository_ids"] == [config["repository"]] and not policy.get("environment_connection_ids"),
            "flow_repository_or_deployment_scope_changed")
    require(Decimal(str(policy["limits"]["max_spend_usd"])) <= Decimal(str(config["max_spend_usd"]))
            and policy["limits"]["max_attempts_per_node"] <= config["max_attempts_per_node"], "flow_budget_widened")
    require(document.get("product_id") == config["product_id"] and document.get("project_id") == config["project_id"],
            "flow_product_binding_changed")
    stories = [n for n in document["nodes"] if n["kind"] == "story"]
    evaluations = [n for n in document["nodes"] if n["kind"] == "eval"]
    require(len(stories) == len(evaluations) == 1, "flow_node_scope_changed")
    require(all(n["kind"] in {"story", "eval", "gate"} for n in document["nodes"]), "unexpected_flow_node")
    story = stories[0]
    require(story.get("delivery_mode") == "code_only"
            and story.get("executor", {}).get("persona") == "agent-codex-developer"
            and story.get("evidence_expectations") == ["verified-merge"], "native_gitlab_executor_changed")
    for node in (story, evaluations[0]):
        require(node["repository_identity"] == config["repository"]
                and node["provider_repository_id"] == config["gitlab_project_id"]
                and node["repository_connection"] == {"provider": "gitlab", "instance": config["instance"],
                                                       "project_id": config["gitlab_project_id"]},
                "flow_native_repository_binding_changed")


class Gitlab:
    def __init__(self, context):
        self.c, self.config = context, context.target["gitlab"]
        self.project = self.config["gitlab_project_id"]
        self.output = "qualification/" + self.c.qualification + ".json"
        self.expected = {"qualification_id": self.c.qualification,
                         "sha256": hashlib.sha256(self.c.qualification.encode()).hexdigest()}
        os.environ.update(GLAB_CONFIG_DIR=str(context.auth_root / "glab"),
                          GIT_CONFIG_GLOBAL=str(context.auth_root / "gitconfig"), GIT_CONFIG_NOSYSTEM="1")

    def provider(self, path, method="GET", body=None):
        require(path.startswith("projects/" + str(self.project) + "/") or path in {"user", "projects/" + str(self.project)},
                "gitlab_api_outside_fixture")
        argv = ["glab", "api", "--hostname", urlsplit(self.config["instance"]).netloc,
                path, "--method", method]
        if body is not None:
            argv.extend(["--input", "-"])
        return json.loads(command(argv, data=json.dumps(body).encode() if body is not None else None))

    def mutation(self, name, path, body, method="POST"):
        operation = self.c.journal.value["operations"].get("gitlab." + name)
        request = {"path": path, "method": method, "body": body}
        if operation:
            require(operation["request_hash"] == digest(request), "operation_binding_changed")
        if operation and operation["status"] != "confirmed" and path.endswith("/notes"):
            rows = self.provider(path + "?sort=desc&per_page=100")
            require(len(rows) < 100, "gitlab_note_reconciliation_truncated")
            matches = [r for r in rows if r.get("body") == body["body"]
                       and r.get("author", {}).get("id") == self.config["gitlab_user_id"]
                       and datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).timestamp() >= operation["started_at"] - 5]
            require(len(matches) == 1, "original_gitlab_note_not_uniquely_reconciled")
            operation.update(status="confirmed", result={"id": matches[0]["id"]})
            self.c.journal.flush()
        return self.c.journal.once("gitlab." + name, request,
                                   lambda: self.provider(path, method, body), project=lambda v: {
                                       k: v[k] for k in ("id", "iid", "project_id", "state", "sha") if k in v})

    def preflight(self):
        require(module("adp_gitlab_auth").main(["setup"]) == 0, "native_gitlab_setup_failed")
        project = self.provider("projects/" + str(self.project))
        require(project["id"] == self.project and project["path_with_namespace"] == self.config["repository"]
                and project["web_url"].startswith(self.config["instance"] + "/"), "gitlab_project_mismatch")
        owner = self.provider("user")
        require(owner["id"] == self.config["gitlab_user_id"], "gitlab_owner_mismatch")
        product = self.c.api.request("GET", "/v1/products/" + self.config["product_id"])
        require(product.get("id", product.get("product_id")) == self.config["product_id"], "product_unavailable")
        self.c.journal.record("gitlab.owner", {"provider_user_id": owner["id"], "adp_user_id": self.c.target["owner"]["user_id"]})

    def issue(self):
        operation = self.c.journal.value["operations"]["gitlab.issue"]
        if operation["status"] != "confirmed":
            rows = self.provider(f"projects/{self.project}/issues?" + urlencode({"search": self.c.qualification, "per_page": 100}))
            require(len(rows) < 100, "gitlab_issue_reconciliation_truncated")
            matches = [r for r in rows if self.marker in (r.get("description") or "")
                       and r.get("author", {}).get("id") == self.config["gitlab_user_id"]
                       and r.get("project_id") == self.project
                       and datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).timestamp() >= operation["started_at"] - 5]
            require(len(matches) == 1, "original_issue_not_uniquely_reconciled")
            operation.update(status="confirmed", result={"id": matches[0]["id"], "iid": matches[0]["iid"], "project_id": self.project})
            self.c.journal.flush()
        require(operation["status"] == "confirmed", "issue_creation_uncertain_reconcile_by_marker")
        iid = operation["result"]["iid"]
        row = self.provider(f"projects/{self.project}/issues/{iid}")
        require(row["project_id"] == self.project and self.marker in row["description"], "fixture_issue_ownership_changed")
        return row

    @property
    def marker(self):
        return "<!-- adp-live-test:" + self.c.qualification + " -->"

    def run(self):
        started = datetime.now(timezone.utc)
        bounds = {"max_spend_usd": str(self.config["max_spend_usd"]),
                  "expires_at": (started + timedelta(seconds=self.config["timeout_seconds"])).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.c.journal.record("gitlab.bounds", bounds)
        self.c.journal.record("gitlab.started_at", started.isoformat())
        description = (
            self.marker + "\nRun the native AI-DLC lifecycle for a bounded deployment acceptance test. "
            "The approved Product is " + self.config["product_id"] + ". Use this repository only. "
            "One code-only story: add the UTF-8 JSON file `" + self.output + "` with exactly "
            + json.dumps(self.expected, sort_keys=True) + ". Preserve every existing file. "
            "No infrastructure, deployment, CI, dependencies, credentials or model configuration changes. "
            "Native task metadata for the emitted story is allowed. Developer and Reviewer must use the "
            "normal verified merge path. Independent evaluation will fetch the merged file and compare "
            "its exact JSON and diff scope. Use one human evaluation node. "
            f"Execution bounds: USD {bounds['max_spend_usd']}; expires {bounds['expires_at']}. "
            "Stop at each published stage gate. The test workflow will answer the exact reviewed artifact."
        )
        self.mutation("issue", f"projects/{self.project}/issues", {
            "title": "ADP live qualification " + self.c.qualification, "description": description})
        issue = self.issue()
        self.mutation("trigger", f"projects/{self.project}/issues/{issue['iid']}/notes", {"body": "@agent-aidlc"})
        self.advance()

    def file(self, path, ref):
        value = self.provider(f"projects/{self.project}/repository/files/{quote(path, safe='')}?" + urlencode({"ref": ref}))
        require(value["file_path"] == path and value["encoding"] == "base64" and not value.get("execute_filemode"),
                "gitlab_artifact_file_invalid")
        raw = base64.b64decode(value["content"], validate=True)
        require(hashlib.sha256(raw).hexdigest() == value["content_sha256"], "gitlab_file_checksum_changed")
        return json.loads(raw), value

    def stage(self, stage, iid):
        notes = self.provider(f"projects/{self.project}/issues/{iid}/notes?sort=desc&per_page=100")
        # More than 100 notes is an unexpected run; don't silently miss a gate.
        require(len(notes) < 100, "aidlc_note_history_truncated")
        pattern = r"@agent-aidlc approve " + re.escape(stage) + r" ([0-9a-f]{64})"
        candidates = [(n, re.findall(pattern, n.get("body", ""))) for n in notes
                      if n.get("author", {}).get("id") != self.config["gitlab_user_id"]]
        candidates = [(n, h[0]) for n, h in candidates if len(h) == 1]
        if not candidates:
            return None
        note, fingerprint = candidates[0]
        state, file = self.file(f"aidlc/spaces/issue-{iid}/gitlab-state.json", f"agent/aidlc-issue-{iid}")
        require(artifact_digest(state) == fingerprint, "aidlc_gate_artifact_mismatch")
        validate_stage(stage, state, self.config, self.output, self.c.journal.value["gitlab.bounds"])
        if stage == "loop-proposal":
            preview, refusal = module("adp-flow").registration_refusal(self.c.api, state["proposal"])
            require(refusal is None and preview and preview.get("would_register") is True
                    and preview.get("execution_is_unbounded") is False and not preview.get("violations")
                    and preview.get("plan_hash_is_bindable") is True and preview.get("plan_hash"), "aidlc_plan_preview_unavailable")
            self.c.journal.record("gitlab.reviewed_plan_hash", preview["plan_hash"])
        self.c.journal.record("gitlab.stage." + stage, {
            "note_id": note["id"], "artifact_digest": fingerprint, "commit_id": file["commit_id"],
            "content_sha256": file["content_sha256"], "path": file["file_path"]})
        return fingerprint

    def remaining(self):
        deadline = datetime.fromisoformat(self.c.journal.value["gitlab.bounds"]["expires_at"].replace("Z", "+00:00"))
        seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
        require(seconds > 0, "original_gitlab_window_expired_no_new_trigger")
        return min(seconds, self.config["timeout_seconds"])

    def planner_runs(self, iid):
        path = "/me/agent-invocations?" + urlencode({"page_size": 100, "channel": "gitlab",
                                                   "since": self.c.journal.value["gitlab.started_at"]})
        rows = []
        for _ in range(10):
            response = self.c.api.request("GET", path)
            rows.extend(response["items"])
            if not response.get("last_key"):
                break
            path = path.split("&last_key=", 1)[0] + "&last_key=" + quote(response["last_key"], safe="")
        else:
            raise Refused("planner_invocation_history_truncated")
        runs = [r for r in rows if r.get("issue_number") == iid and r.get("repo") == self.config["repository"]
                and r.get("persona") in {"aidlc", "agent-aidlc"}]
        require(runs and all(r.get("viewer_is_run_owner") is True for r in runs), "actual_owned_aidlc_run_missing")
        self.c.journal.record("gitlab.planner_runs", [{k: r.get(k) for k in (
            "invocation_id", "run_id", "correlation_id", "persona", "status", "accounting_status", "settled_cost_usd")} for r in runs])

    def find_flow(self, iid):
        notes = self.provider(f"projects/{self.project}/issues/{iid}/notes?sort=desc&per_page=100")
        matches = [m for n in notes for m in re.findall(r"AI-DLC draft registered: `([0-9a-f-]{36})`", n.get("body", ""))]
        require(len(set(matches)) <= 1, "multiple_aidlc_flow_registrations")
        return matches[0] if matches else None

    def advance(self):
        """Advance only unattempted decisions of the original test run."""
        iid = self.issue()["iid"]
        for stage in STAGES:
            if "gitlab.approve." + stage in self.c.journal.value["operations"]:
                if self.c.journal.value["operations"]["gitlab.approve." + stage]["status"] != "confirmed":
                    fingerprint = self.c.journal.value["gitlab.stage." + stage]["artifact_digest"]
                    self.mutation("approve." + stage, f"projects/{self.project}/issues/{iid}/notes",
                                  {"body": f"@agent-aidlc approve {stage} {fingerprint}"})
                continue
            fingerprint = poll(lambda: self.stage(stage, iid), seconds=self.remaining(), interval=20)
            self.planner_runs(iid)
            self.remaining()
            self.mutation("approve." + stage, f"projects/{self.project}/issues/{iid}/notes",
                          {"body": f"@agent-aidlc approve {stage} {fingerprint}"})
        flow_id = poll(lambda: self.find_flow(iid), seconds=min(300, self.remaining()))
        self.c.journal.record("gitlab.flow_id", flow_id)
        path = "/orchestration/flows/" + flow_id
        versions = self.c.api.request("GET", path + "/plans")
        current = [v for v in versions if not v.get("superseded_at")]
        require(len(current) == 1, "flow_plan_ambiguous")
        plan = current[0]
        require(plan["plan_hash"] == self.c.journal.value["gitlab.reviewed_plan_hash"], "registered_flow_differs_from_reviewed_proposal")
        document = plan["plan_document"]
        validate_proposal(document, self.config, self.output)
        require(document["origin_ref"]["issue_number"] == iid and document["origin_ref"]["project_id"] == self.project,
                "flow_origin_is_not_test_trigger")
        self.c.journal.record("gitlab.plan", {"hash": plan["plan_hash"], "version": plan["version"]})
        graph = self.c.api.request("GET", path)
        gate = next(n for n in graph["nodes"] if n["node_ref"] == "accept")
        if "gitlab.accept_flow" not in self.c.journal.value["operations"]:
            require(gate["state"] == "awaiting_gate", "flow_was_already_accepted_outside_test")
        self.remaining()
        self.c.mutate("gitlab.accept_flow", "/orchestration/gates/" + gate["id"] + "/approve", {
            "expected_plan_hash": plan["plan_hash"],
            "reason": "Dedicated deployment test workflow executing the user's bounded fixture policy; test " + self.c.qualification})
        self.delivery()

    def delivery(self):
        path = "/orchestration/flows/" + self.c.journal.value["gitlab.flow_id"]

        def delivered():
            graph = self.c.api.request("GET", path)
            story = next(n for n in graph["nodes"] if n["kind"] == "story")
            self.c.journal.record("gitlab.delivery", {k: story.get(k) for k in (
                "id", "state", "attempts", "run_id", "bound_pull_request", "execution_history", "review_history")})
            require(story["state"] not in {"failed", "cancelled", "waived", "skipped"}, "gitlab_delivery_failed")
            return graph if story["state"] == "passed" else None

        graph = poll(delivered, seconds=self.remaining(), interval=20)
        story = next(n for n in graph["nodes"] if n["kind"] == "story")
        history = story.get("execution_history") or {}
        runs = history.get("runs", [])
        require(history.get("history_complete") is True
                and any(r["persona"] in {"developer", "agent-codex-developer"} for r in runs)
                and any(r["persona"] in {"reviewer", "agent-codex-reviewer"} for r in runs),
                "developer_or_reviewer_execution_missing")
        binding = story["bound_pull_request"]
        # Provider identity comes from the engine's actual bound MR, never an MR guessed by title.
        number = binding.get("number", binding.get("pr_number"))
        require(type(number) is int and number > 0, "bound_gitlab_mr_missing")
        mr = self.provider(f"projects/{self.project}/merge_requests/{number}")
        require(mr["state"] == "merged" and mr["source_project_id"] == mr["target_project_id"] == self.project,
                "native_gitlab_merge_not_observed")
        reviews = story.get("review_history") or {}
        require(reviews.get("truncated") is False and any(
            r.get("complete_review") is True and r.get("verdict") == "approve"
            and r.get("reviewed_head_sha") == mr["sha"] and not r.get("failing_checks") and not r.get("findings")
            for r in reviews.get("attempts", [])), "native_review_of_merged_head_unverified")
        sha = mr.get("merge_commit_sha") or mr.get("squash_commit_sha")
        require(re.fullmatch(r"[0-9a-f]{40}", sha or ""), "merge_commit_missing")
        changes = self.provider(f"projects/{self.project}/merge_requests/{number}/diffs?per_page=100")
        allowed = {self.output, ".adp/tasks/" + str(story["issue_ref"]) + ".json"}
        require(changes and len(changes) < 100 and {d["new_path"] for d in changes} <= allowed
                and self.output in {d["new_path"] for d in changes}
                and all(not any(d.get(k) for k in ("deleted_file", "renamed_file", "too_large", "collapsed")) for d in changes),
                "delivered_changes_outside_test_scope")
        value, file = self.file(self.output, sha)
        require(value == self.expected, "independent_merged_artifact_check_failed")
        self.c.journal.record("gitlab.independent_evaluation", {"mr": number, "merge_sha": sha,
                               "file_sha256": file["content_sha256"], "json_exact": True, "diff_scope_exact": True})
        evaluation = next(n for n in graph["nodes"] if n["kind"] == "eval")
        if evaluation["state"] != "passed":
            require(evaluation["state"] == "awaiting_gate", "evaluation_not_ready")
            preview = self.c.api.request("GET", "/orchestration/gates/" + evaluation["id"] + "/execution-preview")
            require(preview["ready"] is True and not preview.get("problems")
                    and preview["evidence"]["plan_hash"] == self.c.journal.value["gitlab.plan"]["hash"],
                    "evaluation_evidence_not_ready")
            self.c.mutate("gitlab.accept_evaluation", "/orchestration/gates/" + evaluation["id"] + "/approve", {
                "expected_plan_hash": self.c.journal.value["gitlab.plan"]["hash"], "execution_preview": preview,
                "reason": "Automated independent fixture evaluation for " + self.c.qualification
                          + ": real Developer/Reviewer merge, exact merged JSON and allowed diff verified."})
        poll(lambda: all(n["state"] == "passed" for n in self.c.api.request("GET", path)["nodes"]), seconds=180)
        self.planner_runs(self.issue()["iid"])
        self.c.journal.record("gitlab.assertions", {"new_aidlc_agent_trigger": True, "four_published_stage_approvals": True,
                               "developer_and_reviewer": True, "merged_change": True, "independent_evaluation": True,
                               "all_nodes_passed": True, "ordinary_ci_runner": "separate_suite"})

    def observe(self):
        # Observation cannot answer another stage or start delivery; use continue for
        # unattempted authorized stages, with the same journal and original IDs.
        self.issue()
        flow = self.c.journal.value.get("gitlab.flow_id")
        if flow:
            nodes = self.c.api.request("GET", "/orchestration/flows/" + flow)["nodes"]
            self.c.journal.record("gitlab.observed_nodes", [{"id": n["id"], "state": n["state"]} for n in nodes])
            require(nodes and all(n["state"] == "passed" for n in nodes), "original_gitlab_flow_not_complete")
        require(self.c.journal.value.get("gitlab.assertions"), "gitlab_acceptance_incomplete_continue_original")

    def cleanup(self):
        # Stop neither someone else's run nor a live flow with unresolved usage.
        # Native accepted policies keep the configured expiry/spend cap in force.
        state = self.c.journal.value
        if "gitlab.issue" not in state["operations"]:
            self.c.journal.record("gitlab.cleanup", "nothing_created")
            return
        issue = self.issue()
        require(state.get("gitlab.assertions"), "gitlab_cleanup_pending_original_flow_requires_settlement")
        def settled():
            budget = self.c.api.request("GET", "/orchestration/flows/" + state["gitlab.flow_id"] + "/budget")
            balance = budget["balance"]
            require(budget["enforcement_enabled"] is True, "flow_budget_enforcement_disabled")
            if budget["accounting_incomplete"] or balance["reserved_usd"] is None or Decimal(str(balance["reserved_usd"])) != 0:
                return None
            require(balance["spent_usd"] is not None and Decimal(str(balance["estimated_spend_usd"])) == 0,
                    "flow_usage_not_fully_measured")
            return budget
        self.c.journal.record("gitlab.settlement", poll(settled, seconds=180))
        if issue["state"] != "closed":
            self.mutation("close_issue", f"projects/{self.project}/issues/{issue['iid']}", {"state_event": "close"}, method="PUT")
        flow = state["gitlab.flow_id"]
        self.c.mutate("gitlab.archive_flow", "/orchestration/flows/" + flow + "/archive",
                      {"reason": "Completed dedicated deployment qualification " + self.c.qualification})
        require(self.issue()["state"] == "closed"
                and self.c.api.request("GET", "/orchestration/flows/" + flow).get("archived_at"),
                "gitlab_cleanup_readback_unconfirmed")
        self.c.journal.record("gitlab.cleanup", "issue_closed_flow_archived_delivery_and_planner_evidence_retained")

    def logout(self):
        require(module("adp_gitlab_auth").main(["logout"]) == 0, "test_gitlab_oauth_revocation_unconfirmed")
