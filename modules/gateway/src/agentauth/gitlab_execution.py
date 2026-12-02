"""Product-owned GitLab developer admission and live authorization.

The deployment binds immutable provider/project IDs and a project Developer
credential. Webhooks cannot select a tenant, Product, ADP Project or credential.
Current Product/team membership is rechecked at bootstrap and every model call.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import select

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.chat_authority import tenant_member_principal
from src.agentauth.grants import AUTHORITY_GATE_DECISION, AUTHORITY_GITLAB_EVENT
from src.gitlab.home_models import ProductGitlabAutomation, ProductGitlabHome
from src.gitlab.homes import desired_members, home_view
from src.products.models import Product, ProductProjectBinding, Project, ProjectRun

GITLAB_PERSONAS = frozenset(
    {
        "aidlc",
        "agent-codex-developer",
        "agent-codex-architect",
        "agent-codex-product",
        "agent-codex-intent-refinement",
        "agent-codex-reviewer",
        "agent-codex-pm",
        "agent-codex-operations",
    }
)


async def resolve_project(db, binding, *, lock=True):
    if not binding.product_id or not binding.adp_project_id or not binding.credential_secret_arn or binding.agent_user_id < 1:
        raise BootstrapRefusedError("GitLab Product binding required")
    query = select(Product).where(Product.tenant_id == binding.tenant_id, Product.id == binding.product_id)
    product = await db.scalar(query.with_for_update() if lock else query)
    project = await db.get(Project, (binding.tenant_id, binding.adp_project_id), populate_existing=True)
    relation = await db.scalar(
        select(ProductProjectBinding).where(
            ProductProjectBinding.tenant_id == binding.tenant_id,
            ProductProjectBinding.product_id == binding.product_id,
            ProductProjectBinding.project_id == binding.adp_project_id,
            ProductProjectBinding.valid_to.is_(None),
        )
    )
    if product is None or project is None or project.archived_at or relation is None:
        raise BootstrapRefusedError("GitLab Product project unavailable")
    if binding.managed:
        automation = await db.get(ProductGitlabAutomation, (binding.tenant_id, binding.product_id), populate_existing=True)
        if automation is None or not automation.enabled or not binding.personas <= set(automation.personas):
            raise BootstrapRefusedError("GitLab Product automation disabled or changed")
    view = await home_view(db, product, binding.instance)
    home = await db.get(ProductGitlabHome, (binding.tenant_id, binding.product_id), populate_existing=True)
    if view["status"] != "ready" or home is None or not binding.repo.startswith(home.full_path + "/"):
        raise BootstrapRefusedError("GitLab Product home unavailable")
    return product, relation, home


async def resolve_product(db, binding, subject: str):
    product, relation, home = await resolve_project(db, binding)
    members = await desired_members(db, product)
    matches = [
        members[login]
        for login, native in home.members.items()
        if str(native) == subject and login in members and members[login]["access_level"] >= 30
    ]
    if len(matches) != 1:
        raise BootstrapRefusedError("Current GitLab Product developer membership required")
    human = await tenant_member_principal(db, binding.tenant_id, matches[0]["subject"])
    return product, relation, human


async def admit_product(db, binding, subject: str, envelope: dict) -> tuple[str, dict]:
    product, relation, human = await resolve_product(db, binding, subject)
    if envelope.get("persona") not in GITLAB_PERSONAS or envelope["persona"] not in binding.personas:
        raise BootstrapRefusedError("GitLab Product persona is not enabled")
    source = envelope.get("source_ref", {})
    issue = source.get("issue")
    if source.get("repo") != binding.repo or type(issue) is not int or issue < 1:
        raise BootstrapRefusedError("GitLab repository or issue binding mismatch")
    if envelope["persona"] == "agent-codex-operations":
        if binding.operations is None or binding.operations.issue != issue or binding.operations.expires_at <= datetime.now(UTC):
            raise BootstrapRefusedError("An unexpired registered GitLab CI recovery scope is required")
    note_id = (envelope.get("payload", {}).get("source") or {}).get("note_id")
    if note_id is not None and (type(note_id) is not int or note_id < 1):
        raise BootstrapRefusedError("GitLab trigger note identity must be a positive integer")
    invocation = envelope["message_id"]
    attribution = dict(
        product_id=product.id, project_id=relation.project_id, owner_user_id=human.id, relationship_revision=relation.relationship_revision
    )
    existing = await db.get(ProjectRun, (binding.tenant_id, invocation))
    if existing is None:
        db.add(ProjectRun(tenant_id=binding.tenant_id, run_id=invocation, **attribution))
    elif any(getattr(existing, key) != value for key, value in attribution.items()):
        raise BootstrapRefusedError("GitLab run attribution conflict")
    # Commit attribution before publishing authority/queue. A failed dispatch
    # can leave an inert attribution; no executable run can lack attribution.
    from src.orchestration.work_admission import enabled as work_claims_enabled

    context = {
        **binding.model_dump(mode="json"),
        "subject": subject,
        "human_id": human.id,
        "relationship_revision": relation.relationship_revision,
        "issue": issue,
        "persona": envelope["persona"],
        "trigger_note_id": note_id,
        **({"work_claim_version": 1} if work_claims_enabled() else {}),
    }
    if source.get("pr") is not None:
        from starlette.concurrency import run_in_threadpool

        if envelope["persona"] != "agent-codex-reviewer" or type(source["pr"]) is not int or source["pr"] != issue:
            raise BootstrapRefusedError("GitLab MR reviewer binding required")
        context["review"] = await run_in_threadpool(review_target, context, source["pr"])
        source["sha"] = context["review"]["expected_head_sha"]
        context["target_kind"] = "merge_request"
        if context["review"].get("review_only"):
            context["work_issue"] = None
        else:
            import re

            owner = re.fullmatch(r"agent/(?:codex-)?issue-([1-9][0-9]*)(?:-[A-Za-z0-9._-]+)?", context["review"]["head_ref"])
            if owner is None:
                raise BootstrapRefusedError("GitLab mutable review story identity unavailable")
            context["work_issue"] = int(owner[1])
    envelope["product_id"], envelope["project_id"] = product.id, relation.project_id
    context["personas"] = sorted(context["personas"])
    await db.commit()
    return human.id, context


async def validate_execution(db, execution: dict, grant) -> dict:
    if grant.authority.kind == AUTHORITY_GATE_DECISION:
        from src.agentauth.engine import validate_engine_authority

        await validate_engine_authority(session=db, execution=execution, grant=grant)
    return await validate_product_execution(db, execution, grant)


async def validate_product_execution(db, execution: dict, grant) -> dict:
    """Product half of authorization; engine callers also prove the live graph."""
    from src.agentauth.root_bindings import RootBinding, root_bindings

    try:
        context = json.loads(execution["gitlab_binding"]["S"])
        raw = {key: context[key] for key in RootBinding.model_fields if key in context}
        binding = RootBinding.model_validate(raw)
        rooted = grant.authority.kind == AUTHORITY_GITLAB_EVENT and grant.authority.human_id == context["human_id"]
        governed = (
            grant.authority.kind == AUTHORITY_GATE_DECISION
            and grant.authority.human_id == context.get("authority_human_id")
            and grant.flow_id == context.get("flow_id")
            and execution.get("orchestration_node_id") == {"S": context.get("node_id")}
            and execution.get("orchestration_node_attempt") == {"N": str(context.get("node_attempt"))}
        )
        current_bindings = root_bindings()
        current = binding if binding in current_bindings else None
        if current is None and binding.managed:
            # Changing the allowed selection need not interrupt another persona's
            # running job. Credential, identity and any operations scope stay exact.
            identity_fields = tuple(key for key in RootBinding.model_fields if key != "personas")
            matches = [
                candidate for candidate in current_bindings if all(getattr(candidate, key) == getattr(binding, key) for key in identity_fields)
            ]
            if len(matches) == 1:
                current = matches[0]
        if current is None and not binding.managed:
            from src.agentauth.root_bindings import _registered_document

            # Adoption retains the original bot/token for already signed runs.
            # Only a still-registered static context can use this transition;
            # all current Product and persona controls use the managed binding.
            if binding in root_bindings(_registered_document()):
                identity_fields = (
                    "source",
                    "producer_role",
                    "tenant_id",
                    "instance",
                    "project_id",
                    "repo",
                    "product_id",
                    "adp_project_id",
                    "agent_user_id",
                )
                matches = [
                    candidate
                    for candidate in current_bindings
                    if candidate.managed and all(getattr(candidate, key) == getattr(binding, key) for key in identity_fields)
                ]
                if len(matches) == 1:
                    current = matches[0]
        if current is None or not (rooted or governed):
            raise ValueError()
        persona = execution.get("persona", {}).get("S")
        if (
            persona not in GITLAB_PERSONAS
            or persona not in binding.personas
            or persona not in current.personas
            or persona != context.get("persona", "agent-codex-developer")
        ):
            raise ValueError()
        if grant.tenant_id != binding.tenant_id or grant.repo_scope != frozenset({binding.repo}):
            raise ValueError()
        _, relation, human = await resolve_product(db, current, context["subject"])
        if human.id != context["human_id"] or relation.relationship_revision != context["relationship_revision"]:
            raise ValueError()
        run = await db.get(ProjectRun, (binding.tenant_id, execution["invocation_id"]["S"]))
        if run is None or (run.product_id, run.project_id, run.owner_user_id, run.relationship_revision) != (
            binding.product_id,
            binding.adp_project_id,
            human.id,
            relation.relationship_revision,
        ):
            raise ValueError()
        return context
    except (KeyError, ValueError, TypeError):
        raise BootstrapRefusedError("GitLab Product authority refused") from None


def project_credential(context: dict) -> dict:
    """Only a deployment-owned project bot secret, never the instance admin key."""
    import boto3
    import httpx

    secret = boto3.client("secretsmanager").get_secret_value(SecretId=context["credential_secret_arn"])
    value = json.loads(secret["SecretString"])
    if (
        value.get("instance") != context["instance"]
        or value.get("project_id") != context["project_id"]
        or value.get("access_level") != 30
        or not value.get("token")
        or datetime.fromisoformat(value["expires_at"].replace("Z", "+00:00")) <= datetime.now(UTC)
    ):
        raise BootstrapRefusedError("GitLab project credential unavailable")
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        user_response = client.get(f"{context['instance']}/api/v4/user", headers={"PRIVATE-TOKEN": value["token"]})
        if user_response.status_code != 200 or user_response.json().get("id") != context["agent_user_id"] or user_response.json().get("is_admin"):
            raise BootstrapRefusedError("GitLab project bot identity refused")
        response = client.get(f"{context['instance']}/api/v4/projects/{context['project_id']}", headers={"PRIVATE-TOKEN": value["token"]})
    if response.status_code != 200:
        raise BootstrapRefusedError("GitLab project credential refused")
    project = response.json()
    if (
        project.get("id") != context["project_id"]
        or project.get("path_with_namespace") != context["repo"]
        or project.get("archived")
        or not project.get("default_branch")
    ):
        raise BootstrapRefusedError("GitLab project identity changed")
    return {
        "instance": context["instance"],
        "project_id": context["project_id"],
        "repository": context["repo"],
        "issue": context["issue"],
        "persona": context.get("persona", "agent-codex-developer"),
        "target_kind": context.get("target_kind", "issue"),
        **({"operations": context["operations"]} if context.get("operations") and context.get("persona") == "agent-codex-operations" else {}),
        **({"review": context["review"]} if "review" in context else {}),
        **({"implementation": context["implementation"]} if "implementation" in context else {}),
        "default_branch": project["default_branch"],
        "product_id": context["product_id"],
        "adp_project_id": context["adp_project_id"],
        "token": value["token"],
        "expires_at": value["expires_at"],
    }


def review_target(context: dict, number: int) -> dict:
    """Bind a human MR mention; only agent branches permit repair and merge."""
    import re

    import httpx

    credential = project_credential(context)
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        response = client.get(
            f"{context['instance']}/api/v4/projects/{context['project_id']}/merge_requests/{number}",
            headers={"PRIVATE-TOKEN": credential["token"]},
        )
    if response.status_code != 200:
        raise BootstrapRefusedError("GitLab review target unavailable")
    mr = response.json()
    if (
        mr.get("iid") != number
        or mr.get("state") != "opened"
        or any(mr.get(key) != context["project_id"] for key in ("project_id", "source_project_id", "target_project_id"))
        or not isinstance(mr.get("source_branch"), str)
        or not mr["source_branch"]
        or not re.fullmatch(r"[a-f0-9]{40}", mr.get("sha", ""))
        or not mr.get("target_branch")
    ):
        raise BootstrapRefusedError("GitLab review requires an open same-project MR")
    read_only = {}
    if not re.fullmatch(r"agent/(?:codex-)?issue-[1-9][0-9]*(?:-[A-Za-z0-9._-]+)?", mr["source_branch"]):
        from urllib.parse import quote

        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            response = client.get(
                f"{context['instance']}/api/v4/projects/{context['project_id']}/repository/branches/{quote(mr['target_branch'], safe='')}",
                headers={"PRIVATE-TOKEN": credential["token"]},
            )
        branch = response.json() if response.status_code == 200 else {}
        sha = branch.get("commit", {}).get("id", "")
        if branch.get("name") != mr["target_branch"] or not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise BootstrapRefusedError("GitLab review base unavailable")
        read_only = {"review_only": {"base_sha": sha, "merged": False, "merge_sha": None}}
    return {
        **read_only,
        "number": number,
        "head_ref": mr["source_branch"],
        "base_ref": mr["target_branch"],
        "expected_head_sha": mr["sha"],
        "html_url": f"{context['instance']}/{context['repo']}/-/merge_requests/{number}",
    }
