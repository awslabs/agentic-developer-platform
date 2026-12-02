"""Exercise the packaged SkyPilot API without cloud credentials or network access.

Run: python verify_container.py IMAGE (requires Docker and PyYAML on the host).
Uses the deployed command and USER environment from the Kubernetes manifest,
with a temporary writable HOME and SQLite for this isolated compatibility test.
Live Postgres, IRSA and provisioning acceptance remain separate.
"""

import argparse
import json
import subprocess
import time
import uuid
from pathlib import Path

import yaml


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument(
        "--expected-version", choices=("0.14.3", "0.12.3"), default="0.14.3"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    manifests = yaml.safe_load_all((root / "k8s/40-skypilot-api.yaml").read_text())
    deployment = next(d for d in manifests if d and d["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    container = next(c for c in pod["containers"] if c["name"] == "skypilot-api")
    username = next(e["value"] for e in container["env"] if e["name"] == "USER")
    name = "security-skypilot-" + uuid.uuid4().hex[:12]
    volume = name + "-home"
    remote_wheel = None

    def run(*command, timeout=120):
        return subprocess.check_output(command, text=True, timeout=timeout).strip()

    def execute(code):
        return run("docker", "exec", name, "python3", "-c", code)

    def healthy():
        for _ in range(90):
            try:
                result = execute(
                    "import json,urllib.request; print(urllib.request.urlopen('http://127.0.0.1:46580/api/health',timeout=2).read().decode())"
                )
                health = json.loads(result)
                assert (
                    health["status"] == "healthy"
                    and health["version"] == args.expected_version
                )
                return health
            except subprocess.CalledProcessError:
                if (
                    run("docker", "inspect", name, "--format", "{{.State.Running}}")
                    != "true"
                ):
                    raise RuntimeError(run("docker", "logs", name)) from None
                time.sleep(1)
        raise RuntimeError("API startup timeout: " + run("docker", "logs", name))

    try:
        if args.expected_version == "0.12.3":
            run(
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--entrypoint",
                "python3",
                args.image,
                "-S",
                "-c",
                "from pathlib import Path; home=Path('/home/sky'); "
                "assert home.stat().st_uid==1000; "
                "paths=[home/name for name in ('.sky','.ssh')]; "
                "assert all(p.stat().st_uid==1000 for root in paths if root.exists() "
                "for p in [root,*root.rglob('*')])",
            )
        run(
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "0",
            "--mount",
            f"type=volume,source={volume},target=/test-home",
            args.image,
            "chown",
            "1000:1000",
            "/test-home",
        )
        run(
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--network",
            "none",
            "--cpus",
            "2",
            "--memory",
            "3g",
            "--user",
            str(pod["securityContext"]["runAsUser"])
            + ":"
            + str(pod["securityContext"]["runAsGroup"]),
            "--mount",
            f"type=volume,source={volume},target=/test-home",
            "-e",
            "HOME=/test-home",
            "-e",
            "USER=" + username,
            "-e",
            "AWS_EC2_METADATA_DISABLED=true",
            "-e",
            "SKYPILOT_DISABLE_USAGE_COLLECTION=1",
            "-e",
            "SKYPILOT_API_SERVER_ENDPOINT=http://127.0.0.1:46580",
            args.image,
            *container["command"],
            *container["args"],
        )
        healthy()
        execute(
            "import os,sys,ssl,sqlite3,bz2,lzma,ctypes,getpass; assert os.getuid()==1000; assert getpass.getuser()=='sky'; assert sys.version_info[:3]==(3,10,22)"
        )
        execute(
            "import sky,OpenSSL,cryptography,anyio; assert sky.__version__=="
            + repr(args.expected_version)
        )
        execute(Path(__file__).with_name("verify_nebius_spot.py").read_text())
        if args.expected_version == "0.12.3":
            execute(
                Path(__file__).with_name("verify_aws_native_cleanup.py").read_text()
            )
            execute(
                "import inspect; "
                "from sky.provision.nebius import instance,utils,adp_nebius_cleanup; "
                "assert '_adp_cleanup.wait_instances(terminated_ids)' in inspect.getsource(instance.terminate_instances); "
                "assert 'adp_nebius_cleanup' in inspect.getsource(utils.delete_security_group)"
            )
            remote_wheel = json.loads(
                run(
                    "docker",
                    "exec",
                    name,
                    "python3",
                    "-c",
                    Path(__file__).with_name("verify_nebius_wheel.py").read_text(),
                    timeout=240,
                )
            )
        execute(
            "import sky; task=sky.Task.from_yaml_config({'name':'security-test','resources':{'cloud':'aws','cpus':'4+','memory':'16+'},'run':'echo ok'}); assert task.run=='echo ok'; assert str(next(iter(task.resources)).cloud).lower()=='aws'"
        )
        completed = execute(
            "import sky; request_id=sky.status(); assert sky.get(request_id) == []; print('ADP_REQUEST_ID=' + request_id)"
        )
        completed_id = next(
            line.removeprefix("ADP_REQUEST_ID=")
            for line in completed.splitlines()
            if line.startswith("ADP_REQUEST_ID=")
        )
        run("docker", "exec", name, "python3", "-m", "pip", "check")
        run(
            "docker",
            "exec",
            name,
            "python3",
            "/opt/adp-security/high-maintenance/verify_runtime.py",
            timeout=240,
        )
        kubectl = json.loads(
            run(
                "docker",
                "exec",
                name,
                "kubectl",
                "version",
                "--client=true",
                "-o",
                "json",
            )
        )
        assert kubectl["clientVersion"]["gitVersion"] == "v1.35.9"
        request_rows = (
            "import json,sqlite3; from pathlib import Path; "
            "connection=sqlite3.connect('file:' + str(Path.home() / "
            "'.sky/api_server/requests.db') + '?mode=ro', uri=True); "
            "print(json.dumps(connection.execute('SELECT request_id,status "
            "FROM requests ORDER BY request_id').fetchall()))"
        )
        retained = json.loads(execute(request_rows))
        assert [completed_id, "SUCCEEDED"] in retained
        run("docker", "restart", "--time", "10", name)
        healthy()
        if args.expected_version == "0.14.3":
            assert [completed_id, "SUCCEEDED"] in json.loads(execute(request_rows))
            execute("import sky; assert sky.get(" + repr(completed_id) + ") == []")
        else:
            # Existing 0.12.3 has no retained-request contract. Verify restart
            # health and a new request; never claim migration or replay safety.
            execute("import sky; assert sky.get(sky.status()) == []")
        print(
            json.dumps(
                {
                    "image": args.image,
                    "health": "passed",
                    "restart": "passed with completed request identity and result retained"
                    if args.expected_version == "0.14.3"
                    else "passed; legacy request retention not claimed",
                    "skypilot": args.expected_version,
                    "status_request_roundtrip": "passed",
                    "task_parser": "passed",
                    "security_runtime": "passed",
                    "remote_wheel": remote_wheel,
                    "uid": 1000,
                    "python": "3.10.22",
                    "kubectl": "v1.35.9",
                    "cloud_network": "disabled",
                    "live_postgres_and_provisioning": "not tested",
                }
            )
        )
    finally:
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        subprocess.run(
            ["docker", "volume", "rm", volume],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


if __name__ == "__main__":
    main()
