"""Dedicated reconciler: python -m src.gitlab.home_worker [--once]."""

import argparse
import asyncio
import hashlib
import logging
import os
from time import monotonic

import boto3
from sqlalchemy import select, text

from src.gitlab.admin_client import GitlabAdmin, ProvisioningError
from src.gitlab.config import discover_url, environment, region
from src.gitlab.home_models import ProductGitlabAutomation, ProductGitlabHome
from src.gitlab.homes import desired_members, enabled, membership_digest
from src.products.models import Product
from src.shared.database import get_session_factory
from src.shared.models.base import utcnow

logger = logging.getLogger(__name__)


async def reconcile_product(db, admin, product, url, developer_bindings=(), automation=None):
    home = await db.get(ProductGitlabHome, (product.tenant_id, product.id))
    if home is None:
        home = ProductGitlabHome(tenant_id=product.tenant_id, product_id=product.id, instance_url=url)
        db.add(home)
    if home.instance_url != url:
        raise ProvisioningError("instance_migration_required")
    if home.group_id is not None:
        existing = await admin.request("GET", f"groups/{home.group_id}", missing=True)
        if not existing or existing.get("full_path") != home.full_path or existing.get("description") != f"ADP product {product.id}":
            raise ProvisioningError("namespace_ownership_conflict")
    desired = await desired_members(db, product)
    tenant_key = hashlib.sha256(product.tenant_id.encode()).hexdigest()[:24]
    parent = await admin.group(f"tenant-{tenant_key}", "ADP workspace", f"ADP tenant {tenant_key}")
    # Parent memberships inherit into every Product; only the service owns it.
    await admin.memberships("groups", parent["id"], {})
    await admin.effective_memberships("groups", parent["id"], {})
    # GitLab requires sibling display names to be unique; ADP Product names are
    # not unique. Keep the immutable identifier in both name and path.
    group = await admin.group(
        f"product-{product.id}", f"{product.name} ({product.id})", f"ADP product {product.id}", parent_id=(parent["id"], parent["full_path"])
    )
    if home.group_id is not None and home.group_id != group["id"]:
        raise ProvisioningError("group_identity_changed")
    home.group_id, home.full_path = group["id"], group["full_path"]
    # Revoke departed users before any provisioning that might fail on a new user.
    retained = {native_id: desired[uid]["access_level"] for uid, native_id in (home.members or {}).items() if uid in desired}
    await admin.memberships("groups", group["id"], retained)
    await admin.descendants(group["id"])
    if automation is not None:
        from src.gitlab.automation_registry import merge

        prepared = await automation.prepare(db, admin, product, home)
        # A disabled automatic repository must not preserve an adopted static bot.
        developer_bindings = merge(
            [binding for binding in developer_bindings if (binding.instance, binding.project_id) not in automation.managed_ids], prepared
        )
    bots = {
        b.project_id: {"user_id": b.agent_user_id, "repo": b.repo}
        for b in developer_bindings
        if b.source == "gitlab"
        and b.instance == url
        and b.tenant_id == product.tenant_id
        and b.product_id == product.id
        and b.agent_user_id > 0
        and not product.archived_at
        and product.lifecycle_status != "retired"
    }
    if automation is not None:
        # Prepared bot membership is deliberately separate from RootBinding:
        # retaining an owned bot grants no producer, lease or agent authority.
        for bot in automation.prepared_bots:
            if bot.project_id in bots:
                raise ProvisioningError("registered_product_conflict")
            bots[bot.project_id] = {"user_id": bot.agent_user_id, "repo": bot.repo}
    from src.gitlab.integration_credentials import prepare_integrations

    integration_bots = await prepare_integrations(db, admin, product, home, store=automation.store if automation else None)
    await admin.project_boundaries(group["id"], bots, integration_bots)
    native = {}
    for uid, identity in desired.items():
        native[uid] = await admin.user(identity)
    await admin.memberships("groups", group["id"], {native[uid]: row["access_level"] for uid, row in desired.items()})
    await admin.effective_memberships("groups", group["id"], {native[uid]: row["access_level"] for uid, row in desired.items()})
    # A team edit racing this transaction must not be labelled ready.
    await db.refresh(product)
    current = await desired_members(db, product)
    if membership_digest(current) != membership_digest(desired):
        await admin.memberships("groups", group["id"], {})
        raise ProvisioningError("membership_changed")
    home.members = native
    home.membership_digest = membership_digest(desired)
    home.status = "archived" if product.archived_at or product.lifecycle_status == "retired" else "ready"
    home.error_code = None
    home.checked_at = utcnow()
    await db.flush()
    if automation is not None:
        await automation.activate()
    return home


