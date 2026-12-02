"""Render domain-only resources; inherited deployment files are never applied."""

from __future__ import annotations

import json

import yaml

from .config import (
    LABEL,
    MODULE,
    cluster_dns_address,
    control_plane_mode,
    digest,
    identity,
    image,
    skypilot_ssh_peers,
    require,
)


def project_direct_execution(env: dict, pod: dict) -> None:
    """Give only the API the existing SkyPilot service credential projection."""
    require(
        env.get("direct_execution") is True,
        "Direct execution must be explicitly selected",
    )
    primary = next(c for c in pod["containers"] if c["name"] == "superplane-api")
    values = {
        "SUPERPLANE_DIRECT_EXECUTION_ENABLED": "true",
        "SUPERPLANE_DIRECT_SKYPILOT_URL": f"http://skypilot-api.{env['skypilot_namespace']}.svc.cluster.local:46580",
        "SUPERPLANE_DIRECT_SKYPILOT_TOKEN_FILE": "/direct-skypilot/token",
        "SUPERPLANE_MANAGEMENT_API_SERVER": env.get("management_api_server", ""),
    }
    for name in values:
        require(
            sum(e["name"] == name for e in primary["env"]) <= 1,
            "Duplicate direct execution setting",
        )
    primary["env"] = [e for e in primary["env"] if e["name"] not in values]
    primary["env"].extend({"name": k, "value": v} for k, v in values.items())
    volume = {
        "name": "direct-skypilot",
        "secret": {
            "secretName": "superplane-skypilot-auth",
            "defaultMode": 288,
            "optional": False,
            "items": [{"key": "token", "path": "token"}],
        },
    }
    mount = {
        "name": "direct-skypilot",
        "mountPath": "/direct-skypilot",
        "readOnly": True,
    }
    for rows, expected in ((pod["volumes"], volume), (primary["volumeMounts"], mount)):
        existing = [v for v in rows if v["name"] == expected["name"]]
        require(
            not existing or existing == [expected],
            "Existing direct SkyPilot projection differs",
        )
        if not existing:
            rows.append(expected)
    require(
        all(
            not any(m["name"] == "direct-skypilot" for m in c.get("volumeMounts", []))
            for c in pod["containers"]
            if c is not primary
        ),
        "Direct SkyPilot credential must be mounted only by the API",
    )


def dns_egress(env: dict) -> dict:
    # Auto Mode serves DNS on the node, outside namespace/pod selectors. Keep
    # traditional DNS peers for standard/mixed clusters and allow only the exact
    # native resolver address, discovered from EKS during target preflight.
    peers = [
        {
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
            }
        }
    ]
    address = cluster_dns_address(env)
    if address is not None:
        peers.append({"ipBlock": {"cidr": f"{address}/{address.max_prefixlen}"}})
    return {"to": peers, "ports": [{"port": 53, "protocol": p} for p in ("UDP", "TCP")]}


def runtime_annotations(release: str) -> dict[str, str]:
    # CloudWatch auto-monitoring otherwise injects its own Python packages ahead
    # of the pinned image's dependencies, breaking API and SkyPilot imports.
    # Explicit values are respected by the operator's insert-only annotator.
    return {
        "adp.aws-e.io/release": release,
        **{
            f"instrumentation.opentelemetry.io/inject-{language}": "false"
            for language in ("java", "python", "nodejs", "dotnet")
        },
    }


