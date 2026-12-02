"""Independent skill delivery to old, pinned clients using public artifacts."""

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
SPEC = importlib.util.spec_from_file_location("skills_refresh", CLI / "adp_skills.py")
SKILLS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SKILLS)
# Frozen pre-refresh installer: exercises next-login compatibility on old boxes.
PINNED = Path(__file__).parent / "fixtures/pinned_skills_installer.py"


def archive(text="published", extra=()):
    output = io.BytesIO()
    files = [
        ("MANIFEST.json", json.dumps({"version": "1.0.0", "skills": [{"name": "example", "clients": ["codex", "claude-code"]}]}).encode()),
        ("skills/example/SKILL.md", text.encode()),
        ("_shared/template.md", text.encode()),
    ]
    with tarfile.open(fileobj=output, mode="w:gz") as package:
        for name, body in [*files, *extra]:
            member = tarfile.TarInfo(name)
            if body is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "/tmp"
                package.addfile(member)
            else:
                member.size = len(body)
                package.addfile(member, io.BytesIO(body))
    return output.getvalue()


@pytest.fixture
def server():
    state = {"archive": archive(), "offline": False, "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler protocol
            state["owner_session"] = (self.path, self.headers.get("Authorization"))
            body = json.dumps({"access_token": "fixture-owner-token", "gateway_url": state["url"], "expires_at": "2099-01-01T00:00:00Z"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler protocol
            state["seen"].append((self.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
            if state["offline"]:
                self.send_error(503)
                return
            if state.get("redirect"):
                self.send_response(302)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            body = state["archive"]
            if self.path.endswith(".sha256"):
                body = state.get("checksum", hashlib.sha256(body).hexdigest().encode())
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{http.server_port}/api"
    try:
        yield state
    finally:
        http.shutdown()
        thread.join()
        http.server_close()


def bundle(tmp_path, text="bundled"):
    source = tmp_path / "bundle"
    source.mkdir()
    body = archive(text)
    SKILLS.unpack(body, hashlib.sha256(body).hexdigest(), source)
    return source


@pytest.mark.parametrize("client,folder", [("codex", ".codex"), ("claude-code", ".claude")])
def test_refresh_survives_pinned_login_and_preserves_edits(tmp_path, server, client, folder):
    home = tmp_path / "home"
    source = bundle(tmp_path)
    subprocess.run([sys.executable, str(PINNED), "--client", client, "--source", str(source), "--home", str(home)], check=True)
    target = home / folder / "skills/example"
    assert (target / "SKILL.md").read_text() == "bundled"
    assert SKILLS.refresh(client, server["url"], home)
    marker = json.loads((target / ".adp-provenance.json").read_text())
    assert (Path(marker["bundle"]) / "_shared/template.md").read_text() == "published"
    assert not (target.parent / "_shared").exists()
    subprocess.run([sys.executable, str(PINNED), "--client", client, "--source", str(source), "--home", str(home)], check=True)
    SKILLS.sync(client, source, home)
    assert (target / "SKILL.md").read_text() == "published"
    # Same manifest version, different archive contents must still refresh.
    server["archive"] = archive("new revision")
    assert SKILLS.refresh(client, server["url"], home)
    assert (target / "SKILL.md").read_text() == "new revision"
    (target / "SKILL.md").write_text("my changes")
    before = (target / ".adp-provenance.json").read_bytes()
    server["archive"] = archive("later revision")
    assert SKILLS.refresh(client, server["url"], home)
    assert (target / "SKILL.md").read_text() == "my changes"
    assert (target / ".adp-provenance.json").read_bytes() == before
    SKILLS.remove(home)
    assert (target / "SKILL.md").read_text() == "my changes"
    assert all(auth is None and cookie is None for _, auth, cookie in server["seen"])


def test_offline_cache_is_verified_and_scoped_to_gateway(tmp_path, server, capsys):
    assert SKILLS.refresh("codex", server["url"], tmp_path)
    server["offline"] = True
    assert SKILLS.refresh("claude-code", server["url"], tmp_path)
    assert "using verified cached skills" in capsys.readouterr().err
    assert (tmp_path / ".claude/skills/example/SKILL.md").read_text() == "published"
    assert not SKILLS.refresh("claude-code", server["url"].replace("/api", "/other/api"), tmp_path)
    cached = next((tmp_path / ".adp/skills-cache").rglob("archive.tar.gz"))
    cached.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="checksum mismatch"):
        SKILLS.refresh("codex", server["url"], tmp_path)
    assert (tmp_path / ".codex/skills/example/SKILL.md").read_text() == "published"


@pytest.mark.parametrize(
    "extra",
    [
        [("../../escaped", b"bad")],
        [("/absolute", b"bad")],
        [("skills/../escaped", b"bad")],
        [("skills/example/link", None)],
        [("example/SKILL.md", b"collision")],
        [("skills/example/.adp-provenance.json", b"{}")],
        [("skills/example/big", b"0" * (4 * 1024 * 1024))],
    ],
)
def test_bad_archive_preserves_installed_skills_and_cache(tmp_path, server, extra):
    SKILLS.refresh("codex", server["url"], tmp_path)
    pointer = next((tmp_path / ".adp/skills-cache").rglob("current.json"))
    before = pointer.read_bytes()
    server["archive"] = archive("bad release", extra)
    with pytest.raises(ValueError):
        SKILLS.refresh("codex", server["url"], tmp_path)
    assert pointer.read_bytes() == before
    assert (tmp_path / ".codex/skills/example/SKILL.md").read_text() == "published"
    assert not list(pointer.parent.glob(".stage-*"))
    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("fault", ["checksum", "redirect", "invalid_manifest", "truncated"])
def test_invalid_publication_never_replaces_working_skills(tmp_path, server, fault):
    SKILLS.refresh("codex", server["url"], tmp_path)
    if fault == "checksum":
        server["checksum"] = b"0" * 64
    elif fault == "redirect":
        server["redirect"] = True
    elif fault == "invalid_manifest":
        server["archive"] = archive(extra=[("skills/MANIFEST.json", b"[]")])
    else:
        server["archive"] = b"truncated download"
    with pytest.raises((ValueError, tarfile.TarError)):
        SKILLS.refresh("codex", server["url"], tmp_path)
    assert (tmp_path / ".codex/skills/example/SKILL.md").read_text() == "published"
    assert not any(path == "/unexpected" for path, _, _ in server["seen"])


def test_failed_staging_does_not_publish_or_replace(tmp_path, server, monkeypatch):
    SKILLS.refresh("codex", server["url"], tmp_path)
    pointer = next((tmp_path / ".adp/skills-cache").rglob("current.json"))
    before = pointer.read_bytes()
    server["archive"] = archive("new revision")
    rename = Path.rename

    def fail_publish(path, target):
        if path.name == "ready":
            raise OSError("interrupted write")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(OSError, match="interrupted"):
        SKILLS.refresh("codex", server["url"], tmp_path)
    assert pointer.read_bytes() == before
    assert (tmp_path / ".codex/skills/example/SKILL.md").read_text() == "published"


def test_standalone_helper_uses_old_cli_gateway_without_writing_pinned_bundle(tmp_path, server):
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    for name in ("adp", "adp_common.py", "adp_deployments.py"):
        shutil.copy2(CLI / name, pinned / name)
    (pinned / "adp").chmod(0o755)  # Match the installer, not the source file's non-executable mode.
    shutil.copy2(PINNED, pinned / "adp_skills.py")
    source = bundle(tmp_path)
    shutil.copytree(source, pinned / "skills")
    before = SKILLS.fingerprint(pinned)
    home = tmp_path / "home"
    config = home / ".bedrock-gateway/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"gateway_url": server["url"]}))
    helper = home / "updater.py"
    shutil.copy2(CLI / "adp_skills.py", helper)
    # The subprocess uses an absolute Python path. No machine-installed adp may
    # hide an incomplete pinned fixture or influence Gateway discovery.
    env = {**os.environ, "HOME": str(home), "PATH": str(pinned), "ADP_HOME": str(pinned)}
    result = subprocess.run(
        [sys.executable, str(helper), "--refresh", "--client", "codex", "--home", str(home)], env=env, capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    assert (home / ".codex/skills/example/SKILL.md").read_text() == "published"
    assert SKILLS.fingerprint(pinned) == before
    assert not list(pinned.rglob("__pycache__"))
    assert not (home / ".bedrock-gateway/tokens.json").exists()
    assert not (home / ".codex/config.toml").exists()


def test_shell_skills_only_fetches_and_rejects_unknown_explicit_selection(tmp_path, server):
    config = tmp_path / ".bedrock-gateway/config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"gateway_url": server["url"]}))
    command = ["bash", str(CLI / "adp"), "codex", "setup", "--skills-only"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".codex/skills/example/SKILL.md").read_text() == "published"
    count = len(server["seen"])
    result = subprocess.run(command[:2] + ["--deployment", "unknown"] + command[2:], capture_output=True, text=True, timeout=20)
    assert result.returncode != 0
    assert len(server["seen"]) == count


def test_shell_explicit_deployment_overrides_saved_gateway(tmp_path, server):
    for name in ("first", "second"):
        url = server["url"].replace("/api", f"/{name}/api")
        result = subprocess.run(
            [sys.executable, str(CLI / "adp_deployments.py"), "--json", "add", name, "--url", url], capture_output=True, text=True, timeout=20
        )
        assert result.returncode == 0, result.stderr
    result = subprocess.run(
        ["bash", str(CLI / "adp"), "--deployment", "second", "codex", "setup", "--skills-only"], capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    assert server["seen"] and all(path.startswith("/second/api/cli/") for path, _, _ in server["seen"])


def test_managed_owner_identity_resolves_public_gateway_without_forwarding_token(tmp_path, server):
    env = {
        **os.environ,
        "ADP_CREW_TOOLS_URL": server["url"].removesuffix("/api"),
        "ADP_CREW_TOOLS_TOKEN": "a" * 64,
        "ADP_CREW_RUN_ID": "11111111-2222-4333-8444-555555555555",
    }
    result = subprocess.run(["bash", str(CLI / "adp"), "codex", "setup", "--skills-only"], env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert server["owner_session"] == ("/agent/orchestration/owner-session", "Bearer " + "a" * 64)
    assert all(auth is None and cookie is None for _, auth, cookie in server["seen"])
    assert "fixture-owner-token" not in result.stdout + result.stderr
    assert (tmp_path / ".codex/skills/example/SKILL.md").read_text() == "published"


@pytest.mark.parametrize(
    "url", ["http://adp.example.com", "https://user:secret@adp.example.com", "https://adp.example.com?token=x", "https://adp.example.com/#x"]
)
def test_invalid_origin_rejected(url):
    with pytest.raises(ValueError):
        SKILLS.gateway_url(url)
