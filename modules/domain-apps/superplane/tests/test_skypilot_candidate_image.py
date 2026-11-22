"""Check that the candidate upgrades the maintained runtime, not its security base."""

from pathlib import Path

IMAGE = Path(__file__).resolve().parents[1] / "images/skypilot"
SCHEMA_CI = (
    Path(__file__).resolve().parents[4] / ".github/workflows/superplane-domain-ci.yml"
)


def test_candidate_wheel_is_hash_pinned_and_installed_after_security_maintenance():
    dockerfile = (IMAGE / "Dockerfile").read_text()
    maintenance = dockerfile.index("/maintenance/install.py /maintenance-input")
    wheel = dockerfile.index("ADD --checksum=sha256:8ff60b16")
    install = dockerfile.index("pip install --no-index --no-deps /tmp/skypilot-0.14.3")
    assert maintenance < wheel < install
    assert "RUN --network=none python -m pip install" in dockerfile
    assert "&& python -m pip check" in dockerfile[install:]
    assert "assert sky.__version__ == '0.14.3'" in dockerfile[install:]
    assert "--uid', '1000'" in dockerfile
    assert (
        dockerfile.index("python /opt/adp-skypilot/protect_request_state.py") > install
    )


def test_candidate_does_not_replace_maintained_providers_or_published_lock():
    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert "adp-superplane-skypilot@sha256:f8d893cf" in dockerfile
    assert "COPY --from=openssh-security" in dockerfile
    assert "COPY --from=rsync-security" in dockerfile
    assert "COPY --from=curl-security" in dockerfile
    assert "COPY --from=python-security /usr/local/lib/python3.10/" in dockerfile
    assert "--no-deps" in dockerfile


def test_parser_ci_imports_same_candidate_wheel_version():
    workflow = SCHEMA_CI.read_text()
    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert "skypilot==0.14.3" in workflow
    assert "assert sky.__version__ == '0.14.3'" in workflow
    assert "skypilot-0.14.3-py3-none-any.whl" in dockerfile


def test_candidate_verifier_runs_maintained_security_suite_after_wheel_import():
    verifier = (IMAGE / "verify_container.py").read_text()
    assert verifier.index("assert sky.__version__=='0.14.3'") < verifier.index(
        '"/opt/adp-security/high-maintenance/verify_runtime.py"'
    )
    assert verifier.index(
        '"/opt/adp-security/high-maintenance/verify_runtime.py"'
    ) < verifier.index('"security_runtime": "passed"')
    maintenance = (IMAGE / "high-maintenance/verify_runtime.py").read_text()
    for check in ("verify_dependencies.py", "verify_critical.py", "verify_tls.py"):
        assert check in maintenance
