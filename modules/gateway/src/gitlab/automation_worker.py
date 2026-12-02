"""Repository discovery and reconciliation within the Product home worker's lock."""

import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from sqlalchemy import select

from src.agentauth.root_bindings import RootBinding
from src.gitlab import automation_registry as registry
from src.gitlab.admin_client import ProvisioningError
from src.gitlab.automation_config import DEFAULT_PERSONAS, active_base_project
from src.gitlab.automation_credentials import CredentialStore, repository_credential
from src.gitlab.home_models import ProductGitlabAutomation
from src.products.models import ProductProjectBinding, Project
from src.shared.models.base import utcnow


@dataclass(frozen=True)
class RepositoryBotBoundary:
    """A verified native membership to retain; never an agent root binding."""

    project_id: int
    repo: str
    agent_user_id: int


class RepositoryAutomation:
    def __init__(self, static_bindings, store=None):
        self.static = static_bindings
        self.store = store or CredentialStore()
        self.pending = []
        self.managed_ids = set()
        self.prepared_bots = []

    async def prepare(self, db, admin, product, home):
        self.pending = []
        self.prepared_bots = []
        config = await db.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
        configured = bool(os.getenv("ADP_GITLAB_AUTOMATION_TABLE"))
        registrations = await asyncio.to_thread(registry.bindings, include_pending=True, refresh=True) if configured else []
        old = [b for b in registrations if b.product_id == product.id and b.tenant_id == product.tenant_id]
        self.managed_ids = {(binding.instance, binding.project_id) for binding in old}
        inactive = product.archived_at or product.lifecycle_status == "retired"
        if config is not None and config.credential_preparation_project_id is not None and not inactive:
            if config.enabled:
                raise ProvisioningError("credential_preparation_conflict")
            self.prepared_bots = await self.prepare_credentials(db, admin, product, home, config, registrations)
            return []
        # Credential preparation can run before ordinary automation is wired.
        # Its explicit owner intent must not enroll other Products or publish
        # registrations, even when the normal reconciler scans all Products.
        if not configured:
            return []
        if config is None and not inactive:
            base = await active_base_project(db, product)
            if not base:
                raise ProvisioningError("active_base_project_required")
            # The Product lock held by the home worker also serializes settings
            # edits. Only missing settings receive defaults; never undo a pause.
            config = ProductGitlabAutomation(
                tenant_id=product.tenant_id,
                product_id=product.id,
                default_project_id=base,
                enabled=True,
                personas=sorted(DEFAULT_PERSONAS),
                updated_by="system:gitlab-home-reconciler",
            )
            db.add(config)
            await db.flush()
        if config is None or not config.enabled or inactive:
            for binding in old:
                await asyncio.to_thread(registry.deactivate, binding)
            if config is not None:
                config.status, config.checked_at = "disabled", utcnow()
            return []
        hook_url = os.environ["ADP_GITLAB_AUTOMATION_WEBHOOK_URL"]
        hook = urlsplit(hook_url)
        if hook.scheme != "https" or not hook.hostname or hook.username or hook.password or hook.fragment or hook.query:
            raise ProvisioningError("webhook_endpoint_not_configured")
        projects = await admin.pages(f"groups/{home.group_id}/projects", include_subgroups="true", with_shared="false")
        project_ids, result, summary = set(), [], []
        for project in projects:
            project_id = project["id"]
            if type(project_id) is not int or project_id < 1 or not project["path_with_namespace"].startswith(home.full_path + "/"):
                raise ProvisioningError("repository_outside_product")
            # Verify current details rather than trusting a possibly stale group page.
            details = await admin.request("GET", f"projects/{project_id}")
            if details.get("archived"):
                continue
            if details["path_with_namespace"] != project["path_with_namespace"]:
                raise ProvisioningError("repository_identity_changed")
            if details.get("visibility") != "private":
                await admin.request("PUT", f"projects/{project_id}", json={"visibility": "private"})
            matches = [b for b in [*old, *self.static] if b.source == "gitlab" and b.instance == home.instance_url and b.project_id == project_id]
            if any(b.product_id != product.id or b.tenant_id != product.tenant_id or b.repo != project["path_with_namespace"] for b in matches):
                raise ProvisioningError("registered_product_conflict")
            existing = next((b for b in matches if b.managed), matches[0] if matches else None)
            adp_project = existing.adp_project_id if existing else config.default_project_id
            relation = await db.scalar(
                select(ProductProjectBinding)
                .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
                .where(
                    ProductProjectBinding.tenant_id == product.tenant_id,
                    ProductProjectBinding.product_id == product.id,
                    ProductProjectBinding.project_id == adp_project,
                    ProductProjectBinding.valid_to.is_(None),
                    Project.archived_at.is_(None),
                )
            )
            if relation is None:
                raise ProvisioningError("active_project_mapping_required")
            arn, credential = await repository_credential(admin, self.store, product, project, existing)
            binding = RootBinding(
                source="gitlab",
                managed=True,
                producer_role=os.environ["ADP_GITLAB_AUTOMATION_PRODUCER_ROLE"],
                tenant_id=product.tenant_id,
                instance=home.instance_url,
                project_id=project_id,
                repo=project["path_with_namespace"],
                product_id=product.id,
                adp_project_id=adp_project,
                credential_secret_arn=arn,
                agent_user_id=credential["user_id"],
                personas=config.personas,
            )
            # Reject inconsistent static ownership before publishing anything.
            registry.merge(self.static, [binding])
            await asyncio.to_thread(registry.publish, binding, credential["webhook_token"], active=False)
            hooks = await admin.pages(f"projects/{project_id}/hooks")
            matching = [h for h in hooks if h["url"] == hook_url]
            if len(matching) > 1:
                raise ProvisioningError("duplicate_project_webhook")
            fields = {
                "url": hook_url,
                "token": credential["webhook_token"],
                "issues_events": True,
                "note_events": True,
                "push_events": False,
                "merge_requests_events": False,
                "enable_ssl_verification": True,
            }
            await admin.request(
                "PUT" if matching else "POST", f"projects/{project_id}/hooks" + (f"/{matching[0]['id']}" if matching else ""), json=fields
            )
            verified = [h for h in await admin.pages(f"projects/{project_id}/hooks") if h["url"] == hook_url]
            if len(verified) != 1 or any(verified[0].get(key) != value for key, value in fields.items() if key != "token"):
                raise ProvisioningError("webhook_not_verified")
            project_ids.add(project_id)
            result.append(binding)
            self.pending.append((binding, credential["webhook_token"]))
            summary.append(
                {
                    "project_id": project_id,
                    "repository": binding.repo,
                    "adp_project_id": adp_project,
                    "status": "ready",
                    "credential_expires_at": credential["expires_at"],
                }
            )
        for binding in old:
            if binding.project_id not in project_ids:
                await asyncio.to_thread(registry.deactivate, binding)
        config.repositories, config.error_code = summary, None
        config.status, config.checked_at = "ready", utcnow()
        return result

    async def prepare_credentials(self, db, admin, product, home, config, old):
        """Prepare one owned bot; the result retains native membership only.

        No registry publish/deactivate, hook create/update or lease appears in
        this branch. The Product row lock is held by the existing home worker.
        """
        project_id = config.credential_preparation_project_id
        if type(project_id) is not int or project_id < 1:
            raise ProvisioningError("credential_preparation_conflict")
        # Discovery proves this is a descendant of the exact owned home, not a
        # caller-selected similarly named repository in another namespace.
        projects = await admin.pages(f"groups/{home.group_id}/projects", include_subgroups="true", with_shared="false")
        matches = [project for project in projects if project.get("id") == project_id]
        if len(matches) != 1 or not matches[0].get("path_with_namespace", "").startswith(home.full_path + "/"):
            raise ProvisioningError("repository_outside_product")
        project = matches[0]
        existing = [b for b in [*old, *self.static] if b.source == "gitlab" and b.instance == home.instance_url and b.project_id == project_id]
        if existing:
            # A preparation never adopts or deactivates an existing registration,
            # including pending/expired ones. It owns only its prepared bot.
            raise ProvisioningError("registered_product_conflict")
        relation = await db.scalar(
            select(ProductProjectBinding)
            .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
            .where(
                ProductProjectBinding.tenant_id == product.tenant_id,
                ProductProjectBinding.product_id == product.id,
                ProductProjectBinding.project_id == config.default_project_id,
                ProductProjectBinding.valid_to.is_(None),
                Project.archived_at.is_(None),
            )
        )
        if relation is None:
            raise ProvisioningError("active_project_mapping_required")

        async def verify_native(*, require_no_hooks):
            details = await admin.request("GET", f"projects/{project_id}")
            if (
                details.get("id") != project_id
                or details.get("path_with_namespace") != project["path_with_namespace"]
                or details.get("archived")
                or details.get("visibility") != "private"
            ):
                raise ProvisioningError("repository_identity_changed")
            if require_no_hooks:
                hooks = await admin.pages(f"projects/{project_id}/hooks")
                # An absent/unknown flag is not proof that a hook ignores notes.
                if any(hook.get("note_events") is not False for hook in hooks):
                    raise ProvisioningError("credential_preparation_hook_conflict")

        def binding_for(summary):
            if (
                summary.get("project_id") != project_id
                or summary.get("repository") != project["path_with_namespace"]
                or type(summary.get("agent_user_id")) is not int
                or summary["agent_user_id"] < 1
                or not isinstance(summary.get("credential_secret_arn"), str)
                or not summary["credential_secret_arn"].startswith("arn:aws:secretsmanager:")
            ):
                raise ProvisioningError("credential_ownership_conflict")
            return RepositoryBotBoundary(project_id=project_id, repo=project["path_with_namespace"], agent_user_id=summary["agent_user_id"])

        async def verify_bot(binding):
            user = await admin.request("GET", f"users/{binding.agent_user_id}")
            if (
                user.get("id") != binding.agent_user_id
                or user.get("is_admin") is not False
                or not (user.get("bot") is True or user.get("user_type") == "project_bot")
                or user.get("state") != "active"
            ):
                raise ProvisioningError("developer_bot_identity_not_verified")
            await admin.project_bot_scope(binding.agent_user_id, project_id)

        if config.repositories:
            if len(config.repositories) != 1:
                raise ProvisioningError("credential_ownership_conflict")
            summary = config.repositories[0]
            binding = binding_for(summary)
            await verify_native(require_no_hooks=False)
            await verify_bot(binding)
            try:
                expiry = datetime.fromisoformat(summary["credential_expires_at"].replace("Z", "+00:00"))
                if expiry.tzinfo is None:
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise ProvisioningError("credential_ownership_conflict") from None
            # No secret read, token renewal or webhook operation here. A fixture
            # may now own a hook; its existence must not break Product readiness.
            config.status = "credentials_ready" if expiry > datetime.now(UTC) else "credentials_expired"
            config.repositories = [{**summary, "status": config.status}]
            config.checked_at, config.error_code = utcnow(), None
            return [binding]

        await verify_native(require_no_hooks=True)  # immediately before provider effects
        arn, credential = await repository_credential(admin, self.store, product, project)
        # Construct this whitelist; never persist the credential/token dictionary.
        summary = {
            "project_id": project_id,
            "repository": project["path_with_namespace"],
            "agent_user_id": credential["user_id"],
            "credential_secret_arn": arn,
            "credential_expires_at": credential["expires_at"],
            "status": "credentials_ready",
        }
        binding = binding_for(summary)
        await verify_bot(binding)
        await verify_native(require_no_hooks=True)  # external edits must not be labelled ready
        config.repositories = [summary]
        config.status, config.checked_at, config.error_code = "credentials_ready", utcnow(), None
        return [binding]

    async def activate(self):
        # Called only after native boundaries AND the Product membership check.
        for binding, token in self.pending:
            await asyncio.to_thread(registry.publish, binding, token, active=True)
