"""Code-owned component selection for tools deployment."""

import pytest

from src.orchestration.deployment_manifest import EntryStatus, load_packaged_manifest
from src.orchestration.deployment_workflows import components_for_paths, select_deployment_entries
from src.orchestration.review_cycle import CycleBlockedError


@pytest.mark.parametrize(
    ("path", "component"),
    [
        ("modules/tools/platform/gateway.tf", "tools-platform"),
        ("modules/tools/facade/server.py", "tools-facade"),
        ("modules/tools/scripts/facade_receipt.py", "tools-facade"),
        (".github/workflows/tools-facade-deploy.yml", "tools-facade"),
        ("modules/tools/interceptor/handler.py", "tools-interceptor"),
        ("modules/agent-context/door/server.py", "knowledge-door"),
    ],
)
def test_supported_tools_path_selects_exact_component(path, component):
    assert components_for_paths([path]) == (component,)


def test_platform_change_is_not_skipped_among_documentation():
    assert components_for_paths(["docs/tools/architecture.md", "modules/tools/platform/main.tf"]) == ("tools-platform",)


def test_unsupported_tools_path_is_rejected():
    with pytest.raises(CycleBlockedError, match="deployment_component_unmapped"):
        components_for_paths(["modules/tools/other/x.py"])


def test_unsupported_tools_path_is_not_skipped_among_supported_paths():
    with pytest.raises(CycleBlockedError, match="deployment_component_unmapped"):
        components_for_paths(["docs/tools/README.md", "modules/tools/platform/main.tf", "modules/tools/other/x.py"])


@pytest.mark.parametrize(
    ("path", "entry_id", "workflow_path"),
    [
        ("modules/tools/platform/main.tf", "adp-dev-tools-platform", ".github/workflows/tools-platform-deploy.yml"),
        ("modules/tools/facade/server.py", "adp-dev-tools-facade", ".github/workflows/tools-facade-deploy.yml"),
        ("modules/tools/interceptor/handler.py", "adp-dev-tools-interceptor", ".github/workflows/tools-interceptor-deploy.yml"),
        ("modules/agent-context/door/server.py", "adp-dev-knowledge-door", ".github/workflows/agent-context-deploy.yml"),
    ],
)
def test_changed_path_reaches_exactly_one_packaged_workflow(path, entry_id, workflow_path):
    components = components_for_paths([path])
    entries = select_deployment_entries(load_packaged_manifest(), components, frozenset())
    assert tuple(entries) == (entry_id,)
    assert entries[entry_id].workflow.path == workflow_path
    assert entries[entry_id].status is EntryStatus.UNRESOLVED


def test_facade_change_routes_to_its_own_unresolved_manifest():
    components = components_for_paths(["modules/tools/facade/server.py"])
    entries = select_deployment_entries(load_packaged_manifest(), components, frozenset())
    assert tuple(entries) == ("adp-dev-tools-facade",)
    assert entries["adp-dev-tools-facade"].status is EntryStatus.UNRESOLVED


@pytest.mark.parametrize("path", [".github/workflows/tools-ci.yml", "codebuild/bs-tools-facade-smoke.yml"])
def test_tools_ci_artifacts_do_not_trigger_a_deployment(path):
    assert components_for_paths([path]) == ("documentation",)
