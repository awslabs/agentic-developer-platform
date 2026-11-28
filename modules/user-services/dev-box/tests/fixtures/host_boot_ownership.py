"""Root-only, temporary-filesystem proof; invoked by test_host_boot_lifecycle."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

IMAGE = Path(__file__).resolve().parents[2] / "image"
sys.path.insert(0, str(IMAGE.parents[2] / "agent-factory" / "agent" / "scripts"))
spec = importlib.util.spec_from_file_location("owned_restore", IMAGE / "restore_crew_host.py")
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)
AGENT, OWNER, CREW = 65531, 65532, 65533


def actor(uid, cwd, target, *, write=False):
    pid = os.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            os.setgroups([CREW])
            os.setgid(uid)
            os.setuid(uid)
            with open(target, "a" if write else "rb") as stream:
                stream.write("owner edit") if write else stream.read()
        except PermissionError:
            os._exit(1)
        except Exception:
            os._exit(2)
        os._exit(0)
    return os.waitpid(pid, 0)[1] >> 8


def main():
    assert os.geteuid() == 0
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="adp-host-ownership-") as temporary:
        base = Path(temporary)
        home, root = base / "home", base / "run"
        home.mkdir(mode=0o700)
        root.mkdir(mode=0o700)
        state = home / ".adp-host"
        state.mkdir(mode=0o700)
        owner = state / "home" / "ec2-user"
        owner.mkdir(parents=True, mode=0o700)
        os.chown(owner, OWNER, OWNER)
        note = owner / "design.md"
        note.write_text("preserve")
        os.chown(note, OWNER, OWNER)
        keys = state / "ssh-host-keys"
        keys.mkdir(mode=0o700)
        private = keys / "ssh_host_ed25519_key"
        private.write_text("fixture-private-key")
        public = keys / "ssh_host_ed25519_key.pub"
        public.write_text("fixture-public-key")
        public.chmod(0o644)
        (owner / "host-certificate.pem").symlink_to(root / "crew-host" / "client-ca.pem")
        shared = state / "workspace"
        shared.mkdir(mode=0o2775)
        os.chown(shared, OWNER, CREW)
        shared.chmod(0o2775)
        protected = [state, owner, note, keys, private, public, shared]
        before = {str(p.relative_to(home)): (p.stat().st_uid, p.stat().st_gid, stat.S_IMODE(p.stat().st_mode)) for p in protected}
        pem, key = base / "client.pem", base / "client.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=fixture",
                        "-keyout", str(key), "-out", str(pem)], check=True, capture_output=True)
        certificate = pem.read_text()
        scope = {"run_id": "first-run", "tenant_id": "tenant", "user_id": "owner", "box_id": "box",
                 "instance_ref": "i-11111111", "private_ip": "10.2.3.4", "profile_revision": "old-image",
                 "lease_generation": 1, "restore_manifest_version": 0, "checkpoint_id": None, "manifest_sha256": None}

        def trust(current):
            (root / "crew-host").mkdir(mode=0o700)
            (root / "crew-host" / "client-ca.pem").write_text(certificate)
            authority = {k: current[k] for k in restore.SCOPE_FIELDS}
            authority["gateway_fingerprint"] = hashlib.sha256(restore.ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()
            (root / "crew-host.json").write_text(json.dumps(authority))
            (root / "crew-model.json").write_text(json.dumps({"run_id": current["run_id"], "lease_generation": current["lease_generation"]}))
            (root / "crew-checkpoints.json").write_text(json.dumps({
                "run_id": current["run_id"], "lease_generation": current["lease_generation"], "enabled": False,
            }))
            for path in (root / "crew-host" / "client-ca.pem", root / "crew-host.json",
                         root / "crew-model.json", root / "crew-checkpoints.json"):
                path.chmod(0o600)

        common = dict(home=home, root=root, uid=0, agent_uid=AGENT, agent_gid=CREW, run=lambda *a, **k: None)
        trust(scope)
        assert restore.ensure_host(scope, None, **common) == "restored"
        assert home.stat().st_uid == AGENT
        assert before == {str(p.relative_to(home)): (p.stat().st_uid, p.stat().st_gid, stat.S_IMODE(p.stat().st_mode)) for p in protected}
        # The owner cwd represents their bind-mounted home, without any real mounts.
        assert actor(OWNER, owner, "design.md", write=True) == 0
        assert actor(AGENT, home, ".adp-host/ssh-host-keys/ssh_host_ed25519_key") == 1
        assert actor(OWNER, owner, "../../ssh-host-keys/ssh_host_ed25519_key") == 1
        for generation, instance in [(1, "i-11111111"), (2, "i-22222222")]:
            shutil.rmtree(root)
            root.mkdir(mode=0o700)
            current = {**scope, "run_id": f"run-{generation + 1}", "lease_generation": generation,
                       "instance_ref": instance, "profile_revision": "old-image" if generation == 1 else "new-image"}
            trust(current)
            assert restore.ensure_host(current, None, **common) == "resumed"
            assert before == {str(p.relative_to(home)): (p.stat().st_uid, p.stat().st_gid, stat.S_IMODE(p.stat().st_mode)) for p in protected}
            assert note.read_text() == "preserveowner edit" and private.read_text() == "fixture-private-key"
        # A same-box marker does not excuse an attacker-owned or writable host tree.
        shutil.rmtree(root)
        root.mkdir(mode=0o700)
        trust(scope)
        for uid, mode in [(AGENT, 0o700), (0, 0o770)]:
            os.chown(state, uid, 0)
            state.chmod(mode)
            try:
                restore.ensure_host(scope, None, **common)
            except (ValueError, OSError):
                pass
            else:
                raise AssertionError("tampered protected state accepted")
            assert not (root / "crew-ready").exists()
            os.chown(state, 0, 0)
            state.chmod(0o700)
        held = home / ".held-host-state"
        state.rename(held)
        state.symlink_to(held, target_is_directory=True)
        try:
            restore.ensure_host(scope, None, **common)
        except (ValueError, OSError):
            pass
        else:
            raise AssertionError("symlinked protected state accepted")
    print(json.dumps({"status": "passed", "distinct_uids": [0, AGENT, OWNER], "crew_gid": CREW,
                      "boots": 3, "protected_entries": len(protected), "tamper_cases": 3,
                      "private_key_access_denied": ["agent", "owner"], "live_operations": False}))


if __name__ == "__main__":
    main()
