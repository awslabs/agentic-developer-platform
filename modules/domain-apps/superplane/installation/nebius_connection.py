"""Configure one installation-bound Nebius account using standard SkyPilot files.

The setup command receives a private local file or the existing native vault
delivery's ADP_CREDENTIAL_FILE. It never reads arbitrary vault material, creates
provider capacity, or installs a credential broker.
"""

import argparse
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid

import yaml

from .config import LABEL, Refusal, digest, identity, load, require

NAME = "superplane-nebius-credentials"
ANNOTATION = "adp.aws-e.io/nebius-connection"
MOUNT = "/home/sky/.nebius"


def connection(value):
    require(
        isinstance(value, dict)
        and set(value) == {"credential_id", "tenant_id", "project_id"},
        "Nebius connection requires one credential ID, tenant and project",
    )
    try:
        require(
            str(uuid.UUID(value["credential_id"])) == value["credential_id"],
            "Nebius credential ID must be a UUID",
        )
    except (ValueError, TypeError, AttributeError):
        raise Refusal("Nebius credential ID must be a UUID") from None
    for field, prefix in (("tenant_id", "tenant-"), ("project_id", "project-")):
        require(
            isinstance(value[field], str)
            and re.fullmatch(prefix + r"[a-zA-Z0-9]{8,64}", value[field]),
            "Nebius tenant and project must be explicit provider IDs",
        )
    return dict(value)


def project(env, docs):
    """Keep the private mount and project pin in normal installer rendering."""
    if env.get("nebius_connection") is None:
        return
    selected = connection(env["nebius_connection"])
    for doc in docs:
        if doc["kind"] == "ConfigMap" and "desired-config.yaml" in doc.get("data", {}):
            desired = yaml.safe_load(doc["data"]["desired-config.yaml"])
            require(
                isinstance(desired, dict), "SkyPilot desired configuration is invalid"
            )
            previous = desired.get("nebius", {})
            require(
                not previous
                or previous
                == {
                    "tenant_id": selected["tenant_id"],
                    "project_id": selected["project_id"],
                },
                "A different Nebius service configuration already exists",
            )
            desired["nebius"] = {
                key: selected[key] for key in ("tenant_id", "project_id")
            }
            require(
                "nebius" in desired.get("allowed_clouds", []),
                "Installed SkyPilot configuration does not permit Nebius",
            )
            doc["data"]["desired-config.yaml"] = yaml.safe_dump(desired)
            # Public installed binding for the existing backend plugin.
            doc["data"]["nebius-connection.json"] = json.dumps(selected, sort_keys=True)
        if doc["kind"] != "Deployment" or doc["metadata"]["name"] != "skypilot-api":
            continue
        template = doc["spec"]["template"]
        annotations = template["metadata"].setdefault("annotations", {})
        require(
            annotations.get(ANNOTATION, digest(selected)) == digest(selected),
            "Only one Nebius connection may be installed on this service",
        )
        annotations[ANNOTATION] = digest(selected)
        pod = template["spec"]
        backend = [c for c in pod["containers"] if c["name"] == "skypilot-api"]
        require(len(backend) == 1, "The installed SkyPilot backend is ambiguous")
        require(
            any(
                e == {"name": "HOME", "value": "/home/sky"}
                for e in backend[0].get("env", [])
            ),
            "SkyPilot HOME differs",
        )
        volume = {
            "name": NAME,
            "secret": {
                "secretName": NAME,
                "defaultMode": 288,
                "items": [
                    {"key": "credentials.json", "path": "credentials.json"},
                    {"key": "NEBIUS_TENANT_ID.txt", "path": "NEBIUS_TENANT_ID.txt"},
                ],
            },
        }
        mount = {"name": NAME, "mountPath": MOUNT, "readOnly": True}
        existing = [v for v in pod.get("volumes", []) if v["name"] == NAME]
        require(
            not existing or existing == [volume], "Nebius credential volume differs"
        )
        if not existing:
            pod.setdefault("volumes", []).append(volume)
        for container in pod["containers"]:
            mounts = container.get("volumeMounts", [])
            matches = [
                m for m in mounts if m["name"] == NAME or m["mountPath"] == MOUNT
            ]
            require(
                not matches or container is backend[0] and matches == [mount],
                "Nebius material must be mounted only on the SkyPilot backend",
            )
            if container is backend[0] and not matches:
                container.setdefault("volumeMounts", []).append(mount)
        require(
            not any(
                m.get("name") == NAME
                for c in pod.get("initContainers", [])
                for m in c.get("volumeMounts", [])
            ),
            "Init containers must not receive the Nebius credential volume",
        )


