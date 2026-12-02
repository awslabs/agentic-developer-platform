"""Check runner ownership against explicitly reviewed instance source boundaries."""

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

RUNNERS = Path(__file__).resolve().parents[1]
GITLAB = RUNNERS.parent
REPO = next(parent for parent in RUNNERS.parents if (parent / ".git").exists())
# PR #10844's reviewed source adds opt-in registry maintenance, backup coverage,
# and retained legacy ownership inputs. Both full original-backend plans proved
# zero managed-resource changes. Further instance changes require a new source
# review; never derive this pin from HEAD or skip unchanged/untracked guards.
REVIEWED_INSTANCE_BASELINE = "8af691851216633c4d5d098c3c79b67014a616bf"
# Keep the original manifest bytes separate: the optional credential-preparation
# reference must still be reconstructed exactly, even after an instance review.
REVIEWED_RECONCILER_BASELINE = "b93f5ca065f57e18103b1265783a26b8ba819096"
INSTANCE_PATH = "modules/source-control/gitlab/infra"
RECONCILER_PATH = f"{INSTANCE_PATH}/home-reconciler.yaml"


def assert_reviewed_instance_source(
    repo, baseline=REVIEWED_INSTANCE_BASELINE, reconciler_baseline=REVIEWED_RECONCILER_BASELINE
):
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True).stdout

    changed = set(git("diff", "--name-only", "--no-renames", "-z", baseline, "--", INSTANCE_PATH)
                  .decode().rstrip("\0").split("\0")) - {""}
    unexpected = changed - {RECONCILER_PATH}
    if unexpected:
        raise AssertionError(f"GitLab instance sources changed since reviewed baseline: {sorted(unexpected)}")
    if git("ls-files", "--others", "--exclude-standard", "-z", "--", INSTANCE_PATH):
        raise AssertionError("Untracked instance sources found")

    # Reviewed exceptions: optional credential preparation and native placement
    # for the reconciler's private AWS dependencies (PR #10690).
    # Reconstruct it from the fixed RC11 bytes: no other manifest field, mode,
    # Terraform file or new source is exempted from the original boundary.
    original = git("show", f"{reconciler_baseline}:{RECONCILER_PATH}")
    anchor = (b"            - configMapRef:\n"
              b"                name: adp-gitlab-runtime\n"
              b"                optional: true\n"
              b"          env:\n")
    reviewed = (b"            - configMapRef:\n"
                b"                name: adp-gitlab-runtime\n"
                b"                optional: true\n"
                b"            - configMapRef:\n"
                b"                name: adp-gitlab-credential-preparation\n"
                b"                optional: true\n"
                b"          env:\n")
    if original.count(anchor) != 1:
        raise AssertionError("Reviewed RC11 reconciler envFrom anchor changed")
    if git("diff", "--summary", "--no-renames", baseline, "--", RECONCILER_PATH):
        raise AssertionError("Reviewed reconciler file type, mode or existence changed")
    placement_anchor = b"    spec:\n      serviceAccountName: gitlab-home-reconciler\n"
    placement = (b"    spec:\n"
                 b"      # Credential refresh needs private AWS endpoints on the native node network.\n"
                 b"      nodeSelector:\n"
                 b"        karpenter.sh/nodepool: general-purpose\n"
                 b"      serviceAccountName: gitlab-home-reconciler\n")
    if original.count(placement_anchor) != 1:
        raise AssertionError("Reviewed reconciler placement anchor changed")
    expected = original.replace(anchor, reviewed, 1).replace(placement_anchor, placement, 1)
    metadata_anchor = b"  template:\n    metadata:\n      labels:\n"
    protected_metadata = (b"  template:\n    metadata:\n"
                          b"      annotations:\n"
                          b'        karpenter.sh/do-not-disrupt: "true"\n'
                          b"      labels:\n")
    if expected.count(metadata_anchor) != 1:
        raise AssertionError("Reviewed reconciler template metadata changed")
    expected = expected.replace(metadata_anchor, protected_metadata, 1)
    if (repo / RECONCILER_PATH).read_bytes() != expected:
        raise AssertionError("Reconciler differs from the exact reviewed optional credential-preparation reference")


def blocks(source):
    return set(re.findall(r'^\s*(resource|data|module)\s+"([^"]+)"(?:\s+"([^"]+)")?\s*\{',
                          source, flags=re.MULTILINE))


