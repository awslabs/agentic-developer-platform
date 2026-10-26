"""Access control service for role-based authorization."""

import logging
import time
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.config import (
    CALLER_ROLE_RANK,
    PLATFORM_LEVEL_ROLES,
    ROLE_PERMISSIONS,
    ROLE_RANK,
    AdminRole,
    Permission,
    get_admin_config,
    membership_role_to_admin_role,
)
from src.admin.exceptions import AccessDeniedError, InvalidRoleError, InvalidScopeError
from src.shared.schemas.auth import TokenContext

logger = logging.getLogger(__name__)

# Issue #60: Permissions that require the caller to belong to at least one
# organization. Non-admin users with no org_id are rejected up front instead
# of silently returning empty results.
_ORG_SCOPED_PERMISSIONS: frozenset[Permission] = frozenset(
    {
        Permission.ORG_READ,
        Permission.ORG_UPDATE,
        Permission.ORG_CREATE,
        Permission.ORG_DELETE,
        Permission.BUDGET_READ,
        Permission.BUDGET_UPDATE,
        Permission.RATELIMIT_READ,
        Permission.RATELIMIT_UPDATE,
        Permission.USAGE_READ,
        Permission.ACTIVITY_READ_ALL,
        Permission.LOGS_READ,
        Permission.LOGS_EXPORT,
        Permission.USER_READ,
        Permission.USER_MANAGE,
        Permission.METRICS_READ,
        # Issue #3989: agent-registry writes are org-scoped. Omitting this would
        # let a principal with an empty org_id skip the membership-deny below and
        # then short-circuit the target_org_id check (which requires a truthy
        # allowed_org_id), passing the scope check entirely.
        Permission.AGENT_REGISTER,
        # Issue #4200: promotion-state writes are org-scoped. A flow belongs to
        # exactly one tenant, so a principal with an empty org_id has no flow it
        # could legitimately amend. Omitting this would let such a principal skip
        # the membership-deny below AND short-circuit the target_org_id check
        # (which requires a truthy allowed_org_id), passing the scope check
        # entirely — a second, softer door into the state this EPIC exists to
        # protect. tests/orchestration/test_amend.py asserts this frozenset for
        # EQUALITY so the next permission cannot be added without landing here.
        Permission.PLAN_APPROVE,
        # Issue #4528: draft registration is org-scoped for the same reason, and it
        # matters MORE here, not less. `PLAN_DRAFT` is held by `AdminRole.MEMBER`,
        # so it is the one promotion-adjacent permission an unprivileged principal
        # has; omitting it would let a principal with an empty `org_id` skip the
        # membership-deny below and short-circuit the `target_org_id` check, and
        # register plan rows with no tenant at all.
        Permission.TOOLS_MANAGE,
        Permission.PLAN_DRAFT,
    }
)