def credential_file(path):
    """Read a bounded private file, including an unlinked native-delivery FD."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_mode & 0o077 == 0,
            "Nebius credentials require a private regular file",
        )
        raw = stream.read(65537)
    require(0 < len(raw) <= 65536, "Nebius credentials file size is invalid")
    try:
        value = json.loads(raw)
        subject = value["subject-credentials"]
        require(
            subject.get("type", "JWT") == "JWT"
            and subject["alg"] == "RS256"
            and subject["iss"] == subject["sub"]
            and re.fullmatch(r"serviceaccount-[A-Za-z0-9]{8,64}", subject["iss"])
            and re.fullmatch(r"publickey-[A-Za-z0-9]{8,64}", subject["kid"]),
            "Nebius compute requires an authorized service-account key",
        )
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

        key = load_pem_private_key(subject["private-key"].encode(), password=None)
        require(
            isinstance(key, RSAPrivateKey) and key.key_size >= 2048,
            "Nebius compute requires an RSA private key",
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Refusal(
            "Invalid Nebius compute credentials; access-key/secret pairs are not supported"
        ) from None
    return raw.decode()


class Kubernetes:
    def __init__(self, kubeconfig, namespace, executable="kubectl"):
        self.kubeconfig, self.namespace = str(kubeconfig), namespace
        self.executable = str(executable)

    def call(self, *args, body=None):
        result = subprocess.run(
            [
                self.executable,
                "--kubeconfig",
                self.kubeconfig,
                "--request-timeout=30s",
                *args,
            ],
            input=json.dumps(body) if body is not None else None,
            text=True,
            capture_output=True,
            timeout=45,
        )
        require(
            result.returncode == 0, "Kubernetes operation refused; output was withheld"
        )
        if not result.stdout.strip():
            return None
        try:
            return json.loads(result.stdout)
        except ValueError:
            return result.stdout.strip()

    def read(self, kind, name):
        return self.call(
            "get", kind, name, "-n", self.namespace, "--ignore-not-found", "-o", "json"
        )

    def target(self):
        value = self.call("config", "view", "--raw", "--minify", "-o", "json")
        clusters = value.get("clusters", [])
        require(len(clusters) == 1, "One explicit Kubernetes target is required")
        cluster = clusters[0]["cluster"]
        require(
            cluster.get("server", "").startswith("https://")
            and cluster.get("certificate-authority-data")
            and not cluster.get("insecure-skip-tls-verify"),
            "Pinned Kubernetes TLS is required",
        )
        return {
            "endpoint": cluster["server"],
            "ca_sha256": hashlib.sha256(
                base64.b64decode(cluster["certificate-authority-data"], validate=True)
            ).hexdigest(),
        }


def public_object(value):
    value = copy.deepcopy(value)
    value.pop("status", None)
    for key in ("managedFields", "creationTimestamp", "generation"):
        value["metadata"].pop(key, None)
    return value


def plan(kube, selected):
    deployment = kube.read("deployment", "skypilot-api")
    require(
        deployment is not None, "Install SkyPilot before configuring its connection"
    )
    owner = deployment["metadata"].get("labels", {}).get(LABEL)
    require(owner, "SkyPilot is not owned by the Superplane installer")
    pod = deployment["spec"]["template"]["spec"]
    configs = [
        v["configMap"]["name"] for v in pod["volumes"] if v["name"] == "sky-config"
    ]
    require(len(configs) == 1, "Installed SkyPilot bootstrap config is ambiguous")
    config = kube.read("configmap", configs[0])
    require(
        config and config["metadata"].get("labels", {}).get(LABEL) == owner,
        "SkyPilot configuration ownership differs",
    )
    require(
        not config.get("immutable"),
        "Immutable SkyPilot config needs normal installer rollout",
    )
    require(
        deployment["spec"].get("strategy", {}).get("type") == "Recreate",
        "Use the installed single-process SkyPilot rollout strategy",
    )
    require(
        deployment["spec"].get("replicas", 1) == 1,
        "One installed SkyPilot backend replica is required",
    )
    current = kube.read("secret", NAME)
    if current is not None:
        require(
            current["metadata"].get("labels", {}).get(LABEL) == owner
            and current["metadata"].get("annotations", {}).get(ANNOTATION)
            == digest(selected),
            "A different Nebius connection already owns this service",
        )
    before = [public_object(config), public_object(deployment)]
    after = copy.deepcopy(before)
    project({"nebius_connection": selected}, after)
    return {
        "version": 1,
        "target": kube.target(),
        "namespace": kube.namespace,
        "installation_id": owner,
        "connection": selected,
        "before": before,
        "after": after,
        "secret_metadata": {
            key: current["metadata"][key] for key in ("uid", "resourceVersion")
        }
        if current
        else None,
    }


def install(kube, saved, raw):
    require(kube.target() == saved["target"], "The approved Kubernetes target changed")
    current = plan(kube, saved["connection"])
    require(
        current
        == {
            key: value
            for key, value in saved.items()
            if key != "installation_environment"
        },
        "Configuration changed; review a fresh plan",
    )
    if saved["secret_metadata"]:
        previous = kube.read("secret", NAME)
        require(
            previous
            and base64.b64decode(
                previous.get("data", {}).get("credentials.json", ""), validate=True
            ).decode()
            == raw,
            "Changing an installed Nebius key requires an explicit rotation rollout; this setup only repeats the same key",
        )
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {
            "name": NAME,
            "namespace": kube.namespace,
            "labels": {LABEL: saved["installation_id"]},
            "annotations": {ANNOTATION: digest(saved["connection"])},
        },
        "stringData": {
            "credentials.json": raw,
            "NEBIUS_TENANT_ID.txt": saved["connection"]["tenant_id"] + "\n",
        },
    }
    if saved["secret_metadata"]:
        for key in ("uid", "resourceVersion"):
            secret["metadata"][key] = saved["secret_metadata"][key]
    # Secret bytes travel only through stdin; never argv, saved plan or output.
    kube.call(
        "replace" if saved["secret_metadata"] else "create",
        "-f",
        "-",
        "-o",
        "jsonpath={.metadata.uid}",
        body=secret,
    )
    for before, after in zip(saved["before"], saved["after"], strict=True):
        if before == after:
            continue
        # A resourceVersion comparison prevents silently overwriting another installer.
        kube.call("replace", "-f", "-", "-o", "json", body=after)


def verify(kube, selected):
    """Authenticate the installed key and exact project; no node is created."""
    deployment = kube.read("deployment", "skypilot-api")
    secret = kube.read("secret", NAME)
    require(
        deployment
        and secret
        and deployment["spec"]["template"]["metadata"]
        .get("annotations", {})
        .get(ANNOTATION)
        == digest(selected)
        and secret["metadata"].get("annotations", {}).get(ANNOTATION)
        == digest(selected)
        and secret["metadata"].get("labels", {}).get(LABEL)
        == deployment["metadata"].get("labels", {}).get(LABEL),
        "Installed Nebius connection binding differs",
    )
    expected_sha256 = hashlib.sha256(
        base64.b64decode(secret["data"]["credentials.json"], validate=True)
    ).hexdigest()
    kube.call(
        "rollout",
        "status",
        "deployment/skypilot-api",
        "-n",
        kube.namespace,
        "--timeout=30s",
    )
    code = """import hashlib,json,sys
