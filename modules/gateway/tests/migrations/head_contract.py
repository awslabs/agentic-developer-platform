"""Current release expectations shared by historical upgrade preservation tests.

``GATEWAY_HEAD`` is derived from the alembic graph itself rather than hand-typed:
previously this was a literal revision-id string that had to be bumped by hand
every time a new migration became the head, and forgetting to bump it broke
every test (of the ~60 that import it) that asserts "after upgrading to head,
``alembic_version`` is GATEWAY_HEAD" — a single stale line failing a large,
unrelated-looking batch of checks. Reading the actual sole head off the script
directory at import time means a new migration simply becomes the new head
automatically; it is impossible for this constant to point at a predecessor
revision by omission.

This also fails loudly, rather than picking one arbitrarily, if a change ever
leaves the migration graph with more than one head (an unmerged branch) — that
is a real defect this module should surface, not paper over.

Keep explicit historical parent/revision assertions in their owning tests.
"""

from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT

_scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
_heads = _scripts.get_heads()
if len(_heads) != 1:
    raise RuntimeError(
        f"Expected exactly one alembic head in {GATEWAY_ROOT / 'alembic'}, found {_heads!r}. "
        "Merge the branches (a new revision with multiple down_revision parents) before relying on GATEWAY_HEAD."
    )
GATEWAY_HEAD = _heads[0]

# NOT yet derived from the graph (unlike GATEWAY_HEAD above): this is the
# message alembic actually prints when "downgrade" is run from HEAD toward an
# older target, which is whichever migration nearest to head raises first
# while walking backward -- today that is HEAD's own downgrade() (191 raises
# unconditionally). It must be re-pinned by hand whenever the nearest
# raising migration changes, same as GATEWAY_HEAD used to be. A safe
# source-level derivation (walk backward, find the first migration whose
# downgrade() body is exactly `raise RuntimeError(...)`) is a reasonable
# follow-up but is not implemented here to avoid executing migration
# downgrade() functions outside a real alembic context.
HEAD_DOWNGRADE_REFUSAL = "Retain reviewed Continuum remediation receipts during application rollback."
