"""Restore the missing canonical primary team for native admin-created users.

The native create path previously saved users.team_id without a TeamMembership.
Only unambiguous, active native admin_create memberships with a valid same-org
pointer and no explicit team rows are eligible. Existing rows, revoked/inactive
placements, archived organizations, and all identity/role/pointer fields remain
untouched. There are no Cognito calls or read-side repairs.

Product/workspace legacy fallback already honors this primary pointer. Recording
its canonical membership also restores eligibility for team-sensitive features
that require an explicit row; their separate authentication, consent, entitlement,
and resource-authorization checks remain in force. This is not a claim that every
feature already accepted the legacy pointer.
"""

from uuid import uuid4

import sqlalchemy as sa

from alembic import op

revision = "142_native_primary_teams"
down_revision = "141_normalize_environments"
branch_labels = None
depends_on = None

# Frozen migration predicates, independent of future application helper changes.
ELIGIBLE_FROM = """
FROM users u
JOIN organizations o ON o.id = u.org_id
JOIN teams t ON t.id = u.team_id AND t.org_id = u.org_id
JOIN departments d ON d.id = t.department_id AND d.org_id = u.org_id
WHERE u.user_kind = 'human' AND u.is_shadow IS FALSE
  AND trim(u.team_id) <> ''
  AND trim(u.cognito_sub) <> '' AND trim(u.cognito_username) <> ''
  AND lower(substr(u.cognito_username, 1, 7)) <> 'github_'
  AND COALESCE(lower(o.settings ->> 'status'), 'active') = 'active'
  AND EXISTS (
    SELECT 1 FROM tenant_memberships m
    WHERE m.user_id = u.id AND m.tenant_id = u.org_id
      AND m.is_active IS TRUE AND m.revoked_at IS NULL
      AND m.joined_via = 'admin_create'
  )
  AND NOT EXISTS (SELECT 1 FROM team_memberships tm WHERE tm.user_id = u.id)
  AND NOT EXISTS (
    SELECT 1 FROM users other
    WHERE other.id <> u.id AND (
      other.cognito_sub = u.cognito_sub
      OR lower(trim(other.cognito_username)) = lower(trim(u.cognito_username))
    )
  )
  AND NOT EXISTS (
    SELECT 1 FROM user_identities i
    JOIN users linked ON linked.id = i.user_id
    WHERE i.provider = 'cognito' AND (
      (i.user_id = u.id AND i.provider_user_id <> u.cognito_sub)
      OR (i.provider_user_id = u.cognito_sub AND linked.org_id = u.org_id AND linked.id <> u.id)
    )
  )
"""


def upgrade():
    connection = op.get_bind()
    lock = " FOR UPDATE OF u" if connection.dialect.name == "postgresql" else ""
    # Team writers serialize on the user row. Recheck eligibility in a NEW
    # statement after acquiring those locks: a writer may have committed a team
    # row or revocation while this selection waited, without changing users.
    user_ids = connection.execute(sa.text(f"SELECT u.id {ELIGIBLE_FROM} ORDER BY u.id{lock}")).scalars().all()
    insert = sa.text(
        "INSERT INTO team_memberships (id, user_id, team_id, org_id, role, is_primary, source) "
        # Match the original authorized create and migration 040. Existing
        # handoff recovery recognizes admin provenance, which later team writes
        # preserve rather than replacing it with their own source label.
        "SELECT :membership_id, u.id, u.team_id, u.org_id, 'member', true, 'admin' "
        f"{ELIGIBLE_FROM} AND u.id = :user_id"
    )
    for user_id in user_ids:
        connection.execute(insert, {"membership_id": str(uuid4()), "user_id": user_id})


def downgrade():
    """Retain canonical rows, which older gateways already understand.

    A later administrator may have updated a backfilled membership. Deleting it
    based on migration provenance would remove a current authorized assignment.
    """
