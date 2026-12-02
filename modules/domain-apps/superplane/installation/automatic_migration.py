"""Apply only supported schema upgrades under the retained dev promotion fence."""

from .config import require
from .migration_preflight import applicable_migrations
from .release_fence import ReleaseFence


def migrate_under_claim(installer, selected):
    applicable = applicable_migrations(selected)
    require(
        "skypilot" not in applicable or "skypilot" in selected,
        "SkyPilot upgrade requires a selected verified candidate",
    )
    if not applicable:
        return
    require(installer.env["environment"] == "dev", "Automatic migration is dev-only")
    require(
        installer.receipt.get("promotion"),
        "Automatic migration requires a retained promotion claim",
    )
    fence = ReleaseFence(installer)
    fence.guard()
    if "skypilot" in applicable:
        from .skypilot_upgrade import check

        check(installer)
    if "superplane" not in applicable:
        return migrate_skypilot(installer, applicable)
    if "migration" in installer.receipt["completed"]:
        require(
            installer.receipt.get("migration", {}).get("schema")
            == installer.lock["schema"]["observed"]["head"],
            "Recorded migration differs from the selected release",
        )
        installer.backup_evidence()
        fence.record()
    else:
        installer.phase("migration", installer.migrate)
    migrate_skypilot(installer, applicable)


def migrate_skypilot(installer, applicable):
    if "skypilot" not in applicable:
        return
    from .skypilot_upgrade import check

    def reconcile():
        installer.backup_evidence()
        observed = check(installer)
        previous = installer.receipt.get("skypilot_migration")
        require(
            previous is None or previous == observed,
            "SkyPilot state changed across recovery",
        )
        installer.receipt["skypilot_migration"] = observed

    if "skypilot-migration" in installer.receipt["completed"]:
        reconcile()
        ReleaseFence(installer).record()
    else:
        installer.phase("skypilot-migration", reconcile)
