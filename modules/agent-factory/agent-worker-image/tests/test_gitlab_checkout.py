import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib.gitlab_checkout import credential, prepare


def test_git_credential_is_limited_to_exact_product_remote(tmp_path):
    path = tmp_path / "token"
    path.write_text("scoped-fixture-token")
    env = {"ADP_GITLAB_INSTANCE": "https://adp.example/gitlab", "TARGET_REPO": "tenant/product/repo", "ADP_GITLAB_TOKEN_FILE": str(path)}
    fields = {"protocol": "https", "host": "adp.example", "path": "gitlab/tenant/product/repo.git"}
    assert credential(fields, env) == "scoped-fixture-token"
    for change in ({"protocol": "http"}, {"host": "elsewhere.example"}, {"path": "gitlab/other/product/repo.git"}, {"path": ""}):
        assert credential(fields | change, env) is None


def test_cross_product_session_is_rejected_before_token_file_or_clone(tmp_path):
    envelope = {"product_id": "product-a", "project_id": "project-a", "source_ref": {"repo": "tenant/product/repo", "issue": 12}}
    session = {"instance": "https://adp.example/gitlab", "repository": "tenant/product/repo", "issue": 12,
               "product_id": "product-b", "adp_project_id": "project-a", "token": "must-not-be-written"}
    with pytest.raises(RuntimeError, match="does not match"):
        prepare(session, envelope, tmp_path / "repo", tmp_path)
    assert list(tmp_path.iterdir()) == []
