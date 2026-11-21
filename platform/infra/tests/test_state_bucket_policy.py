"""Check access boundaries against policy bytes from Terraform's real plan."""

import fnmatch
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "arn:aws:s3:::fixture-private-state"
ALPHA = "arn:aws:iam::444455556666:role/ADP-Agent-alpha"
BETA = "arn:aws:iam::777788889999:role/reviewed/ADP-Agent-beta"
ALPHA_KEY = (
    "test/modules/superplane-workspaces/v2/org-alpha/workspace-alpha/terraform.tfstate"
)
BETA_KEY = (
    "test/modules/superplane-workspaces/v2/org-beta/workspace-beta/terraform.tfstate"
)


def values(value):
    return value if isinstance(value, list) else [value]


def grants(policy, principal, action, resource, prefix=None):
    """Evaluate only positive bucket grants, not identity policies or TLS denial."""
    for statement in policy["Statement"]:
        if statement["Effect"] != "Allow":
            continue
        assert set(statement["Principal"]) == {"AWS"}
        assert statement["Principal"]["AWS"] != "*"
        if statement["Principal"]["AWS"] != principal:
            continue
        if not any(fnmatch.fnmatchcase(action, v) for v in values(statement["Action"])):
            continue
        if not any(
            fnmatch.fnmatchcase(resource, v) for v in values(statement["Resource"])
        ):
            continue
        condition = statement.get("Condition", {})
        if condition:
            assert set(condition) == {"StringLike"}
            assert set(condition["StringLike"]) == {"s3:prefix"}
            if prefix is None or not any(
                fnmatch.fnmatchcase(prefix, pattern)
                for pattern in condition["StringLike"]["s3:prefix"]
            ):
                continue
        return True
    return False


def test_state_policy_defaults_and_cross_workspace_access_boundaries(tmp_path):
    result = subprocess.run(
        [
            "terraform",
            "test",
            "-no-color",
            "-json",
            "-verbose",
            "-filter=tests/state_bucket_policy.tftest.hcl",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    (tmp_path / "terraform-events.jsonl").write_text(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    # Expected validation failures emit an empty plan. Terraform's verdict above
    # verifies them; only the two valid configurations have resource changes.
    plans = [
        e["test_plan"]
        for e in events
        if e["type"] == "test_plan" and e["test_plan"].get("resource_changes")
    ]
    assert len(plans) == 2
    policies = []
    for plan in plans:
        changes = [r for r in plan["resource_changes"] if r["mode"] == "managed"]
        assert len(changes) == 1
        assert (
            changes[0]["address"]
            == "aws_s3_bucket_policy.terraform_state_cross_account"
        )
        policies.append(json.loads(changes[0]["change"]["after"]["policy"]))
    core = next(p for p in policies if len(p["Statement"]) == 1)
    configured = next(p for p in policies if len(p["Statement"]) == 7)
    assert not grants(core, ALPHA, "s3:GetObject", BUCKET + "/" + ALPHA_KEY)
    for principal, own, other in [
        (ALPHA, ALPHA_KEY, BETA_KEY),
        (BETA, BETA_KEY, ALPHA_KEY),
    ]:
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
            assert grants(configured, principal, action, BUCKET + "/" + own)
            for denied in (
                other,
                "test/platform/terraform.tfstate",
                own + ".unreviewed",
                own.replace("test/", "prod/"),
            ):
                assert not grants(configured, principal, action, BUCKET + "/" + denied)
        for action in ("s3:ListBucket", "s3:ListBucketVersions"):
            assert grants(configured, principal, action, BUCKET, own)
            assert grants(
                configured,
                principal,
                action,
                BUCKET,
                own.rsplit("/", 1)[0] + "/workspaces/default/",
            )
            for denied in (None, "", "test/", other, own.rsplit("/", 2)[0] + "/other/"):
                assert not grants(configured, principal, action, BUCKET, denied)
        for action in ("s3:GetBucketVersioning", "s3:GetBucketLocation"):
            assert grants(configured, principal, action, BUCKET)
        assert not grants(configured, principal, "s3:PutBucketPolicy", BUCKET)
    for stranger in (
        "arn:aws:iam::999900001111:role/ADP-Agent-alpha",
        ALPHA + "-other",
        "*",
    ):
        assert not grants(
            configured, stranger, "s3:GetObject", BUCKET + "/" + ALPHA_KEY
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        test_state_policy_defaults_and_cross_workspace_access_boundaries(
            Path(directory)
        )
    print("State bucket policy: Terraform validation and access boundaries passed.")
