"""Resumable GitLab AI-DLC host. Models propose; humans approve; host publishes.

A verified trigger note must name the exact stage artifact digest. Each push is
fast-forward only so concurrent invocations cannot overwrite a winning stage.
Registration stays on the existing operator-plane inert-draft endpoint.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import subprocess

from lib import flow_authoring, engine_registration
from lib.status_gateway_client import _post_bytes

STAGES = ("intent-capture", "requirements-analysis", "delivery-planning", "loop-proposal")


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def broker(operation, **kwargs):
    return _post_bytes(
        "/gitlab/authoring",
        encoded({"operation": operation, **kwargs}),
        content_type="application/json",
        timeout_seconds=180,
        max_response_bytes=512 * 1024,
    )


def profile_context():
    return _post_bytes(
        "/flow-authoring-context",
        b"{}",
        content_type="application/json",
        timeout_seconds=60,
        max_response_bytes=512 * 1024,
    )


def git(workspace, env, *args):
    result = subprocess.run(
        ["git", *args], cwd=workspace, env=env, capture_output=True, timeout=180
    )
    if result.returncode:
        raise RuntimeError(f"AI-DLC git {args[0]} failed; retry from the retained planning branch")
    return result.stdout.decode(errors="replace").strip()


def persist(workspace, env, state):
    space = workspace / "aidlc" / "spaces" / f"issue-{env['ISSUE_NUMBER']}"
    # Never follow a repository-provided symlink for a host artifact write.
    for path in [space, *space.parents]:
        if path == workspace.parent:
            break
        if path.is_symlink():
            raise RuntimeError("AI-DLC artifact directory cannot be a symlink")
    space.mkdir(parents=True, exist_ok=True)
    path = space / "gitlab-state.json"
    if path.is_symlink():
        raise RuntimeError("AI-DLC state cannot be a symlink")
    path.write_text(json.dumps(state, indent=2) + "\n")
    if state["stage"] == "loop-proposal":
        artifact = engine_registration.proposal_artifact_path(workspace, int(env["ISSUE_NUMBER"]))
        for item in (artifact.parent.parent, artifact.parent, artifact):
            if item.is_symlink():
                raise RuntimeError("AI-DLC proposal cannot be a symlink")
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps(state["proposal"], indent=2) + "\n")
    relative = str(space.relative_to(workspace))
    git(workspace, env, "add", "--", relative)
    if git(workspace, env, "diff", "--cached", "--name-only"):
        git(
            workspace,
            env,
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-m",
            f"AI-DLC: review {state['stage']}",
        )
    git(workspace, env, "-c", "core.hooksPath=/dev/null", "push", "origin", "HEAD")


def validate_stage(value, stage, repositories):
    if not isinstance(value, dict) or set(value) != {
        "report",
        "questions",
        "stories",
        "execution_bounds",
    }:
        raise ValueError("Invalid planning stage output")
    if not isinstance(value["report"], str) or not 0 < len(value["report"]) <= 24000:
        raise ValueError("Planning report missing or oversized")
    if (
        not isinstance(value["questions"], list)
        or len(value["questions"]) > 10
        or any(not isinstance(q, str) or not 0 < len(q) <= 500 for q in value["questions"])
    ):
        raise ValueError("Invalid prerequisite questions")
    if value["execution_bounds"] is not None or not value["questions"]:
        validate_bounds(value["execution_bounds"])
    stories = value["stories"]
    if (
        not isinstance(stories, list)
        or len(stories) > 20
        or (stage == "delivery-planning" and not stories and not value["questions"])
    ):
        raise ValueError("Delivery planning needs at least one story")
    keys = set()
    for story in stories:
        if not isinstance(story, dict) or set(story) != {
            "key",
            "repository",
            "title",
            "description",
            "depends_on",
        }:
            raise ValueError("Invalid story fields")
        key = story["key"]
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", key)
            or key == "eval"
            or key in keys
        ):
            raise ValueError("Story keys must be distinct")
        keys.add(key)
        if story["repository"] not in repositories:
            raise ValueError("Story repository is outside the Product's current GitLab connections")
        for field, bound in [("title", 200), ("description", 6000)]:
            if not isinstance(story[field], str) or not 0 < len(story[field].encode()) <= bound:
                raise ValueError(f"Invalid story {field}")
    parents = {}
    for story in stories:
        deps = story["depends_on"]
        if (
            not isinstance(deps, list)
            or any(not isinstance(d, str) or d not in keys for d in deps)
            or len(set(deps)) != len(deps)
        ):
            raise ValueError("Story dependencies must name distinct planned stories")
        parents[story["key"]] = set(deps)
    while parents:
        ready = {key for key, deps in parents.items() if not deps}
        if not ready:
            raise ValueError("Story dependencies form a cycle")
        parents = {key: deps - ready for key, deps in parents.items() if key not in ready}


def budget_limit(profile):
    budget = profile.get("project_budget", {})
    if budget.get("accounting_status") not in {"current", "pending"}:
        raise ValueError("Current Project accounting is required before proposing spend")
    available = budget.get("available_usd")
    if available is None and budget.get("budget_usd") is not None:
        raise ValueError("Capped Project headroom is unavailable")
    limit = (
        min(Decimal("600"), Decimal(str(available))) if available is not None else Decimal("600")
    )
    if not limit.is_finite() or limit <= 0:
        raise ValueError("Project has no available planning budget")
    return str(limit)


def validate_bounds(bounds):
    if not isinstance(bounds, dict) or set(bounds) != {"max_spend_usd", "expires_at"}:
        raise ValueError("Planning needs explicit execution bounds; revise the artifact")
    spend, expiry = bounds["max_spend_usd"], bounds["expires_at"]
    if (
        not isinstance(spend, str)
        or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?", spend)
        or Decimal(spend) <= 0
    ):
        raise ValueError("Execution spend must be a finite positive decimal string")
    if not isinstance(expiry, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        expiry,
    ):
        raise ValueError("Execution expiry must be a UTC timestamp")
    try:
        timestamp = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Execution expiry must be a UTC timestamp") from None
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("Execution expiry must be a UTC timestamp")
    now = datetime.now(timezone.utc)
    if timestamp <= now:
        raise ValueError(
            "Reviewed execution bounds expired; revise the artifact to review a new expiry"
        )
    if timestamp > now + timedelta(days=14):
        raise ValueError("Execution expiry exceeds the 14-day limit")
    return Decimal(spend), timestamp


def current_bounds(bounds, profile):
    spend, _ = validate_bounds(bounds)
    if spend > Decimal(budget_limit(profile)):
        raise ValueError("Reviewed flow exceeds current Project headroom; revise the plan")


def reviewed_bounds(state):
    plan = state.get("approved_plan", {}) if state["stage"] == "loop-proposal" else state
    bounds = plan.get("execution_bounds")
    if bounds is None:
        raise ValueError(
            "Saved planning artifact lacks reviewed execution bounds. Committed work is retained; use "
            f"@agent-aidlc revise {state['stage']} {digest(state)} <spend cap and UTC expiry>"
        )
    return bounds


def default_bounds(profile):
    # Suggestions are inputs to an explicit artifact review, never emission defaults.
    try:
        spend = budget_limit(profile)
    except ValueError:
        return None
    return {
        "max_spend_usd": spend,
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=14)).isoformat(),
    }


def proposal(context, plan, publications, epic, tenant):
    instance_key = hashlib.sha256(context["instance"].encode()).hexdigest()[:10]
    slug = f"aidlc-gl-{instance_key}-{context['repository_id']}-issue-{context['issue']['iid']}"
    prefix = f"{slug}/epic-{epic['number']}/wave-1/"
    repositories = {r["repository"]: r for r in context["repositories"]}
    nodes, edges = [], []
    for story in plan["stories"]:
        repo = repositories[story["repository"]]
        nodes.append(
            {
                "address": prefix + story["key"],
                "kind": "story",
                "title": story["title"],
                "issue_ref": str(publications[story["key"]]["number"]),
                "repository_identity": repo["repository"],
                "provider_repository_id": repo["project_id"],
                "repository_connection": {
                    "provider": "gitlab",
                    "instance": repo["instance"],
                    "project_id": repo["project_id"],
                },
                "executor": {
                    "schema_version": 1,
                    "kind": "agent",
                    "role": "develop",
                    "persona": "agent-codex-developer",
                },
                "delivery_mode": "code_only",
                "evidence_expectations": ["verified-merge"],
                "required_inputs": [
                    {"name": key, "source": "node:" + prefix + key} for key in story["depends_on"]
                ],
            }
        )
        edges.extend(
            {"from_address": prefix + key, "to_address": prefix + story["key"]}
            for key in story["depends_on"]
        )
        edges.append({"from_address": prefix + story["key"], "to_address": prefix + "eval"})
    nodes.append(
        {
            "address": prefix + "eval",
            "kind": "eval",
            "title": "Human review of delivered code against approved requirements",
            "issue_ref": str(publications["eval"]["number"]),
            "repository_identity": context["repository"],
            "provider_repository_id": context["repository_id"],
            "repository_connection": {
                "provider": "gitlab",
                "instance": context["instance"],
                "project_id": context["repository_id"],
            },
        }
    )
    policy = json.loads((flow_authoring.shared_helpers() / "policy.default.json").read_text())
    policy.update(
        org_id=tenant,
        repository_ids=sorted({context["repository"], *(s["repository"] for s in plan["stories"])}),
        evaluation_acceptance={prefix + "eval": "human"},
        expires_at=plan["execution_bounds"]["expires_at"],
    )
    policy["limits"]["max_spend_usd"] = plan["execution_bounds"]["max_spend_usd"]
    return {
        "flow_slug": slug,
        "title": context["issue"]["title"][:200],
        "org_id": tenant,
        "product_id": context["product_id"],
        "project_id": context["project_id"],
        "spec_revision": digest(plan),
        "intent_ref": str(context["issue"]["iid"]),
        "origin_ref": {
            "provider": "gitlab",
            "instance": context["instance"],
            "repository": context["repository"],
            "repository_id": context["repository_id"],
            "project_id": context["repository_id"],
            "issue_number": context["issue"]["iid"],
        },
        "nodes": nodes,
        "edges": edges,
        "proposed_execution_policy": policy,
    }


def repository_snapshot(workspace, env):
    """Bounded tracked text only: no credentials, git internals or local settings."""
    names = [
        name
        for name in git(workspace, env, "ls-tree", "-rz", "--name-only", "HEAD").split("\0")
        if name
    ]
    chosen = [
        name
        for name in names
        if Path(name).suffix.lower() in {".md", ".py", ".ts", ".tsx", ".js", ".go", ".rs", ".java"}
        and not any(
            part.startswith(".") or part in {"node_modules", "vendor", "aidlc"}
            for part in Path(name).parts
        )
    ]
    result, remaining = [], 120000
    for name in sorted(chosen, key=lambda n: (0 if "readme" in n.lower() else 1, len(n), n)):
        if remaining <= 0:
            break
        # Reading the git object avoids symlinks and untracked host files.
        body = git(workspace, env, "show", f"HEAD:{name}")[: min(10000, remaining)]
        result.append({"path": name, "excerpt": body})
        remaining -= len(body)
    return {"tracked_files": names[:2000], "excerpts": result, "bounded_snapshot": True}


def run(workspace, env, generate):
    workspace = Path(workspace)
    context = broker("context")
    if context["issue"]["state"] != "opened":
        raise ValueError("AI-DLC intent is closed")
    profile = profile_context()
    resolved = profile.get("repository_context", {})
    if (
        resolved.get("status") != "resolved"
        or resolved["product"]["id"] != context["product_id"]
        or resolved["project"]["id"] != context["project_id"]
    ):
        raise ValueError("AI-DLC Product profile no longer matches the launch")
    state_path = (
        workspace / "aidlc" / "spaces" / f"issue-{context['issue']['iid']}" / "gitlab-state.json"
    )
    relative = str(state_path.relative_to(workspace))
    # git object reads do not follow a malicious repository symlink.
    tracked = relative in git(workspace, env, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    state = json.loads(git(workspace, env, "show", "HEAD:" + relative)) if tracked else None
    trigger = context.get("trigger") or {}
    body = trigger.get("body", "").strip()
    stage, feedback = STAGES[0], ""
    advancing = False
    if state:
        stage = state["stage"]
        if stage not in STAGES:
            raise ValueError("Unknown saved AI-DLC stage")
        fingerprint = digest(state)
        approval = body == f"@agent-aidlc approve {stage} {fingerprint}"
        revision = re.fullmatch(
            r"@agent-aidlc revise " + re.escape(stage + " " + fingerprint) + r"\s+([\s\S]+)", body
        )
        if approval and not state.get("questions"):
            bounds = reviewed_bounds(state)
            current_bounds(bounds, profile)
            advancing = True
            if stage == "loop-proposal":
                policy = state["proposal"]["proposed_execution_policy"]
                if (
                    policy["limits"]["max_spend_usd"] != bounds["max_spend_usd"]
                    or policy["expires_at"] != bounds["expires_at"]
                ):
                    raise ValueError(
                        "Proposal differs from reviewed execution bounds; revise the plan"
                    )
                evaluation = [node for node in state["proposal"]["nodes"] if node["kind"] == "eval"]
                if (
                    len(evaluation) != 1
                    or any(
                        evaluation[0].get(key) != value
                        for key, value in {
                            "repository_identity": context["repository"],
                            "provider_repository_id": context["repository_id"],
                            "repository_connection": {
                                "provider": "gitlab",
                                "instance": context["instance"],
                                "project_id": context["repository_id"],
                            },
                        }.items()
                    )
                    or not re.fullmatch(r"[1-9][0-9]*", str(evaluation[0].get("issue_ref", "")))
                ):
                    raise ValueError(
                        "Proposal lacks its human evaluation issue binding; revise the plan"
                    )
                # Restore exactly the reviewed document; no defaults or new IDs on retry.
                persist(workspace, env, state)
                receipt = engine_registration.register_loop_proposal(
                    work_dir=workspace, issue=context["issue"]["iid"]
                )
                return broker(
                    "note",
                    key="registered:" + fingerprint,
                    description=f"AI-DLC draft registered: `{receipt['flow_id']}` (version {receipt['plan_version']}). It is inert and requires owner acceptance in ADP before execution.",
                )["url"]
            stage = STAGES[STAGES.index(stage) + 1]
        elif revision:
            stage = "delivery-planning" if stage == "loop-proposal" else stage
            feedback = revision[1]
        else:
            return gate(context, state)
    if stage == "loop-proposal":
        validate_stage(
            {key: state[key] for key in ("report", "questions", "stories", "execution_bounds")},
            "delivery-planning",
            {r["repository"] for r in context["repositories"]},
        )
        revision_key = digest(state)
        epic = broker(
            "publish",
            key="epic",
            title=context["issue"]["title"][:200],
            description=f"AI-DLC delivery planning for {context['repository']}#{context['issue']['iid']}.",
        )
        publications = {}
        for story in state["stories"]:
            target = next(
                r for r in context["repositories"] if r["repository"] == story["repository"]
            )
            key = revision_key + ":" + story["key"]
            publications[story["key"]] = broker(
                "publish",
                project_id=target["project_id"],
                key=key,
                title=story["title"],
                description=story["description"],
            )
            broker(
                "link",
                project_id=target["project_id"],
                key=key,
                parent=epic["number"],
                issue=publications[story["key"]]["number"],
            )
        approved_commit = git(workspace, env, "log", "-1", "--format=%H", "--", relative)
        approved_url = (
            f"{context['instance']}/{context['repository']}/-/blob/{approved_commit}/{relative}"
        )
        publications["eval"] = broker(
            "publish",
            key=revision_key + ":eval",
            title="Human review of delivered code against approved requirements",
            description=(
                f"Verify delivered code against the [approved delivery plan]({approved_url}) "
                f"(artifact `{revision_key}`). Record independent verification of the merged revisions "
                "and acceptance criteria before the Product owner accepts this evaluation in ADP. "
                "This issue does not authorize deployment or machine evaluation.\n\nStories:\n"
                + "\n".join(f"- {publications[story['key']]['url']}" for story in state["stories"])
            ),
        )
        broker(
            "link",
            key=revision_key + ":eval",
            parent=epic["number"],
            issue=publications["eval"]["number"],
        )
        document = proposal(context, state, publications, epic, env["ADP_TENANT_ID"])
        flow_authoring.check(document)
        flow_authoring.preview_document(document)
        state = {
            "stage": stage,
            "proposal": document,
            "questions": [],
            "report": "Review the published stories, repository scope and finite execution policy. Delivery ends at verified code merges; evaluation is human. GitLab deployment is not included.",
            "approved_plan": state,
            "approval_note": trigger["id"],
            "publications": publications,
        }
    else:
        reference = (
            Path(__file__).resolve().parents[1]
            / "skills"
            / "aidlc-emit-issues"
            / "references"
            / "gitlab.md"
        )
        if not reference.exists():
            reference = (
                Path(__file__).resolve().parents[2]
                / "skills"
                / "aidlc-emit-issues"
                / "references"
                / "gitlab.md"
            )
        prompt = (
            reference.read_text()
            + "\n\n"
            + json.dumps(
                {
                    "stage": stage,
                    "intent": context["issue"],
                    "repositories": context["repositories"],
                    "product_profile": profile,
                    "previous_stage": state,
                    "reviewed_execution_bounds": reviewed_bounds(state) if advancing else None,
                    "execution_bounds_defaults": default_bounds(profile) if state is None else None,
                    "feedback": feedback,
                    "repository": repository_snapshot(workspace, env),
                }
            )
        )
        value = generate(prompt)
        validate_stage(value, stage, {r["repository"] for r in context["repositories"]})
        if advancing and value["execution_bounds"] != reviewed_bounds(state):
            raise ValueError(
                "Planning stage changed reviewed execution bounds; use a revision gate"
            )
        state = {
            "stage": stage,
            **value,
            "previous_stage": state,
            "trigger_note": trigger.get("id"),
        }
    persist(workspace, env, state)
    return gate(context, state)


def gate(context, state):
    fingerprint = digest(state)
    branch = f"agent/aidlc-issue-{context['issue']['iid']}"
    url = f"{context['instance']}/{context['repository']}/-/blob/{branch}/aidlc/spaces/issue-{context['issue']['iid']}/gitlab-state.json"
    questions = "\n".join("- " + q for q in state.get("questions", []))
    excerpt = state["report"].encode()[:2500].decode(errors="ignore")
    questions = questions.encode()[:2500].decode(errors="ignore")
    text = f"AI-DLC **{state['stage']}** is ready for review. [Full planning artifact]({url})\n\n{excerpt}\n\n"
    plan = state.get("approved_plan", {}) if state["stage"] == "loop-proposal" else state
    bounds = plan.get("execution_bounds")
    if bounds:
        text += f"Execution bounds for review: **USD {bounds['max_spend_usd']}**, expires **{bounds['expires_at']}**.\n\n"
        try:
            validate_bounds(bounds)
        except ValueError as error:
            questions = "\n".join(filter(None, (questions, str(error))))
    elif not questions:
        questions = "This saved artifact needs explicit spend and UTC expiry bounds. Use the revision command below; committed work is retained."
    if questions:
        text += f"Resolve these prerequisites before proceeding:\n{questions}\n\n"
    else:
        text += f"Approve this exact artifact with:\n`@agent-aidlc approve {state['stage']} {fingerprint}`\n\n"
    text += f"To supply answers or request changes:\n`@agent-aidlc revise {state['stage']} {fingerprint} <answers or changes>`"
    return broker("note", key="gate:" + fingerprint, description=text)["url"]