class StateBoundaryTests(unittest.TestCase):
    def test_ci_fetches_reviewed_baseline_and_runs_boundary_checks(self):
        document = yaml.load((REPO / ".github/workflows/gitlab-runners-check.yml").read_text(), Loader=yaml.BaseLoader)
        steps = document["jobs"]["check"]["steps"]
        checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], "0")
        self.assertTrue(any('python3 -m pytest modules/source-control/gitlab/runners/tests/test_state_boundary.py -q'
                            in step.get("run", "") for step in steps))

    def test_runners_have_their_own_s3_backend(self):
        versions = (RUNNERS / "versions.tf").read_text()
        backend = (REPO / "environments/dev/modules/gitlab-runners-backend.tfvars.example").read_text()
        instance_backend = (REPO / "environments/dev/modules/gitlab-backend.tfvars").read_text()
        self.assertEqual(versions.count('backend "s3" {}'), 1)
        self.assertEqual(re.findall(r'^key\s*=\s*"([^"]+)"', backend, re.MULTILINE),
                         ["dev/modules/gitlab-runners/terraform.tfstate"])
        self.assertIn('encrypt = true', backend)
        self.assertNotIn('key = ', versions)
        self.assertNotIn('dev/modules/gitlab-runners/terraform.tfstate', instance_backend)
        self.assertIn('dev/modules/gitlab/terraform.tfstate', instance_backend)

    def test_cross_stack_discovery_is_read_only_and_group_bindings_are_inputs(self):
        sources = "\n".join(path.read_text() for path in sorted(RUNNERS.glob("*.tf")))
        declarations = blocks(sources)
        self.assertFalse(any(kind == "module" for kind, _, _ in declarations))
        self.assertEqual({(name, identifier) for kind, name, identifier in declarations
                          if kind == "data" and name == "terraform_remote_state"},
                         {("terraform_remote_state", "platform"),
                          ("terraform_remote_state", "qualification_owner")})
        self.assertFalse(any(kind == "resource" and name in (
            "aws_instance", "aws_lb", "aws_secretsmanager_secret", "aws_secretsmanager_secret_version")
            for kind, name, _ in declarations))
        self.assertEqual({identifier for kind, name, identifier in declarations
                          if kind == "resource" and name == "aws_ssm_parameter"},
                         {"manager_alive", "registration_receipt"})
        self.assertEqual({identifier for kind, name, identifier in declarations
                          if kind == "data" and name == "aws_ssm_parameter"},
                         {"runner_url", "ca_secret_arn", "gateway_url"})
        main = (RUNNERS / "main.tf").read_text()
        self.assertIn('for group_id, group in var.groups', main)
        self.assertIn('backend = "s3"', main)
        self.assertIn('key    = var.platform_state.key', main)
        self.assertEqual(main.count('with_decryption = false'), 3)
        normalized_main = re.sub(r"\s+", " ", main)
        self.assertIn('data "aws_ssm_parameter" "gateway_url" { '
                      'name = "/adp/${var.environment}/gateway/apigw-invoke-url" '
                      'with_decryption = false', normalized_main)
        variables = (RUNNERS / "variables.tf").read_text()
        self.assertIn('var.platform_state.key == "${var.environment}/platform/terraform.tfstate"', variables)

    def test_qualification_discovery_preserves_original_owner_and_retained_groups(self):
        qualification = re.sub(r"\s+", " ", (RUNNERS / "qualification.tf").read_text())
        self.assertIn('data "terraform_remote_state" "qualification_owner" { '
                      'count = var.qualification_run_id == null ? 0 : 1 backend = "s3" config = { '
                      'bucket = var.platform_state.bucket '
                      'key = "${var.environment}/modules/gitlab-runners/terraform.tfstate" '
                      'region = var.aws_region } }', qualification)
        scope = qualification.split('resource "terraform_data" "qualification_scope" {', 1)[1]
        for required in (
            'count = var.qualification_run_id == null ? 0 : 1',
            'var.deployment_role_arn == null && var.qualification_parent != null &&',
            'var.platform_state.bucket == "adp-terraform-state-${data.aws_caller_identity.current.account_id}" &&',
            'try(data.terraform_remote_state.qualification_owner[0].outputs.group_tenant_bindings[var.qualification_parent.group_id].tenant_id == var.qualification_parent.tenant_id, false) &&',
            'length(setintersection(toset(keys(var.groups)), toset(keys(try(data.terraform_remote_state.qualification_owner[0].outputs.group_tenant_bindings, {}))))) == 0',
        ):
            self.assertIn(required, scope)

    def test_instance_source_has_not_changed_since_reviewed_baseline(self):
        assert_reviewed_instance_source(REPO)


