"""Schema checks for replay-safe workspace and deployment creation."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_create_operation_migration_is_the_single_head():
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))

    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["065_capacity_requests"]
    assert scripts.get_revision("065_capacity_requests").down_revision == "064_serving_result_delivery"
    assert (
        scripts.get_revision("064_serving_result_delivery").down_revision
        == "063_hybrid_node_command"
    )
    assert (
        scripts.get_revision("063_hybrid_node_command").down_revision
        == "062_hybrid_activation_journal"
    )
    assert (
        scripts.get_revision("062_hybrid_activation_journal").down_revision
        == "061_retained_serving_inference"
    )
    assert (
        scripts.get_revision("061_retained_serving_inference").down_revision
        == "060_existing_cluster_registration"
    )
    assert (
        scripts.get_revision("060_existing_cluster_registration").down_revision
        == "059_bootstrap_progress"
    )
    assert (
        scripts.get_revision("054_unstarted_bootstrap").down_revision
        == "053_partial_preparation_refresh"
    )
    assert (
        scripts.get_revision("053_partial_preparation_refresh").down_revision
        == "052_partial_apply_repair"
    )
    assert (
        scripts.get_revision("052_partial_apply_repair").down_revision
        == "051_saved_plan_completion"
    )
    assert (
        scripts.get_revision("051_saved_plan_completion").down_revision
        == "050_planning_budget_confirmation"
    )
    assert (
        scripts.get_revision("050_planning_budget_confirmation").down_revision
        == "049_planning_budget"
    )
    assert (
        scripts.get_revision("049_planning_budget").down_revision
        == "048_planning_recovery"
    )
    assert (
        scripts.get_revision("048_planning_recovery").down_revision
        == "047_provider_recovery"
    )
    assert (
        scripts.get_revision("047_provider_recovery").down_revision
        == "046_dispatch_reauthorization"
    )
    assert (
        scripts.get_revision("046_dispatch_reauthorization").down_revision
        == "045_approval_policy"
    )
    assert (
        scripts.get_revision("045_approval_policy").down_revision
        == "044_organization_grant_changes"
    )
    assert (
        scripts.get_revision("044_organization_grant_changes").down_revision
        == "043_workspace_grant_changes"
    )
    assert (
        scripts.get_revision("043_workspace_grant_changes").down_revision
        == "042_controller_cleanup_snapshots"
    )
    assert (
        scripts.get_revision("042_controller_cleanup_snapshots").down_revision
        == "041_controller_workload_submissions"
    )
    assert (
        scripts.get_revision("041_controller_workload_submissions").down_revision
        == "040_controller_cleanup_bindings"
    )
    assert (
        scripts.get_revision("040_controller_cleanup_bindings").down_revision
        == "039_controller_node_commands"
    )
    assert (
        scripts.get_revision("039_controller_node_commands").down_revision
        == "038_cluster_grant_scopes"
    )
    assert (
        scripts.get_revision("038_cluster_grant_scopes").down_revision
        == "037_shared_cluster_membership"
    )
    assert (
        scripts.get_revision("037_shared_cluster_membership").down_revision
        == "036_users_cognito_sub_per_org"
    )
    assert (
        scripts.get_revision("036_users_cognito_sub_per_org").down_revision
        == "035_controller_network_journal"
    )
    assert (
        scripts.get_revision("035_controller_network_journal").down_revision
        == "034_provider_request_region"
    )
    assert (
        scripts.get_revision("034_provider_request_region").down_revision
        == "033_retained_batch_results"
    )
    assert (
        scripts.get_revision("031_controller_deployment_registry").down_revision
        == "030_merge_audit_lifecycle"
    )
    assert set(scripts.get_revision("030_merge_audit_lifecycle").down_revision) == {
        "029_lifecycle_control_registry",
        "029_add_event_principal_outcome",
    }
    assert (
        scripts.get_revision("029_add_event_principal_outcome").down_revision
        == "028_deployment_namespace_quota"
    )
    assert (
        scripts.get_revision("028_deployment_namespace_quota").down_revision
        == "027_cli_bootstrap_foundation"
    )
    assert set(scripts.get_revision("027_cli_bootstrap_foundation").down_revision) == {
        "021_deployment_identity",
        "018_bootstrap_read_tokens",
    }
    assert (
        scripts.get_revision("029_lifecycle_control_registry").down_revision
        == "028_merge_lifecycle_foundation"
    )
    assert set(
        scripts.get_revision("028_merge_lifecycle_foundation").down_revision
    ) == {
        "026_merge_lifecycle_effects",
        "027_cli_bootstrap_foundation",
    }
    assert set(scripts.get_revision("026_merge_lifecycle_effects").down_revision) == {
        "025_merge_governed_runtime",
        "020_lifecycle_effects",
    }
    assert set(scripts.get_revision("025_merge_governed_runtime").down_revision) == {
        "024_approval_creation_scope",
        "018_bootstrap_read_tokens",
        "018_controller_executions",
    }
    assert (
        scripts.get_revision("023_operation_governance").down_revision
        == "022_merge_budget_cli"
    )
    assert set(scripts.get_revision("022_merge_budget_cli").down_revision) == {
        "018_add_operation_budget_reservations",
        "021_deployment_identity",
    }
    assert (
        scripts.get_revision("021_deployment_identity").down_revision
        == "020_merge_workspace_cli"
    )
    head = scripts.get_revision("020_merge_workspace_cli")
    assert set(head.down_revision) == {
        "019_workspace_operation_state",
        "017_add_workspace_bootstrap_reservations",
    }
    revision = scripts.get_revision("019_workspace_operation_state")
    assert revision.down_revision == "018_create_operation_idempotency"