def render(env: dict, lock: dict, *, control_plane_only: bool = False) -> list[dict]:
    control_plane_only = control_plane_mode(env, control_plane_only)
    ns, sky_ns = env["namespace"], env["skypilot_namespace"]
    owner = identity(env)
    ssh_peers = skypilot_ssh_peers(env)
    release = digest(lock)
    labels = {
        LABEL: owner,
        "app.kubernetes.io/part-of": "adp-superplane",
        "adp.aws-e.io/domain-app": "superplane",
    }

    def obj(kind, name, namespace, **fields):
        result = {
            "apiVersion": "v1",
            "kind": kind,
            "metadata": {"name": name, "namespace": namespace, "labels": dict(labels)},
            **fields,
        }
        if kind == "Deployment":
            result["apiVersion"] = "apps/v1"
        if kind == "NetworkPolicy":
            result["apiVersion"] = "networking.k8s.io/v1"
        if kind == "PodDisruptionBudget":
            result["apiVersion"] = "policy/v1"
        return result

    docs = []
    for namespace in (ns, sky_ns):
        namespace_doc = obj("Namespace", namespace, namespace)
        del namespace_doc["metadata"]["namespace"]
        docs.append(namespace_doc)
        docs.append(
            obj(
                "NetworkPolicy",
                "superplane-default-deny",
                namespace,
                spec={"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
            )
        )

    def variable(name, value):
        return {"name": name, "value": str(value)}

    def secret(name, store, key):
        return {
            "name": name,
            "valueFrom": {
                "secretKeyRef": {"name": store, "key": key, "optional": False}
            },
        }

    def deployment(
        name,
        namespace,
        port,
        health,
        variables,
        *,
        args=None,
        command=None,
        volumes=None,
        mounts=None,
    ):
        selector = {"app.kubernetes.io/name": name}
        pod = {
            "serviceAccountName": name,
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 65532,
                "fsGroup": 65532,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": name,
                    "image": image(lock, name),
                    "ports": [{"name": "http", "containerPort": port}],
                    "env": [
                        variable("AWS_REGION", env["region"]),
                        variable("SUPERPLANE_RELEASE_ID", release),
                        variable("SUPERPLANE_SOURCE_REVISION", lock["source_revision"]),
                        *variables,
                    ],
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "256Mi"},
                        "limits": {"cpu": "1", "memory": "1Gi"},
                    },
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "readinessProbe": {
                        "httpGet": {"path": health, "port": "http"},
                        "periodSeconds": 5,
                    },
                    "livenessProbe": {
                        "httpGet": {"path": health, "port": "http"},
                        "periodSeconds": 20,
                    },
                    "startupProbe": {
                        "httpGet": {"path": health, "port": "http"},
                        "periodSeconds": 10,
                        "failureThreshold": 30,
                    },
                    "volumeMounts": [
                        {"name": "tmp", "mountPath": "/tmp"},
                        *(mounts or []),
                    ],
                }
            ],
            "volumes": [
                {"name": "tmp", "emptyDir": {"sizeLimit": "128Mi"}},
                *(volumes or []),
            ],
        }
        if command:
            pod["containers"][0]["command"] = command
        if args:
            pod["containers"][0]["args"] = args
        docs.append(
            obj("ServiceAccount", name, namespace, automountServiceAccountToken=False)
        )
        docs.append(
            obj(
                "Deployment",
                name,
                namespace,
                spec={
                    "replicas": 1,
                    "strategy": {"type": "Recreate"},
                    "selector": {"matchLabels": selector},
                    "template": {
                        "metadata": {
                            "labels": {**labels, **selector},
                            "annotations": runtime_annotations(release),
                        },
                        "spec": pod,
                    },
                },
            )
        )
        docs.append(
            obj(
                "Service",
                name,
                namespace,
                spec={
                    "type": "ClusterIP",
                    "selector": selector,
                    "ports": [{"name": "http", "port": port, "targetPort": "http"}],
                },
            )
        )
        return pod

    api_env = [
        variable(
            "SUPERPLANE_REQUIRE_DISTINCT_APPROVER",
            "true" if env.get("require_distinct_approver", False) else "false",
        ),
        variable("SUPERPLANE_SECURITY_PROFILE", "production"),
        variable("DOMAIN_AUTH_ENFORCED", "true"),
        variable("COGNITO_ENABLED", "true"),
        variable("COGNITO_ISSUER", env["auth"]["issuer"]),
        variable("COGNITO_JWKS_URL", env["auth"]["issuer"] + "/.well-known/jwks.json"),
        variable(
            "DOMAIN_AUTH_ALLOWED_CLIENT_IDS", json.dumps(env["auth"]["client_ids"])
        ),
        variable("CORS_ORIGINS", json.dumps([env["origin"]])),
        variable("LEGACY_HEARTBEAT_ENABLED", "false"),
        # Audit read coverage (issue #5673, A17). Rendered EXPLICITLY, and set to the same
        # value as the code default, because the two say different things: the code default
        # is what an unconfigured process does, and this line is the deployment's recorded
        # decision. The A17 finding is a case of a deployment silently disagreeing with a
        # former code default (`DOMAIN_AUTH_ENFORCED` previously differed in `app/config.py`,
        # which is why the audit path recorded nothing), so leaving this one to be inherited
        # would repeat the shape of the defect being fixed.
        #
        # "false" means reads are not audited. Mutating requests are audited regardless of
        # this flag -- it does not gate the audit trail, only its read coverage. Off here
        # because enabling it puts a database write on the hot path of every GET and
        # multiplies row volume; that is a per-environment call to make once the volume of
        # the now-recorded denials has been observed for a day, which the issue's rollout
        # step asks for.
        variable("AUDIT_READ_COVERAGE", "false"),
        variable("SUPERPLANE_DB_SCHEMA", env["database"]["schema"]),
        variable("SUPERPLANE_INSTALLATION_REQUIRED", "true"),
        secret("DATABASE_URL", "superplane-db", "runtime-url"),
        secret("SUPERPLANE_DATABASE_CA", "superplane-db", "ca-pem"),
        # The org-scoped token signing key (issue #5683, A04). Injected by
        # reference, like every other secret here, so the material never enters a
        # manifest, a plan, an argv or a log.
        #
        # WHY THIS LINE IS PART OF THE A04 FIX RATHER THAN A SEPARATE CHANGE.
        # `app/config.py` used to default `jwt_secret_key` to a committed
        # placeholder, and this renderer never set JWT_SECRET_KEY — so this
        # deployment ran on that placeholder, which is exactly the defect. Now that
        # a missing key is a startup refusal, NOT setting it here would turn a
        # silent weakness into a failed rollout. The two halves have to land
        # together.
        #
        # `optional: False` (the default in `secret()` above) is the fail-closed
        # half: if the key is absent from the secret, the pod never starts, rather
        # than starting with the variable unset and refusing every login.
        secret("JWT_SECRET_KEY", "superplane-observation", "jwt-signing-key"),
        secret("OBSERVATION_SUBMITTERS", "superplane-observation", "submitters"),
        variable(
            "CONTROLLER_STATUS_URL", f"http://superplane-controller.{ns}.svc:8081"
        ),
        secret(
            "CONTROLLER_REGISTRY_CREDENTIAL",
            "superplane-observation",
            "controller-credential",
        ),
        secret(
            "CONTROLLER_OBSERVATION_SUBMITTER_ID",
            "superplane-observation",
            "controller-submitter-id",
        ),
    ]
    if control_plane_only:
        api_env.append(variable("SUPERPLANE_MANAGEMENT_ONLY", "true"))
    if env.get("dedicated_readers"):
        api_env.extend(
            [
                variable(
                    "SUPERPLANE_PROVIDER_HEALTH_URL",
                    f"http://skypilot-api.{sky_ns}.svc.cluster.local:46580",
                ),
                variable("SUPERPLANE_PROVIDER_HEALTH_ORG_ID", env["org_id"]),
                variable(
                    "SUPERPLANE_PROVIDER_HEALTH_WORKSPACE_IDS",
                    json.dumps(
                        sorted(
                            w["workspace_id"]
                            for w in env["dedicated_readers"]["workspaces"]
                        )
                    ),
                ),
                secret(
                    "SUPERPLANE_PROVIDER_HEALTH_TOKEN",
                    "superplane-skypilot-auth",
                    "health-token",
                ),
            ]
        )
    api_pod = deployment("superplane-api", ns, 8000, "/health", api_env)
    from .controller_profiles import DIRECTORY, FILENAME, PATH, projection

    profiles = projection(env)
    if profiles is not None:
        docs.append(
            obj(
                "ConfigMap",
                profiles["name"],
                ns,
                immutable=True,
                data={FILENAME: profiles["content"]},
            )
        )
        api_pod["volumes"].append(
            {
                "name": "controller-profiles",
                "configMap": {
                    "name": profiles["name"],
                    "defaultMode": 420,
                    "optional": False,
                    "items": [{"key": FILENAME, "path": FILENAME}],
                },
            }
        )
        api_pod["containers"][0]["volumeMounts"].append(
            {
                "name": "controller-profiles",
                "mountPath": DIRECTORY,
                "readOnly": True,
            }
        )
        api_pod["containers"][0]["env"].append(
            variable("SUPERPLANE_CONTROLLER_PROFILES_FILE", PATH)
        )
    api_pod["containers"][0]["readinessProbe"]["httpGet"]["path"] = "/readyz"
    api_url = f"http://superplane-api.{ns}.svc.cluster.local:8000"
    deployment(
        "superplane-platform-monitor",
        ns,
        9090,
        "/healthz",
        [
            variable("OBSERVATION_API_URL", api_url),
            secret(
                "OBSERVATION_CREDENTIAL", "superplane-observation", "monitor-credential"
            ),
            secret(
                "OBSERVATION_SIGNING_KEY",
                "superplane-observation",
                "monitor-signing-key",
            ),
            {
                "name": "MONITOR_ID",
                "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
            },
        ],
    )
    # The same manager serves empty and registered installations. Credential
    # volumes are optional so registration/rotation needs no second installation.
    controller = deployment(
        "superplane-controller",
        ns,
        8081,
        "/readyz",
        [
            variable("CONTROL_PLANE_API_URL", api_url),
            variable("SUPERPLANE_ORG_ID", env["org_id"]),
            variable("SUPERPLANE_REGISTRY_CREDENTIAL_FILE", "/registry/credential"),
            variable("SUPERPLANE_WORKSPACE_CREDENTIALS_DIR", "/workspace"),
            variable("SUPERPLANE_WORKSPACE_OBSERVATIONS_DIR", "/observations"),
            variable(
                "SUPERPLANE_MANAGEMENT_API_SERVER", env.get("management_api_server", "")
            ),
        ],
        args=["--management-only"],
        volumes=[
            {
                "name": "registry",
                "secret": {
                    "secretName": "superplane-observation",
                    "defaultMode": 288,
                    "items": [{"key": "controller-credential", "path": "credential"}],
                },
            },
            {
                "name": "workspace-access",
                "secret": {
                    "secretName": "superplane-workspace-access",
                    "defaultMode": 288,
                    "optional": True,
                },
            },
            {
                "name": "workspace-observations",
                "secret": {
                    "secretName": "superplane-workspace-observations",
                    "defaultMode": 288,
                    "optional": True,
                },
            },
        ],
        mounts=[
            {"name": "registry", "mountPath": "/registry", "readOnly": True},
            {"name": "workspace-access", "mountPath": "/workspace", "readOnly": True},
            {
                "name": "workspace-observations",
                "mountPath": "/observations",
                "readOnly": True,
            },
        ],
    )
    controller["containers"][0]["livenessProbe"]["httpGet"]["path"] = "/healthz"
    for doc in docs:
        if (
            doc["kind"] == "Deployment"
            and doc["metadata"]["name"] == "superplane-controller"
        ):
            doc["spec"]["template"]["metadata"]["annotations"][
                "eks.amazonaws.com/skip-containers"
            ] = "superplane-controller"
    if env.get("execution"):
        from .execution import attach_executor

        attach_executor(controller, docs, env, lock)

    # Retain the tested pinned SkyPilot entrypoint, writable HOME/config mounts,
    # durable PostgreSQL setting and resource envelope from U3.
    replacements = {
        "REPLACE_WITH_SKYPILOT_NAMESPACE": sky_ns,
        "REPLACE_WITH_SKYPILOT_IMAGE": image(lock, "skypilot-api"),
        "REPLACE_WITH_AWS_REGION": env["region"],
    }
    for file in ("20-skypilot-config.yaml", "40-skypilot-api.yaml"):
        raw = (MODULE / "k8s" / file).read_text()
        for key, value in replacements.items():
            raw = raw.replace(key, value)
        for doc in yaml.safe_load_all(raw):
            if not doc:
                continue
            doc["metadata"].setdefault("labels", {}).update(labels)
            if (
                doc["kind"] == "ConfigMap"
                and doc["metadata"]["name"] == "skypilot-config"
            ):
                config = yaml.safe_load(doc["data"]["config.yaml"])
                # SkyPilot 0.12 interprets `db` as a URL string, not a backend
                # mapping. Keep the connection exclusively in the Secret-backed
                # SKYPILOT_DB_CONNECTION_URI environment variable below.
                config.pop("db", None)
                doc["data"]["config.yaml"] = "{}\n"
                # Upstream SkyPilot requires a regular config file; /dev/null
                # fails its isfile check before web-identity authentication.
                # Empty read-only configuration leaves IRSA as the sole source.
                doc["data"]["empty-aws-config"] = ""
                doc["data"]["desired-config.yaml"] = yaml.safe_dump(config)
                doc["data"]["sitecustomize.py"] = (
                    MODULE / "installation/skypilot_runtime.py"
                ).read_text()
                doc["data"]["skypilot_nebius_guard.py"] = (
                    MODULE / "installation/skypilot_nebius_guard.py"
                ).read_text()
                doc["data"]["bootstrap.py"] = (
                    MODULE / "installation/skypilot_bootstrap.py"
                ).read_text()
            if doc["kind"] == "Deployment":
                doc["spec"]["strategy"] = {"type": "Recreate"}
                pod = doc["spec"]["template"]
                pod["metadata"].setdefault("labels", {}).update(labels)
                pod["metadata"]["annotations"] = runtime_annotations(release)
                pod["metadata"]["annotations"]["eks.amazonaws.com/skip-containers"] = (
                    "authenticated-transport"
                )
                pod["spec"]["automountServiceAccountToken"] = False
                backend = pod["spec"]["containers"][0]
                if env.get("skypilot_request_state"):
                    selected = env["skypilot_request_state"]
                    for volume in pod["spec"]["volumes"]:
                        if volume["name"] == "sky-state":
                            volume.clear()
                            volume.update(
                                name="sky-state",
                                persistentVolumeClaim={"claimName": selected["claim"]},
                            )
                    backend["env"].append(
                        {"name": "ADP_SKYPILOT_STATE_CLAIM", "value": selected["uid"]}
                    )
                    for mount in backend["volumeMounts"]:
                        if mount["name"] == "sky-state":
                            mount["mountPath"] = "/home/sky"
                backend["command"] = ["python3", "/skypilot-bootstrap/bootstrap.py"]
                backend["args"] = [
                    "--host=127.0.0.1" if arg == "--host=0.0.0.0" else arg
                    for arg in backend["args"]
                ]
                overrides = [
                    # The pinned image has no passwd entry for non-root UID
                    # 1000. SkyPilot uses getpass.getuser() during import.
                    {"name": "USER", "value": "skypilot"},
                    {"name": "PYTHONPATH", "value": "/skypilot-bootstrap"},
                    {"name": "SUPERPLANE_SKYPILOT_GOVERNED", "value": "true"},
                    {
                        "name": "AWS_CONFIG_FILE",
                        "value": "/skypilot-bootstrap/empty-aws-config",
                    },
                    {
                        "name": "AWS_SHARED_CREDENTIALS_FILE",
                        "value": "/skypilot-bootstrap/empty-aws-config",
                    },
                    {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
                    {"name": "IS_SKYPILOT_SERVER", "value": "true"},
                    {"name": "PGSSLMODE", "value": "verify-full"},
                    {"name": "PGSSLROOTCERT", "value": "/database-ca/ca.pem"},
                ]
                # Kubernetes treats env as a list keyed by name. Replace the
                # base entry (including valueFrom), rather than appending a
                # duplicate that server-side apply cannot parse.
                backend["env"] = list(
                    {
                        item["name"]: item for item in [*backend["env"], *overrides]
                    }.values()
                )
                backend["volumeMounts"].append(
                    {
                        "name": "sky-config",
                        "mountPath": "/skypilot-bootstrap",
                        "readOnly": True,
                    }
                )
                backend["volumeMounts"].append(
                    {
                        "name": "database-ca",
                        "mountPath": "/database-ca",
                        "readOnly": True,
                    }
                )
                pod["spec"]["volumes"].append(
                    {
                        "name": "database-ca",
                        "secret": {
                            "secretName": "skypilot-api-db",
                            "items": [{"key": "ca-pem", "path": "ca.pem"}],
                        },
                    }
                )
                pod["spec"]["volumes"].append(
                    {"name": "provider-identity", "emptyDir": {"sizeLimit": "1Mi"}}
                )
                backend["volumeMounts"].append(
                    {"name": "provider-identity", "mountPath": "/provider-identity"}
                )
                backend["ports"] = [{"name": "backend", "containerPort": 46580}]
                for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
                    backend[probe].pop("httpGet", None)
                    backend[probe]["timeoutSeconds"] = 10
                    backend[probe]["exec"] = {
                        "command": [
                            "python3",
                            # Health uses only stdlib. Avoid loading the provider
                            # guard and SkyPilot on every short-lived probe.
                            "-S",
                            "-c",
                            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:46580/api/health', timeout=5)",
                        ]
                    }
                pod["spec"]["containers"].append(
                    {
                        "name": "authenticated-transport",
                        "image": image(lock, "superplane-api"),
                        "volumeMounts": [
                            {
                                "name": "provider-identity",
                                "mountPath": "/provider-identity",
                                "readOnly": True,
                            }
                        ],
                        "command": ["python", "-m", "app.skypilot_proxy"],
                        "ports": [{"name": "api", "containerPort": 46581}],
                        "env": [
                            secret(
                                "SKYPILOT_SERVICE_TOKEN",
                                "superplane-skypilot-auth",
                                "token",
                            ),
                            *(
                                [
                                    secret(
                                        "SKYPILOT_HEALTH_TOKEN",
                                        "superplane-skypilot-auth",
                                        "health-token",
                                    )
                                ]
                                if env.get("dedicated_readers")
                                else []
                            ),
                        ],
                        "resources": {
                            "requests": {"cpu": "100m", "memory": "128Mi"},
                            "limits": {"cpu": "500m", "memory": "256Mi"},
                        },
                        "securityContext": {
                            "runAsUser": 65532,
                            "runAsNonRoot": True,
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "readinessProbe": {
                            "exec": {
                                "command": [
                                    "python",
                                    "-m",
                                    "app.skypilot_proxy",
                                    "--check",
                                ]
                            },
                            # The check imports the Python application and has a
                            # ten-second HTTP timeout. Kubernetes defaults to 1s.
                            "timeoutSeconds": 15,
                            "periodSeconds": 20,
                        },
                    }
                )
            docs.append(doc)
    docs.append(
        obj(
            "ServiceAccount", "skypilot-api", sky_ns, automountServiceAccountToken=False
        )
    )

    # Internal API and callbacks accept only the named domain pods. Gateway can
    # reach the API, whose proxy route inventory excludes internal endpoints.
    _np_entries = [
        ("superplane-api", ns, 8000),
        ("superplane-platform-monitor", ns, 9090),
        ("superplane-controller", ns, 8081),
        ("skypilot-api", sky_ns, 46581),
    ]
    for name, namespace, port in _np_entries:
        peers = [
            {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": n}
                },
                "podSelector": {"matchLabels": {LABEL: owner}},
            }
            for n in (ns, sky_ns)
        ]
        if name == "superplane-api":
            peers.append(
                {
                    "namespaceSelector": {
                        "matchLabels": {
                            "kubernetes.io/metadata.name": env.get(
                                "gateway_namespace", "adp"
                            )
                        }
                    },
                    "podSelector": {"matchLabels": {"app": "bedrockgateway"}},
                }
            )
        docs.append(
            obj(
                "NetworkPolicy",
                name,
                namespace,
                spec={
                    "podSelector": {"matchLabels": {"app.kubernetes.io/name": name}},
                    "policyTypes": ["Ingress", "Egress"],
                    "ingress": [
                        {"from": peers, "ports": [{"port": port, "protocol": "TCP"}]}
                    ],
                    "egress": [
                        *(
                            [
                                {
                                    "to": ssh_peers,
                                    "ports": [{"port": 22, "protocol": "TCP"}],
                                }
                            ]
                            if name == "skypilot-api" and ssh_peers
                            else []
                        ),
                        dns_egress(env),
                        {
                            "to": peers[:2],
                            "ports": [
                                {"port": 8000, "protocol": "TCP"},
                                {"port": 8081, "protocol": "TCP"},
                                {"port": 9090, "protocol": "TCP"},
                                {"port": 46581, "protocol": "TCP"},
                            ],
                        },
                        {
                            "to": [
                                {
                                    "ipBlock": {
                                        "cidr": "0.0.0.0/0",
                                        "except": ["169.254.0.0/16"],
                                    }
                                }
                            ],
                            "ports": [
                                {"port": 443, "protocol": "TCP"},
                                {"port": 5432, "protocol": "TCP"},
                            ],
                        },
                    ],
                },
            )
        )
    for doc in docs:
        if doc["kind"] == "Service":
            # AWS network-policy resolution matches peer podSelector labels
            # against Service selectors before allowing the pre-DNAT ClusterIP.
            # The original selector is also referenced by the Deployment.
            # Copy it: mutating it would change an immutable Deployment field
            # when upgrading an installation created before this service fix.
            doc["spec"]["selector"] = {**doc["spec"]["selector"], LABEL: owner}
        if (
            doc["kind"] == "ServiceAccount"
            and doc["metadata"]["name"]
            not in {"superplane-platform-monitor", "superplane-controller"}
            and not control_plane_only
        ):
            role = (
                "skypilot-api"
                if doc["metadata"]["name"] == "skypilot-api"
                else "control-plane"
            )
            doc["metadata"]["annotations"] = {
                "eks.amazonaws.com/role-arn": f"arn:aws:iam::{env['account_id']}:role/adp-{env['environment']}-superplane-{role}"
            }
    if env.get("execution"):
        for doc in docs:
            if (
                doc["kind"] == "ServiceAccount"
                and doc["metadata"]["name"] == "skypilot-api"
            ):
                doc["metadata"]["annotations"] = {
                    "eks.amazonaws.com/role-arn": env["execution"]["provider_role_arn"]
                }
    if env.get("paid_worker", {}).get("mode") == "native-controller":
        for doc in docs:
            if (
                doc["kind"] == "ServiceAccount"
                and doc["metadata"]["name"] == "skypilot-api"
            ):
                doc["metadata"].setdefault("annotations", {})[
                    "eks.amazonaws.com/role-arn"
                ] = env["paid_worker"]["provider_role_arn"]
    for deployment_doc in [d for d in docs if d["kind"] == "Deployment"]:
        name = deployment_doc["metadata"]["name"]
        docs.append(
            obj(
                "PodDisruptionBudget",
                name,
                deployment_doc["metadata"]["namespace"],
                spec={
                    "minAvailable": 1,
                    "selector": {
                        "matchLabels": {"app.kubernetes.io/name": name, LABEL: owner},
                        # Jobs share API labels. The Deployment controller adds
                        # this label to service pods, but Job pods lack it.
                        "matchExpressions": [
                            {"key": "pod-template-hash", "operator": "Exists"}
                        ],
                    },
                },
            )
        )
    if env.get("credential_controller"):
        from .credential_controller import documents

        docs.extend(documents(env, lock))
    if env.get("dedicated_readers"):
        from .dedicated_readers import documents

        docs.extend(documents(env, lock))
    from .api_adapters import project as project_api_adapters

    project_api_adapters(env, docs)
    from .paid_worker import project as project_paid_worker

    project_paid_worker(env, lock, docs)
    from .recovery_transport import render as render_recovery_transport

    render_recovery_transport(env, lock, docs)
    if env.get("direct_execution"):
        project_direct_execution(env, api_pod)
    if env.get("management_workspace"):
        from .management_workspace import project

        project(env, docs, api_pod)
    from .nebius_connection import project as project_nebius

    project_nebius(env, docs)
    return docs


def migration_job(env: dict, lock: dict, run_id: str) -> dict:
    docs = render(env, lock, control_plane_only=control_plane_mode(env))
    api = next(
        d
        for d in docs
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "superplane-api"
    )
    pod = api["spec"]["template"]
    container = pod["spec"]["containers"][0]
    # A finite Job must not inherit the Deployment's serving sidecars.
    # In particular, recovery-transport otherwise outlives successful migration
    # and bootstrap commands and prevents Kubernetes Job completion.
    pod["spec"]["containers"] = [container]
    mounts = {mount["name"] for mount in container.get("volumeMounts", [])}
    pod["spec"]["volumes"] = [
        volume for volume in pod["spec"].get("volumes", []) if volume["name"] in mounts
    ]
    pod["metadata"].get("annotations", {}).pop(
        "eks.amazonaws.com/skip-containers", None
    )
    container["name"] = "migrate"
    container["command"] = ["python", "-m", "app.installation", "migrate"]
    container.pop("ports")
    for key in ("readinessProbe", "livenessProbe", "startupProbe"):
        container.pop(key)
    # Keep API NetworkPolicy labels without joining its Service endpoints.
    # Job completion follows the main process exit, independently of readiness.
    container["readinessProbe"] = {
        "exec": {"command": ["python", "-S", "-c", "raise SystemExit(1)"]}
    }
    container["env"] = [
        {
            "name": "DATABASE_URL",
            "valueFrom": {
                "secretKeyRef": {"name": "superplane-db", "key": "migration-url"}
            },
        },
        {
            "name": "SUPERPLANE_DATABASE_CA",
            "valueFrom": {"secretKeyRef": {"name": "superplane-db", "key": "ca-pem"}},
        },
        {"name": "SUPERPLANE_DB_SCHEMA", "value": env["database"]["schema"]},
        {
            "name": "SUPERPLANE_EXPECTED_SCHEMA",
            "value": lock["schema"]["observed"]["head"],
        },
    ]
    pod["spec"]["restartPolicy"] = "Never"
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": f"superplane-migrate-{run_id}",
            "namespace": env["namespace"],
            "labels": {LABEL: identity(env)},
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": env["timeout_seconds"],
            "template": pod,
        },
    }


