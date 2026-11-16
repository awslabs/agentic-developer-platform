"""Connector authority and billing collections converge from either deployed head."""

import pytest

from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT
from tests.migrations.head_contract import GATEWAY_HEAD


def test_join_preserves_connector_and_billing_parent_histories():
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    assert scripts.get_heads() == [GATEWAY_HEAD]
    assert scripts.get_revision("163_merge_connector_cost").down_revision == (
        "162_merge_connector_transform",
        "158_l5_cost_collections",
    )
    assert scripts.get_revision("162_merge_connector_transform").down_revision == (
        "161_merge_connector_finops",
        "157_merge_transform_inquiry",
    )
    assert scripts.get_revision("158_l5_cost_collections").down_revision == "157_merge_transform_inquiry"
    assert all(len(revision.revision) <= 32 for revision in scripts.walk_revisions())


def _ancestors(scripts: ScriptDirectory, revision_ids) -> set[str]:
    """Every revision reachable by walking ``down_revision`` from ``revision_ids``, inclusive.

    Deliberately independent of ``ScriptDirectory.iterate_revisions`` (the
    method under test below): it is a plain graph walk over the same
    ``down_revision`` links alembic itself uses, so comparing its answer
    against ``iterate_revisions`` is a real structural check, not a
    tautology.
    """
    seen: set[str] = set()
    stack = list(revision_ids)
    while stack:
        revision_id = stack.pop()
        if revision_id is None or revision_id in seen:
            continue
        seen.add(revision_id)
        down = scripts.get_revision(revision_id).down_revision
        if down is None:
            continue
        stack.extend(down if isinstance(down, tuple) else (down,))
    return seen


def _missing_revisions_to_head(scripts: ScriptDirectory, previous_heads) -> set[str]:
    """What a database currently at ``previous_heads`` still has to apply to reach head.

    Computed as "every revision in the whole graph minus every ancestor of
    ``previous_heads``" — i.e. independently of any branch-merge bookkeeping,
    so it does not need updating by hand every time an unrelated branch gains
    a new revision (the previous version of this test hand-enumerated that
    "everything else" set, and a new migration on any branch silently left it
    incomplete until the next failure).
    """
    all_revisions = {revision.revision for revision in scripts.walk_revisions()}
    return all_revisions - _ancestors(scripts, previous_heads)


@pytest.mark.parametrize(
    "previous_heads, must_include",
    [
        (
            ("162_merge_connector_transform",),
            {"158_l5_cost_collections", "163_merge_connector_cost", "164_l5_work_delegation_parent"},
        ),
        (
            ("158_l5_cost_collections",),
            {
                "156_connector_cell_authority",
                "157_connector_operation_contexts",
                "158_connector_policy_deps",
                "159_connector_module_admission",
                "160_connector_cell_replay",
                "161_merge_connector_finops",
                "162_merge_connector_transform",
                "163_merge_connector_cost",
                "164_l5_work_delegation_parent",
            },
        ),
        (
            ("162_merge_connector_transform", "158_l5_cost_collections"),
            {"163_merge_connector_cost", "164_l5_work_delegation_parent"},
        ),
    ],
)
def test_upgrade_plan_applies_only_missing_branch_revisions(previous_heads, must_include):
    """Upgrading from each historical branch state reaches head via exactly the missing revisions.

    ``must_include`` pins the specific, historically-significant revisions each
    scenario exists to guard (the connector/cost branch convergence) — that
    pinning is deliberately kept. What is NOT hand-enumerated any more is every
    OTHER, unrelated branch's revisions that also happen to be missing from
    that old head set: those are derived from the graph itself via
    ``_missing_revisions_to_head``, so a new migration on an unrelated branch
    cannot leave this test's expectations incomplete by omission.
    """
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    expected = _missing_revisions_to_head(scripts, previous_heads)
    assert must_include <= expected, must_include - expected

    revisions = list(scripts.iterate_revisions("head", previous_heads, implicit_base=True))
    actual = {revision.revision for revision in revisions}
    assert actual == expected
    assert len(revisions) == len(expected)