class AccessControl:
    """
    Role-based access control service.

    Supports three role levels:
    - platform_admin: Full access to all organizations and operations
    - org_admin: Access scoped to their organization
    - dept_admin: Access scoped to their department
    """

    def __init__(self, db: AsyncSession | None = None):
        """Initialize access control service.

        Args:
            db: Optional database session for role lookups
        """
        self.db = db
        # Issue #3987: keyed by (user_id, tenant_id) — a role resolved in one
        # tenant must never be served for another. Entries carry a monotonic
        # deadline so a role change can't be masked forever by a stale entry.
        self._role_cache: dict[
            tuple[str, str | None],
            tuple[float, tuple[AdminRole, str | None, str | None]],
        ] = {}
        self._discovery_role_unavailable: set[tuple[str, str | None]] = set()

    def _cache_get(self, key: tuple[str, str | None]) -> tuple[AdminRole, str | None, str | None] | None:
        """Return a cached role tuple if present and not expired."""
        entry = self._role_cache.get(key)
        if entry is None:
            return None
        deadline, value = entry
        if time.monotonic() >= deadline:
            del self._role_cache[key]
            return None
        return value

    def _cache_put(
        self,
        key: tuple[str, str | None],
        value: tuple[AdminRole, str | None, str | None],
    ) -> None:
        """Cache a resolved role tuple with a TTL deadline."""
        ttl = get_admin_config().rbac_role_cache_ttl_seconds
        self._role_cache[key] = (time.monotonic() + ttl, value)

    async def _resolve_membership_role(self, context: TokenContext) -> tuple[AdminRole, str | None] | None:
        """Resolve the caller's role from their token's tenant membership.

        ``tenant_memberships`` (migration 021) is the authority for org-level
        role; the token supplies identity only. Returns ``(role, tenant_id)``
        pinned to the *same* membership row so role and scope can never come
        from different tenants, or ``None`` when no membership can be resolved.

        Note: ``TenantMembership.user_id`` FKs to ``users.id`` (a Postgres UUID)
        while ``TokenContext.user_id`` is the Cognito ``sub`` claim, so this
        resolves through ``users.cognito_sub`` first — the same two-step lookup
        used for tenant resolution in ``admin/connections/routes.py``.

        Issue #3989: some callers reach this with ``user_id`` ALREADY resolved to
        ``users.id`` — ``auth/vault_routes._resolve_user_id_in_context`` rewrites
        the context in place before the vault service runs. Matching only on
        ``cognito_sub`` would resolve those callers to no membership at all, so a
        genuine org admin would fall to the least-privilege default and lose
        access to their own org's shared credentials. Accept either form.
        """
        if self.db is None:
            return None

        from src.shared.identity.workspaces import memberships_for_login

        _, memberships = await memberships_for_login(self.db, context.user_id, username=context.cognito_username)
        pair = memberships.get(context.org_id)
        if pair is None or pair[1] is None:
            return None
        # A token is pinned to one org. A different session's selected workspace
        # must never lend its role to this token's org/team/billing context.
        return membership_role_to_admin_role(pair[1].role), context.org_id

    async def _resolve_department(self, context: TokenContext) -> str | None:
        """Resolve department scope from current workspace membership, never JWT hints."""
        if self.db is None:
            return None
        from src.shared.identity.workspaces import primary_team_for_workspace, workspace_user

        user = await workspace_user(self.db, context.user_id, context.org_id, username=context.cognito_username)
        team = await primary_team_for_workspace(self.db, user, context.org_id) if user else None
        return team.department_id if team else None

    async def get_user_role(self, context: TokenContext) -> tuple[AdminRole, str | None, str | None]:
        """
        Get the admin role for a user.

        Authority model (Issue #3987): the token establishes *identity*; the
        database establishes *authority*. Org-level role comes from the caller's
        token-scoped ``tenant_memberships`` row. Platform admin remains a token claim
        (``is_admin``) — a tracked follow-up will back it with a server-side
        platform-admin membership lookup.

        Args:
            context: The authenticated user's token context

        Returns:
            Tuple of (role, org_id, dept_id) - org_id/dept_id are the scope limits
        """
        # Platform admin resolves from the token claim alone and needs no DB hit,
        # so this path stays valid when no session was injected.
        if context.is_admin:
            return (AdminRole.PLATFORM_ADMIN, None, None)

        cache_key = (context.user_id, context.org_id)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        resolved: tuple[AdminRole, str | None] | None = None
        department = None
        try:
            resolved = await self._resolve_membership_role(context)
            if resolved is not None and resolved[0] == AdminRole.DEPT_ADMIN:
                department = await self._resolve_department(context)
        except Exception as exc:
            # Fail closed: never fall through to a higher role because a query
            # errored. Logged at WARN with a greppable event name.
            logger.warning(
                "rbac_role_lookup_failed user=%s org=%s error=%s",
                context.user_id,
                context.org_id,
                exc,
            )
            # A known department role must not fall through to the legacy
            # org-admin fallback if only its department lookup failed.

        if resolved is not None:
            role, tenant_id = resolved
            result = (role, tenant_id, department)
        else:
            # No membership row (or no session). Issue #3987 PR 2 made least
            # privilege the default, so this path now demotes to MEMBER rather
            # than granting the legacy ORG_ADMIN. Setting
            # BG_ADMIN_RBAC_LEAST_PRIVILEGE_DEFAULT=false restores the permissive
            # fallback as a runtime rollback lever.
            #
            # Logged unconditionally at WARN: post-flip the interesting event is
            # the demotion actually happening, so an operator must be able to grep
            # for no-row principals either way. `granted` distinguishes the two
            # modes (member = flipped, org_admin = rolled back).
            least_privilege = get_admin_config().rbac_least_privilege_default
            role = AdminRole.MEMBER if least_privilege else AdminRole.ORG_ADMIN
            logger.warning(
                "rbac_role_fallback user=%s org=%s granted=%s reason=no_active_membership",
                context.user_id,
                context.org_id,
                role.value,
            )
            result = (role, context.org_id, None)

        self._cache_put(cache_key, result)
        return result

    async def get_user_role_for_discovery(self, context: TokenContext) -> tuple[AdminRole, str | None, str | None] | None:
        """Resolve authority without converting a role-store outage into a role.

        Authorization routes intentionally call :meth:`get_user_role`, whose
        least-privilege fallback keeps them fail closed. Capability discovery has
        a different output contract: it must distinguish a confirmed denial from
        an authority it could not reach. ``None`` means the latter and grants no
        permission.
        """
        if context.is_admin:
            return (AdminRole.PLATFORM_ADMIN, None, None)

        cache_key = (context.user_id, context.org_id)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        if cache_key in self._discovery_role_unavailable or self.db is None:
            return None

        department = None
        try:
            resolved = await self._resolve_membership_role(context)
            if resolved is not None and resolved[0] == AdminRole.DEPT_ADMIN:
                department = await self._resolve_department(context)
        except Exception as exc:
            logger.warning(
                "rbac_role_lookup_failed user=%s org=%s error=%s",
                context.user_id,
                context.org_id,
                exc,
            )
            self._discovery_role_unavailable.add(cache_key)
            return None

        if resolved is not None:
            role, tenant_id = resolved
            result = (role, tenant_id, department)
        else:
            least_privilege = get_admin_config().rbac_least_privilege_default
            role = AdminRole.MEMBER if least_privilege else AdminRole.ORG_ADMIN
            logger.warning(
                "rbac_role_fallback user=%s org=%s granted=%s reason=no_active_membership",
                context.user_id,
                context.org_id,
                role.value,
            )
            result = (role, context.org_id, None)

        self._cache_put(cache_key, result)
        return result

    def get_role_permissions(self, role: AdminRole) -> set[Permission]:
        """
        Get all permissions for a given role.

        Args:
            role: The admin role

        Returns:
            Set of permissions granted to the role
        """
        if role not in ROLE_PERMISSIONS:
            raise InvalidRoleError(role.value if hasattr(role, "value") else str(role))
        return ROLE_PERMISSIONS[role]

    def _check_resolved_permission(
        self,
        role: AdminRole,
        allowed_org_id: str | None,
        allowed_dept_id: str | None,
        permission: Permission,
        target_org_id: str | None,
        target_dept_id: str | None,
    ) -> bool:
        """Apply the authorization predicate to an already resolved role."""
        permissions = self.get_role_permissions(role)
        if permission not in permissions:
            raise AccessDeniedError(
                message=f"Permission '{permission.value}' is required for this operation",
                required_permission=permission.value,
                user_role=role.value,
            )

        if role != AdminRole.PLATFORM_ADMIN:
            if not allowed_org_id and permission in _ORG_SCOPED_PERMISSIONS:
                raise AccessDeniedError(
                    message="No organization membership — cannot access admin resources",
                    required_permission=permission.value,
                    user_role=role.value,
                )
            if target_org_id and allowed_org_id and target_org_id != allowed_org_id:
                raise InvalidScopeError(
                    message="Cannot access resources from another organization",
                    allowed_scope=f"org:{allowed_org_id}",
                    requested_scope=f"org:{target_org_id}",
                )
            if role == AdminRole.DEPT_ADMIN and target_dept_id and target_dept_id != allowed_dept_id:
                raise InvalidScopeError(
                    message="Cannot access resources from another department",
                    allowed_scope=f"dept:{allowed_dept_id}",
                    requested_scope=f"dept:{target_dept_id}",
                )
        return True

    async def check_permission(
        self,
        context: TokenContext,
        permission: Permission,
        target_org_id: str | None = None,
        target_dept_id: str | None = None,
    ) -> bool:
        """
        Check if a user has a specific permission.

        Args:
            context: The authenticated user's token context
            permission: The permission to check
            target_org_id: Optional target organization ID for scope check
            target_dept_id: Optional target department ID for scope check

        Returns:
            True if the user has the permission

        Raises:
            AccessDeniedError: If the user does not have the permission
        """
        if permission == Permission.PLAN_APPROVE or (permission == Permission.PLAN_DRAFT and context.account_type == "human"):
            if await self._workflow_permission(context, target_org_id):
                return True
            raise AccessDeniedError(
                message="Workflow actions require a signed-in member of this workspace",
                required_permission=permission.value,
            )
        resolved = await self.get_user_role(context)
        return self._check_resolved_permission(*resolved, permission, target_org_id, target_dept_id)

    async def _workflow_permission(self, context: TokenContext, target_org_id: str | None) -> bool | None:
        """One live membership rule for workflow writes and capability discovery.

        None denotes an unavailable membership store, never an authorization.
        Do not use the role cache or its MEMBER fallback to establish membership.
        """
        from src.shared.identity.workflow_access import is_workflow_member

        if (
            context.account_type != "human"
            or context.auth_source != "jwt"
            or context.expires_at <= datetime.now(UTC)
            or not context.org_id
            or (target_org_id is not None and target_org_id != context.org_id)
        ):
            return False
        if self.db is None:
            return None
        try:
            return await is_workflow_member(self.db, user_id=context.user_id, org_id=context.org_id, username=context.cognito_username)
        except Exception:
            logger.warning("workflow_membership_lookup_failed user=%s org=%s", context.user_id, context.org_id, exc_info=True)
            return None

    async def check_permission_for_discovery(
        self,
        context: TokenContext,
        permission: Permission,
        target_org_id: str | None = None,
        target_dept_id: str | None = None,
    ) -> bool | None:
        """Return a tri-state permission answer without authorizing an action."""
        if permission == Permission.PLAN_APPROVE or (permission == Permission.PLAN_DRAFT and context.account_type == "human"):
            key = (context.user_id, context.org_id)
            if key in self._discovery_role_unavailable:
                return None
            allowed = await self._workflow_permission(context, target_org_id)
            if allowed is None:
                self._discovery_role_unavailable.add(key)
            return allowed
        resolved = await self.get_user_role_for_discovery(context)
        if resolved is None:
            return None

        try:
            return self._check_resolved_permission(*resolved, permission, target_org_id, target_dept_id)
        except (AccessDeniedError, InvalidScopeError):
            return False
        except Exception:
            return None

    async def require_assignable_role(
        self,
        context: TokenContext,
        requested_role: str,
        target_org_id: str | None = None,
    ) -> None:
        """Enforce a role-assignment ceiling.

        The ``role`` field on user-create/update requests is a free-form string
        that becomes the user's ``custom:role`` claim (and hence their
        privilege). Callers must not be able to grant a role above their own
        privilege level. In particular, an org_admin must NOT be able to assign
        a platform-level role (``platform_admin``/``admin``) and thereby
        escalate a user out of their own organization.

        This guards *which role* may be granted. It is complementary to — not a
        replacement for — the ``check_permission(..., target_org_id=...)`` scope
        check that gates *which org* the caller may write to; call this after
        that check has passed.

        Args:
            context: The authenticated caller's token context.
            requested_role: The role the caller wants to assign.
            target_org_id: Organization the assignment targets (for logging).

        Raises:
            InvalidScopeError: A non-platform caller tried to assign a
                platform-level role.
            AccessDeniedError: The requested role outranks the caller.
            InvalidRoleError: The requested role is not a recognized role.
        """
        role, _, _ = await self.get_user_role(context)

        # Platform admins may assign any role.
        if role == AdminRole.PLATFORM_ADMIN:
            return

        normalized = (requested_role or "").strip().lower()

        # Platform-level roles are never assignable by a non-platform caller,
        # regardless of the caller's own rank.
        if normalized in PLATFORM_LEVEL_ROLES:
            raise InvalidScopeError(
                message="Cannot assign a platform-level role",
                allowed_scope=f"role_rank<={CALLER_ROLE_RANK.get(role, 0)}",
                requested_scope=f"role:{normalized}",
            )

        # Unknown roles are treated as maximally privileged: a platform admin
        # (handled above) may set arbitrary strings, but a non-platform caller
        # may only assign a role we recognize.
        requested_rank = ROLE_RANK.get(normalized)
        if requested_rank is None:
            raise InvalidRoleError(normalized or "<empty>")

        if requested_rank > CALLER_ROLE_RANK.get(role, 0):
            raise AccessDeniedError(
                message=f"Cannot assign role '{normalized}' above your own privilege level",
                user_role=role.value,
            )

    async def require_modifiable_target(
        self,
        context: TokenContext,
        target_current_role: str | None,
        target_is_platform_admin: bool = False,
    ) -> None:
        """Enforce that the caller may modify a user who *currently* holds a role.

        Issue #4019. :meth:`require_assignable_role` guards which role may be
        *granted*; this guards whether the target may be *touched at all*. Both
        are needed: without this, an org_admin could demote a platform admin to
        ``member`` — every individual check passes (the caller may write to the
        org, and ``member`` is below their ceiling) while the operation strips a
        superior's privilege.

        Deliberately a separate method rather than a second
        ``require_assignable_role`` call: that function's errors read "Cannot
        assign role 'X' above your own privilege level", which is actively
        misleading when the rejection is about the target's *existing* role.

        Args:
            context: The authenticated caller's token context.
            target_current_role: The target's current role, resolved from an
                authoritative store (the membership row and/or Cognito) — NOT
                from ``users.role``, which is a display mirror nothing in authz
                reads.
            target_is_platform_admin: True when the target holds platform
                authority. Platform admin is not representable in Postgres
                (#3981), so the caller must resolve it and pass it in.

        Raises:
            AccessDeniedError: The target outranks the caller, or the target is a
                platform admin and the caller is not.
        """
        role, _, _ = await self.get_user_role(context)

        # Platform admins may modify anyone.
        if role == AdminRole.PLATFORM_ADMIN:
            return

        if target_is_platform_admin:
            raise AccessDeniedError(
                message="Cannot modify a platform administrator",
                user_role=role.value,
            )

        normalized = (target_current_role or "").strip().lower()

        # A target already holding a platform-level role is off limits to any
        # non-platform caller, regardless of rank arithmetic.
        if normalized in PLATFORM_LEVEL_ROLES:
            raise AccessDeniedError(
                message="Cannot modify a platform administrator",
                user_role=role.value,
            )

        # Unknown/absent roles are treated as rank 0 (a no-membership principal
        # resolves to MEMBER), so a plain member remains modifiable. This is the
        # inverse of require_assignable_role's fail-closed treatment of unknown
        # strings, and deliberately so: there, an unrecognized string might name
        # a privilege we cannot bound, so granting it is refused; here the
        # target's authority is what the resolved stores say it is, and the
        # platform cases above are already handled explicitly.
        target_rank = ROLE_RANK.get(normalized, 0)
        if target_rank > CALLER_ROLE_RANK.get(role, 0):
            raise AccessDeniedError(
                message=f"Cannot modify a user whose role '{normalized}' is above your own privilege level",
                user_role=role.value,
            )

    async def validate_resource_access(
        self,
        context: TokenContext,
        resource_org_id: str,
        resource_dept_id: str | None = None,
    ) -> bool:
        """
        Validate that a user can access a specific resource.

        Args:
            context: The authenticated user's token context
            resource_org_id: The organization ID that owns the resource
            resource_dept_id: Optional department ID that owns the resource

        Returns:
            True if access is allowed

        Raises:
            AccessDeniedError: If access is denied
        """
        role, allowed_org_id, allowed_dept_id = await self.get_user_role(context)

        # Platform admins can access everything
        if role == AdminRole.PLATFORM_ADMIN:
            return True

        # Org admins can access their own org
        if role == AdminRole.ORG_ADMIN:
            if allowed_org_id != resource_org_id:
                raise AccessDeniedError(
                    message="Cannot access resources from another organization",
                )
            return True

        # Dept admins can only access their own department
        if role == AdminRole.DEPT_ADMIN:
            if allowed_org_id != resource_org_id:
                raise AccessDeniedError(
                    message="Cannot access resources from another organization",
                )
            if resource_dept_id and allowed_dept_id != resource_dept_id:
                raise AccessDeniedError(
                    message="Cannot access resources from another department",
                )
            return True

        raise AccessDeniedError(message="Insufficient permissions")

    async def get_accessible_organizations(self, context: TokenContext) -> list[str] | None:
        """
        Get list of organization IDs the user can access.

        Args:
            context: The authenticated user's token context

        Returns:
            List of org IDs, or None if all orgs are accessible (platform admin)
        """
        role, allowed_org_id, _ = await self.get_user_role(context)

        if role == AdminRole.PLATFORM_ADMIN:
            return None  # Can access all

        if allowed_org_id:
            return [allowed_org_id]

        return []

    async def get_accessible_departments(self, context: TokenContext, org_id: str) -> list[str] | None:
        """
        Get list of department IDs the user can access within an organization.

        Args:
            context: The authenticated user's token context
            org_id: The organization ID

        Returns:
            List of department IDs, or None if all departments are accessible
        """
        role, allowed_org_id, allowed_dept_id = await self.get_user_role(context)

        # Platform admin or org admin can access all departments
        if role in (AdminRole.PLATFORM_ADMIN, AdminRole.ORG_ADMIN):
            return None

        # Dept admin can only access their department
        if role == AdminRole.DEPT_ADMIN and allowed_dept_id:
            return [allowed_dept_id]

        return []

    def require_platform_admin(self, context: TokenContext) -> None:
        """
        Require that the user is a platform admin.

        Args:
            context: The authenticated user's token context

        Raises:
            AccessDeniedError: If the user is not a platform admin
        """
        if not context.is_admin:
            raise AccessDeniedError(
                message="This operation requires platform administrator privileges",
            )

    async def is_platform_admin(self, context: TokenContext) -> bool:
        """
        Check if a user is a platform admin.

        Args:
            context: The authenticated user's token context

        Returns:
            True if the user is a platform admin
        """
        role, _, _ = await self.get_user_role(context)
        return role == AdminRole.PLATFORM_ADMIN

    async def is_org_admin(self, context: TokenContext, org_id: str) -> bool:
        """
        Check if a user is an org admin for a specific organization.

        Args:
            context: The authenticated user's token context
            org_id: The organization ID

        Returns:
            True if the user is an org admin for the organization
        """
        role, allowed_org_id, _ = await self.get_user_role(context)

        if role == AdminRole.PLATFORM_ADMIN:
            return True

        if role == AdminRole.ORG_ADMIN and allowed_org_id == org_id:
            return True

        return False

    async def is_dept_admin(self, context: TokenContext, org_id: str, dept_id: str) -> bool:
        """
        Check if a user is a dept admin for a specific department.

        Args:
            context: The authenticated user's token context
            org_id: The organization ID
            dept_id: The department ID

        Returns:
            True if the user has dept admin access
        """
        role, allowed_org_id, allowed_dept_id = await self.get_user_role(context)

        if role == AdminRole.PLATFORM_ADMIN:
            return True

        if role == AdminRole.ORG_ADMIN and allowed_org_id == org_id:
            return True

        if role == AdminRole.DEPT_ADMIN and allowed_org_id == org_id and allowed_dept_id == dept_id:
            return True

        return False