class InstanceBoundaryRejectionTests(unittest.TestCase):
    """Exercise the real Git boundary, including tracked and untracked changes."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.manifest = self.repo / RECONCILER_PATH
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_bytes(subprocess.run(
            ["git", "show", f"{REVIEWED_RECONCILER_BASELINE}:{RECONCILER_PATH}"],
            cwd=REPO, capture_output=True, check=True).stdout)
        self.terraform = self.manifest.parent / "main.tf"
        self.terraform.write_text('resource "aws_instance" "gitlab" {}\n')
        self.other_manifest = self.manifest.parent / "other.yaml"
        self.other_manifest.write_text("kind: ServiceAccount\n")
        self.git("init", "-q")
        self.git("config", "core.filemode", "true")
        self.git("add", ".")
        self.git("-c", "user.name=Boundary Test", "-c", "user.email=boundary@example.invalid",
                 "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "commit", "-qm", "Reviewed instance")
        self.baseline = self.git("rev-parse", "HEAD").decode().strip()
        self.reviewed_manifest = (REPO / RECONCILER_PATH).read_bytes()
        self.manifest.write_bytes(self.reviewed_manifest)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, check=True).stdout

    def assert_rejected(self, message):
        with self.assertRaisesRegex(AssertionError, message):
            assert_reviewed_instance_source(self.repo, self.baseline, self.baseline)

    def test_accepts_only_reviewed_optional_reference(self):
        assert_reviewed_instance_source(self.repo, self.baseline, self.baseline)
        self.git("add", RECONCILER_PATH)
        assert_reviewed_instance_source(self.repo, self.baseline, self.baseline)

    def test_rejects_adjacent_reconciler_changes(self):
        for before, after in (
            (b"name: adp-gitlab-credential-preparation", b"name: another-config"),
            (b"name: adp-gitlab-credential-preparation\n                optional: true",
             b"name: adp-gitlab-credential-preparation\n                optional: false"),
            (b"          env:\n", b"            - secretRef:\n                name: extra\n          env:\n"),
            (b"replicas: 1", b"replicas: 2"),
            (b"karpenter.sh/nodepool: general-purpose", b"karpenter.sh/nodepool: other"),
            (b'karpenter.sh/do-not-disrupt: "true"', b'karpenter.sh/do-not-disrupt: "false"'),
            (b"serviceAccountName: gitlab-home-reconciler", b"serviceAccountName: another-role"),
            (b"image: REPLACE_WITH_GATEWAY_IMAGE", b"image: another-image"),
            (b"allowPrivilegeEscalation: false", b"allowPrivilegeEscalation: true"),
        ):
            with self.subTest(change=after):
                self.assertIn(before, self.reviewed_manifest)
                self.manifest.write_bytes(self.reviewed_manifest.replace(before, after, 1))
                self.assert_rejected("exact reviewed optional")
                self.git("add", RECONCILER_PATH)
                self.assert_rejected("exact reviewed optional")

    def test_rejects_reference_reordering(self):
        runtime = (b"            - configMapRef:\n"
                   b"                name: adp-gitlab-runtime\n"
                   b"                optional: true\n")
        preparation = runtime.replace(b"adp-gitlab-runtime", b"adp-gitlab-credential-preparation")
        self.assertIn(runtime + preparation, self.reviewed_manifest)
        self.manifest.write_bytes(self.reviewed_manifest.replace(runtime + preparation, preparation + runtime))
        self.assert_rejected("exact reviewed optional")

    def test_rejects_deleted_reconciler(self):
        self.manifest.unlink()
        self.assert_rejected("file type, mode or existence")

    def test_rejects_removed_preparation_reference(self):
        self.manifest.write_bytes(self.git("show", f"{self.baseline}:{RECONCILER_PATH}"))
        self.assert_rejected("exact reviewed optional")

    def test_rejects_reconciler_mode_change(self):
        self.manifest.chmod(0o755)
        self.assert_rejected("file type, mode or existence")

    def test_rejects_reconciler_symlink(self):
        target = self.repo / "replacement.yaml"
        target.write_bytes(self.reviewed_manifest)
        self.manifest.unlink()
        self.manifest.symlink_to(target)
        self.assert_rejected("file type, mode or existence")

    def test_rejects_modified_terraform(self):
        self.terraform.write_text('resource "aws_instance" "other" {}\n')
        self.assert_rejected("sources changed since reviewed baseline")
        self.git("add", str(self.terraform.relative_to(self.repo)))
        self.assert_rejected("sources changed since reviewed baseline")

    def test_rejects_deleted_terraform(self):
        self.terraform.unlink()
        self.assert_rejected("sources changed since reviewed baseline")

    def test_rejects_terraform_mode_change(self):
        self.terraform.chmod(0o755)
        self.assert_rejected("sources changed since reviewed baseline")

    def test_rejects_adjacent_manifest_change(self):
        self.other_manifest.write_text("kind: Deployment\n")
        self.assert_rejected("sources changed since reviewed baseline")

    def test_rejects_new_untracked_and_staged_sources(self):
        new_source = self.manifest.parent / "new.tf"
        new_source.write_text('resource "aws_iam_role" "new" {}\n')
        self.assert_rejected("Untracked instance sources")
        self.git("add", str(new_source.relative_to(self.repo)))
        self.assert_rejected("sources changed since reviewed baseline")


if __name__ == "__main__":
    unittest.main()