from pathlib import Path
from sky import skypilot_config
from sky.adaptors import nebius
from sky.clouds.nebius import Nebius
selected=json.loads(sys.argv[1])
assert not Path('/home/sky/.nebius/NEBIUS_IAM_TOKEN.txt').exists()
assert nebius.credentials_path() in ('~/.nebius/credentials.json','/home/sky/.nebius/credentials.json')
assert hashlib.sha256(Path('/home/sky/.nebius/credentials.json').read_bytes()).hexdigest()==sys.argv[2]
config=skypilot_config.get_effective_region_config(cloud='nebius',region=None,keys=(),default_value={})
assert config.get('tenant_id')==selected['tenant_id']
assert config.get('project_id')==selected['project_id']
ok,_=Nebius._check_compute_credentials()
assert ok
project=nebius.iam().ProjectServiceClient(nebius.sdk()).get(nebius.iam().GetProjectRequest(id=selected['project_id'])).wait()
assert project.metadata.id==selected['project_id']
assert project.metadata.parent_id==selected['tenant_id']
print(json.dumps({'authenticated':True,'project_verified':True,'provisioning_tested':False}))
"""
    result = kube.call(
        "exec",
        "deployment/skypilot-api",
        "-n",
        kube.namespace,
        "-c",
        "skypilot-api",
        "--",
        "python",
        "-c",
        code,
        json.dumps(selected),
        expected_sha256,
    )
    require(
        result
        == {
            "authenticated": True,
            "project_verified": True,
            "provisioning_tested": False,
        },
        "Nebius provider verification did not pass",
    )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True, type=Path)
    parser.add_argument("--kubectl", default="kubectl")
    parser.add_argument("--namespace", default="skypilot")
    parser.add_argument("--connection", required=True, type=Path)
    parser.add_argument("--environment", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--approved-plan-sha256")
    parser.add_argument("--credentials-file", type=Path)
    args = parser.parse_args(argv)
    try:
        from .runner import atomic, local_lock

        selected = connection(load(args.connection))
        environment = load(args.environment)
        require(
            environment.get("nebius_connection", selected) == selected,
            "The installation environment selects a different Nebius connection",
        )
        desired_environment = {**environment, "nebius_connection": selected}
        environment_binding = {
            "path": str(args.environment.resolve()),
            "before_sha256": digest(environment),
            "after_sha256": digest(desired_environment),
        }
        require(
            re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.namespace),
            "Invalid namespace",
        )
        kube = Kubernetes(args.kubeconfig, args.namespace, args.kubectl)
        with local_lock(args.plan.parent):
            require(not (args.apply and args.verify), "Choose apply or verify")
            if args.verify:
                value = load(args.plan)
                require(
                    value["connection"] == selected
                    and kube.target() == value["target"],
                    "Verification target differs from the saved plan",
                )
                require(
                    environment.get("nebius_connection") == selected,
                    "The installed connection is missing from the installation environment",
                )
                print(json.dumps(verify(kube, selected)))
            elif not args.apply:
                require(not args.plan.exists(), "Use a new plan file")
                value = plan(kube, selected)
                require(
                    value["installation_id"] == identity(environment)
                    and args.namespace == environment.get("skypilot_namespace"),
                    "The selected installation environment does not own this SkyPilot service",
                )
                value["installation_environment"] = environment_binding
                atomic(args.plan, value)
                print(json.dumps({"status": "planned", "plan_sha256": digest(value)}))
            else:
                value = load(args.plan)
                require(
                    args.approved_plan_sha256 == digest(value)
                    and value["connection"] == selected
                    and value["namespace"] == args.namespace,
                    "The exact connection plan must be approved",
                )
                require(
                    value.get("installation_environment") == environment_binding,
                    "The installation environment changed; review a fresh plan",
                )
                path = (
                    str(args.credentials_file)
                    if args.credentials_file
                    else os.environ.get("ADP_CREDENTIAL_FILE")
                )
                require(
                    path, "Supply a private credentials file or native vault delivery"
                )
                raw = credential_file(path)
                install(kube, value, raw)
                del raw
                require(
                    digest(load(args.environment))
                    == environment_binding["before_sha256"],
                    "Installation environment changed during projection; preserve the applied resources and reconcile it",
                )
                atomic(args.environment, desired_environment)
                print(
                    json.dumps(
                        {
                            "status": "projected",
                            "connection_id": selected["credential_id"],
                            "authentication_tested": False,
                            "gpu_provisioning_tested": False,
                        }
                    )
                )
        return 0
    except Refusal as exc:
        print(json.dumps({"status": "refused-or-incomplete", "message": str(exc)}))
        return 2
    except Exception:
        print(
            json.dumps(
                {
                    "status": "refused-or-incomplete",
                    "message": "Preserve the private plan and inspect the exact target; no secret output is shown",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