def bootstrap_job(env: dict, lock: dict, run_id: str) -> dict:
    job = migration_job(env, lock, run_id)
    job["metadata"]["name"] = f"superplane-bootstrap-{run_id}"
    container = job["spec"]["template"]["spec"]["containers"][0]
    container["name"] = "bootstrap"
    container["command"] = ["python", "-m", "app.installation_bootstrap"]
    # In control-plane-only mode, workspace fields are deferred; the bootstrap job
    # creates a domain org and administrator grant without a workspace binding.
    # workspace_id, cluster_id, workspace_cluster and workspace_namespace are only
    # added when present (i.e. full installation mode).
    cp_only = control_plane_mode(env)
    always_config_keys = ("adp_org_id", "org_id", "origin")
    workspace_config_keys = (
        "workspace_id",
        "cluster_id",
        "workspace_cluster",
        "workspace_namespace",
    )
    config = {key: env[key] for key in always_config_keys}
    config["control_plane_only"] = cp_only
    if not cp_only:
        config.update({key: env[key] for key in workspace_config_keys})
        config["workspace_cluster_arn"] = (
            f"arn:aws:eks:{env['region']}:{env['account_id']}:cluster/{env['workspace_cluster']}"
        )
    container["env"].extend(
        [
            {"name": "DOMAIN_AUTH_ENFORCED", "value": "true"},
            {"name": "COGNITO_ENABLED", "value": "true"},
            {"name": "COGNITO_ISSUER", "value": env["auth"]["issuer"]},
            {
                "name": "COGNITO_JWKS_URL",
                "value": env["auth"]["issuer"] + "/.well-known/jwks.json",
            },
            {
                "name": "DOMAIN_AUTH_ALLOWED_CLIENT_IDS",
                "value": json.dumps(env["auth"]["client_ids"]),
            },
            {"name": "SUPERPLANE_BOOTSTRAP_CONFIG", "value": json.dumps(config)},
            {
                "name": "SUPERPLANE_BOOTSTRAP_TOKEN",
                "valueFrom": {
                    "secretKeyRef": {"name": job["metadata"]["name"], "key": "token"}
                },
            },
        ]
    )
    return job