async def reconcile_once(factory=None, admin=None, url=None, developer_bindings=(), automation=None):
    if not enabled():
        return
    url = url or await asyncio.to_thread(discover_url)
    if not url:
        raise ProvisioningError("instance_not_configured")
    factory = factory or get_session_factory()
    if admin is None:
        from src.agentauth.root_bindings import root_bindings
        from src.gitlab.automation_credentials import CredentialStore, credential_access, renew_admin

        access = credential_access()  # Partial/malformed configuration fails before native effects.
        if os.getenv("ADP_GITLAB_AUTOMATION_TABLE") and access is None:
            raise ProvisioningError("credential_readers_not_configured")

        registration = await asyncio.to_thread(
            boto3.client("ssm", region_name=region()).get_parameter, Name=f"/adp/{environment()}/gateway/model-root-bindings"
        )
        developer_bindings = root_bindings(registration["Parameter"]["Value"])
        secret_id = os.getenv("ADP_GITLAB_ADMIN_SECRET", f"adp/{environment()}/gitlab-admin-token")
        response = await asyncio.to_thread(boto3.client("secretsmanager", region_name=region()).get_secret_value, SecretId=secret_id)
        async with GitlabAdmin(url, response["SecretString"]) as client:
            if os.getenv("ADP_GITLAB_AUTOMATION_TABLE") or access is not None:
                from src.gitlab.automation_worker import RepositoryAutomation

                store = CredentialStore()
                if os.getenv("ADP_GITLAB_AUTOMATION_TABLE"):
                    await renew_admin(client, store, secret_id)
                automation = RepositoryAutomation(developer_bindings, store)
            return await reconcile_once(factory, client, url, developer_bindings, automation)
    async with factory() as db:
        product_ids = (
            await db.execute(
                select(Product.tenant_id, Product.id)
                .outerjoin(ProductGitlabHome, (ProductGitlabHome.tenant_id == Product.tenant_id) & (ProductGitlabHome.product_id == Product.id))
                .order_by(ProductGitlabHome.checked_at.asc().nullsfirst(), Product.tenant_id, Product.id)
                .limit(100)
            )
        ).all()
    for product_key in product_ids:
        async with factory() as db:
            # Serialize provider mutations, but commit each Product independently:
            # a slow/failing later Product must not hide already-completed syncs.
            if db.bind.dialect.name == "postgresql" and not await db.scalar(text("SELECT pg_try_advisory_xact_lock(37173777)")):
                return
            product = await db.scalar(select(Product).where(Product.tenant_id == product_key[0], Product.id == product_key[1]).with_for_update())
            if product is None:
                continue
            try:
                async with asyncio.timeout(60):
                    await reconcile_product(db, admin, product, url, developer_bindings, automation)
            except Exception as error:
                # Provider mutations may already have succeeded. Keep IDs and retry
                # by immutable namespace/identity rather than losing the binding.
                home = await db.get(ProductGitlabHome, (product.tenant_id, product.id))
                if home:
                    home.status = "error"
                    home.error_code = str(error) if isinstance(error, ProvisioningError) else "provisioning_unavailable"
                    home.checked_at = utcnow()
                config = await db.get(ProductGitlabAutomation, tuple(product_key))
                if config is not None and (config.enabled or config.credential_preparation_project_id is not None):
                    config.status = "error"
                    config.error_code = home.error_code if home else "provisioning_unavailable"
                    config.checked_at = utcnow()
                logger.warning(
                    "GitLab home reconciliation incomplete",
                    extra={"product_id": product.id, "error_code": home.error_code if home else "provisioning_unavailable"},
                )
            await db.commit()


async def main(once=False):
    while True:
        started = monotonic()
        try:
            await reconcile_once()
        except Exception:
            logger.warning("GitLab reconciler unavailable; retrying without exposing provider credentials")
            if once:
                raise
        if once:
            return
        # Reconciliation can itself take minutes. Adding another 30 seconds to
        # every sweep can expire the 180-second home/registration freshness even
        # when all Products reconcile successfully. Keep the polling cadence
        # measured from the start of the pass, without extending any authority.
        await asyncio.sleep(max(1, 30 - (monotonic() - started)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    asyncio.run(main(parser.parse_args().once))
