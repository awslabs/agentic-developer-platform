"""Scoped Kubernetes REST access from one explicit projected workspace credential."""

import base64
import os
import ssl
import stat
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx
import yaml
from harness_jobs.identity import OperationRefused
from superplane_contracts.registered_request import is_registered_aws_request


class MemberProjectionPending(OperationRefused):
    """A different revision of the same member is still mounted locally."""


def member_revision_pending(expected, projected):
    if not isinstance(expected, dict) or not isinstance(projected, dict):
        return False
    stable = {
        "org_id",
        "workspace_id",
        "cluster_id",
        "cluster_arn",
        "namespace",
        "namespace_uid",
        "generation",
        "scope",
    }
    changing = {"revision", "service_account_uid", "expires_at"}
    if set(expected) != stable | changing or set(projected) != set(expected):
        return False
    try:
        return (
            all(expected[k] == projected[k] for k in stable)
            and all(
                type(v["revision"]) is int and v["revision"] > 0
                for v in (expected, projected)
            )
            and expected["revision"] != projected["revision"]
            and isinstance(projected["service_account_uid"], str)
            and bool(projected["service_account_uid"])
            and datetime.fromisoformat(projected["expires_at"]).tzinfo is not None
        )
    except (TypeError, ValueError):
        return False


class Workspace:
    def __init__(self, directory, management_endpoint, *, authority=None):
        self.authority = authority
        self.directory = Path(directory)
        self.management_endpoint = management_endpoint.rstrip("/")
        if not self.directory.is_absolute() or not self.management_endpoint.startswith(
            "https://"
        ):
            raise ValueError(
                "workspace credential mount and management endpoint exclusion required"
            )

    def credentials(self, operation, target):
        try:
            path = self.directory / (operation.grant.lease.workspace_id + ".kubeconfig")
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise ValueError("not a credential file")
                raw = source.read(2**20 + 1)
            if len(raw) > 2**20:
                raise ValueError("oversize credential")
            data = yaml.safe_load(raw)
            if any(len(data[name]) != 1 for name in ("clusters", "contexts", "users")):
                raise ValueError("ambiguous credential")
            cluster, context, user = (
                data[name][0] for name in ("clusters", "contexts", "users")
            )
            membership = target.get("membership_credential")
            pending = False
            if membership is not None:
                if (
                    membership["workspace_id"] != operation.grant.lease.workspace_id
                    or membership["org_id"] != operation.grant.lease.org_id
                    or membership["cluster_id"] != target["cluster_id"]
                    or membership["cluster_arn"] != target["cluster_arn"]
                    or membership["namespace"] != target["namespace"]
                    or membership["scope"] != "mutator"
                    or datetime.fromisoformat(membership["expires_at"])
                    <= datetime.now(UTC)
                ):
                    raise ValueError("shared workspace credential identity mismatch")
                expected = [
                    {"name": "superplane.aws-e/membership", "extension": membership}
                ]
                if data.get("extensions") != expected:
                    extensions = data.get("extensions")
                    pending = (
                        isinstance(extensions, list)
                        and len(extensions) == 1
                        and isinstance(extensions[0], dict)
                        and set(extensions[0]) == {"name", "extension"}
                        and extensions[0]["name"] == "superplane.aws-e/membership"
                        and member_revision_pending(
                            membership, extensions[0]["extension"]
                        )
                    )
                    if not pending:
                        raise ValueError(
                            "shared workspace credential identity mismatch"
                        )
            elif data.get("extensions"):
                raise ValueError("shared credential lacks current membership authority")
            if (
                data["current-context"] != target["cluster_arn"]
                or context["name"] != data["current-context"]
                or context["context"]
                != {
                    "cluster": cluster["name"],
                    "user": user["name"],
                    "namespace": target["namespace"],
                }
                or set(cluster["cluster"]) != {"server", "certificate-authority-data"}
                or set(user["user"]) != {"token"}
                or not user["user"]["token"]
                or cluster["cluster"]["server"] != target["endpoint"]
                or (
                    target["endpoint"].rstrip("/") == self.management_endpoint
                    and not (
                        membership is not None
                        and target.get("platform_eligible") is True
                    )
                )
            ):
                raise ValueError("workspace credential boundary mismatch")
            ca = base64.b64decode(
                cluster["cluster"]["certificate-authority-data"], validate=True
            ).decode()
            tls = ssl.create_default_context(cadata=ca)
            if pending:
                raise MemberProjectionPending(
                    "namespace credential projection is rotating"
                )
            return user["user"]["token"], tls
        except MemberProjectionPending:
            raise
        except (KeyError, TypeError, ValueError, OSError, yaml.YAMLError):
            raise OperationRefused(
                "workspace credential unavailable or refused"
            ) from None

    async def request(
        self, operation, target, method, path, *, body=None, headers=None
    ):
        if (
            is_registered_aws_request(operation.request.parameters)
            and target.get("membership_credential") is None
        ):
            from .registered_credentials import credentials

            token, tls = await credentials(
                self.authority, operation, target, self.management_endpoint
            )
        else:
            token, tls = self.credentials(operation, target)
        # Call sites construct paths from the verified namespace and fixed API resources.
        async with httpx.AsyncClient(
            verify=tls, trust_env=False, follow_redirects=False, timeout=15
        ) as client:
            response = await client.request(
                method,
                target["endpoint"].rstrip("/") + path,
                json=body,
                headers={"Authorization": "Bearer " + token, **(headers or {})},
            )
            if len(response.content) > 4 * 2**20:
                raise OperationRefused("workspace response too large")
            return response

    async def verify(self, operation, target):
        from .registered_target import is_registered_request

        ns = quote(target["namespace"], safe="")
        membership = target.get("membership_credential")
        if membership is not None:
            # Kubernetes validates the token and attests the actual SA UID. This
            # is not a locally decoded JWT claim. The issuer's pinned namespace
            # UID and this unique SA UID bind a recreated namespace to a different
            # revision without granting a tenant credential cluster-wide reads.
            response = await self.request(
                operation,
                target,
                "POST",
                "/apis/authentication.k8s.io/v1/selfsubjectreviews",
                body={
                    "apiVersion": "authentication.k8s.io/v1",
                    "kind": "SelfSubjectReview",
                },
            )
            account = (
                f"sp-mutator-{membership['generation'][:24]}-{membership['revision']}"
            )
            identity = (
                response.json().get("status", {}).get("userInfo", {})
                if response.status_code in {200, 201}
                else {}
            )
            if (
                identity.get("uid") != membership["service_account_uid"]
                or identity.get("username")
                != f"system:serviceaccount:{target['namespace']}:{account}"
            ):
                raise OperationRefused("workspace credential identity unavailable")
        else:
            response = await self.request(
                operation, target, "GET", "/api/v1/namespaces/" + ns
            )
            if (
                response.status_code != 200
                or response.json().get("status", {}).get("phase") != "Active"
                or (
                    is_registered_request(operation.request)
                    and (
                        not target.get("namespace_uid")
                        or response.json().get("metadata", {}).get("uid")
                        != target["namespace_uid"]
                        or response.json().get("metadata", {}).get("name")
                        != target["namespace"]
                    )
                )
            ):
                raise OperationRefused("workspace namespace unavailable")
        if is_registered_request(operation.request):
            # Registered execution uses the scoped RPC controller and native
            # Kubernetes objects. Its target has no resident Superplane manager
            # and does not need that manager's legacy inventory CRDs.
            return
        for resource, root in (
            ("nodepools", "/apis/superplane.ai/v1"),
            ("superplanenodes", f"/apis/superplane.ai/v1/namespaces/{ns}"),
        ):
            if (
                resource == "nodepools"
                and target.get("membership_credential") is not None
            ):
                # Fleet inventory requires separate cluster observation authority.
                continue
            response = await self.request(
                operation,
                target,
                "GET",
                f"{root}/{resource}?limit=1",
            )
            if response.status_code != 200:
                raise OperationRefused("workspace CRDs unavailable")

    @staticmethod
    def path(target, kind, name=""):
        roots = {
            "Job": ("/apis/batch/v1", "jobs"),
            "Deployment": ("/apis/apps/v1", "deployments"),
            "Service": ("/api/v1", "services"),
            "ReplicaSet": ("/apis/apps/v1", "replicasets"),
            "Pod": ("/api/v1", "pods"),
            "Secret": ("/api/v1", "secrets"),
        }
        root, resource = roots[kind]
        path = f"{root}/namespaces/{quote(target['namespace'], safe='')}/{resource}"
        return path + ("/" + quote(name, safe="") if name else "")

    def objects(self, operation, target, plan):
        spec = plan.data["workload"]
        labels = {"superplane.ai/capacity": plan.cluster_name}
        resources = {"cpu": spec["cpu"], "memory": spec["memory"]}
        if spec["gpu_count"]:
            resources["nvidia.com/gpu"] = str(spec["gpu_count"])
        container = {
            "name": "workload",
            "image": spec["image"],
            "command": spec["command"],
            "args": spec["args"],
            "resources": {"requests": resources, "limits": resources},
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "runAsNonRoot": True,
                "capabilities": {"drop": ["ALL"]},
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        }
        if spec["kind"] == "batch":
            # CUDA batch images can default to root. Supply a numeric identity so
            # kubelet can enforce runAsNonRoot without relying on image metadata.
            container["securityContext"].update(runAsUser=65532, runAsGroup=65532)
            # Numeric UID 65532 need not have a passwd entry in workload images.
            # PyTorch cache initialization resolves getpass.getuser() at import.
            container["env"] = [
                {"name": "USER", "value": "superplane"},
                {"name": "LOGNAME", "value": "superplane"},
            ]
        pod = {
            "automountServiceAccountToken": False,
            "securityContext": {"fsGroup": 65532},
            "nodeSelector": labels,
            "tolerations": [
                {
                    "key": "superplane.ai/capacity",
                    "operator": "Equal",
                    "value": plan.cluster_name,
                    "effect": "NoSchedule",
                }
            ],
            "containers": [container],
            "restartPolicy": "Never" if spec["kind"] == "batch" else "Always",
        }
        template = {"metadata": {"labels": labels}, "spec": pod}
        metadata = {
            "name": spec["name"],
            "namespace": target["namespace"],
            "labels": labels,
        }
        if "controller_deployment_id" in operation.request.parameters:
            # Ownership describes the workload, not its capacity selector. Adding
            # this label to nodeSelector would require the EKS nodes to carry it.
            ownership = {
                "superplane.io/workspace": operation.grant.lease.workspace_id,
                "superplane.io/component": "model-serving"
                if spec["kind"] == "serving"
                else "batch",
            }
            metadata["labels"] = {**labels, **ownership}
            template["metadata"]["labels"] = {**labels, **ownership}
            metadata["annotations"] = {
                "superplane.io/deployment": operation.request.parameters[
                    "controller_deployment_id"
                ],
                "superplane.io/approved-request": operation.plan_digest,
            }
        if plan.data.get("version") == 5 or getattr(plan, "hybrid", None) is not None:
            pod["tolerations"].append(
                {
                    "key": "eks.amazonaws.com/compute-type",
                    "operator": "Equal",
                    "value": "hybrid",
                    "effect": "NoSchedule",
                }
            )
        if spec["kind"] == "batch":
            if (
                plan.data.get("version") == 5
                or getattr(plan, "hybrid", None) is not None
            ) and spec["gpu_count"]:
                # vLLM and distributed CUDA use shared memory. This is charged
                # to the Pod's existing memory limit and allocated on demand.
                pod["volumes"] = [
                    {
                        "name": "gpu-shm",
                        "emptyDir": {"medium": "Memory", "sizeLimit": "16Gi"},
                    }
                ]
                container["volumeMounts"] = [
                    {"name": "gpu-shm", "mountPath": "/dev/shm"}
                ]
            job = {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": metadata,
                "spec": {
                    "backoffLimit": 0,
                    "activeDeadlineSeconds": max(
                        1,
                        min(
                            operation.max_runtime_seconds,
                            int(
                                (
                                    operation.grant.lease.runtime_deadline
                                    - datetime.now(UTC)
                                ).total_seconds()
                            ),
                        ),
                    ),
                    "template": template,
                },
            }
            if (
                plan.data.get("version") == 5
                or getattr(plan, "hybrid", None) is not None
            ) and plan.data.get("batch_parallelism", 1) > 1:
                parallelism = plan.data["batch_parallelism"]
                job["spec"].update(
                    completionMode="Indexed",
                    completions=parallelism,
                    parallelism=parallelism,
                )
                pod["affinity"] = {
                    "podAntiAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": [
                            {
                                "labelSelector": {"matchLabels": labels},
                                "topologyKey": "kubernetes.io/hostname",
                            }
                        ]
                    }
                }
            return [job]
        pod["volumes"] = [
            {
                "name": "auth",
                "secret": {"secretName": spec["auth_secret"], "defaultMode": 0o440},
            }
        ]
        container["volumeMounts"] = [
            {"name": "auth", "mountPath": "/run/superplane-auth", "readOnly": True}
        ]
        container["env"] = [
            {
                "name": "SUPERPLANE_AUTH_TOKEN_FILE",
                "value": "/run/superplane-auth/token",
            }
        ]
        container["ports"] = [{"containerPort": spec["port"], "name": "http"}]
        if spec["command"] in (
            ["python3", "/opt/adp-serving/serve.py"],
            ["python3", "/opt/adp-serving/strands.py"],
        ):
            container["readinessProbe"] = {
                "exec": {
                    "command": [
                        "python3",
                        "/opt/adp-serving/probe.py",
                        str(spec["port"]),
                    ]
                },
                "periodSeconds": 10,
                "timeoutSeconds": 10,
                "failureThreshold": 3,
            }
        if plan.data.get("version") == 5 or "serving_replicas" in plan.data:
            pod["volumes"].append(
                {
                    "name": "gpu-shm",
                    "emptyDir": {"medium": "Memory", "sizeLimit": "16Gi"},
                }
            )
            container["volumeMounts"].append(
                {"name": "gpu-shm", "mountPath": "/dev/shm"}
            )
        return [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": metadata,
                "spec": {
                    "replicas": plan.data.get("serving_replicas", 1),
                    **(
                        {"strategy": {"type": "Recreate"}}
                        if "serving_replicas" in plan.data
                        else {}
                    ),
                    "selector": {"matchLabels": labels},
                    "template": template,
                },
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": metadata,
                "spec": {
                    "type": "ClusterIP",
                    "selector": labels,
                    "ports": [
                        {"name": "http", "port": spec["port"], "targetPort": "http"}
                    ],
                },
            },
        ]

    async def apply(
        self,
        operation,
        target,
        plan,
        authorize,
        *,
        record_created=None,
        record_submission=None,
    ):
        governed = "controller_deployment_id" in operation.request.parameters
        if governed and record_created is None:
            raise OperationRefused("governed workload requires durable UID capture")
        if governed and not callable(record_submission):
            raise OperationRefused(
                "governed workload requires original submission evidence"
            )
        references = []
        for obj in self.objects(operation, target, plan):
            if record_submission is not None:
                await record_submission(obj)
            await authorize()
            response = await self.request(
                operation, target, "POST", self.path(target, obj["kind"]), body=obj
            )
            # A duplicate intent is handled by the shared executor. An unexpected
            # existing object cannot authorize adopting or patching someone else's work.
            if response.status_code != 201:
                raise OperationRefused(
                    "workspace workload creation uncertain or refused"
                )
            observed = response.json()
            metadata = observed.get("metadata", {})
            uid = metadata.get("uid")
            if (
                metadata.get("namespace") != target["namespace"]
                or metadata.get("name") != obj["metadata"]["name"]
                or not isinstance(uid, str)
                or not uid
                or ":" in uid
            ):
                raise OperationRefused("created workload UID response is invalid")
            reference = self.reference(obj["kind"], observed)
            if record_created is not None:
                # Persist the provider response itself before another write or
                # later GET can replace its original identity with a namesake.
                await record_created(reference)
            references.append(reference)
        return references

    @staticmethod
    def reference(kind, obj):
        metadata = obj["metadata"]
        return "kubernetes:" + ":".join(
            (kind, metadata["namespace"], metadata["name"], metadata["uid"])
        )

    @staticmethod
    def require_dedicated_node_authority(target):
        if (
            target.get("membership_credential") is not None
            or target.get("shared_membership")
            or target.get("shared_cluster_id")
            or target.get("cluster_placement") == "shared"
        ):
            raise OperationRefused(
                "shared placement requires separate trusted Node observation authority"
            )

    async def ready_nodes(self, operation, target, plan, instances):
        return bool(await self.verified_nodes(operation, target, plan, instances))

    async def verified_nodes(self, operation, target, plan, instances):
        from .node_inventory import enabled, node_identity

        self.require_dedicated_node_authority(target)
        # Preserve provider-observed location, not merely the instance-ID suffix.
        # A label selector is a query hint, not evidence of node ownership.
        import re

        try:
            workspace_id = operation.grant.lease.workspace_id
            approved_regions = {binding["region"] for binding in plan.region_bindings}
            expected = {}
            instance_ids = {}
            hybrid_uids = {}
            for instance in instances:
                instance_id = instance["InstanceId"]
                region = instance["SuperplaneRegion"]
                zone = instance["Placement"]["AvailabilityZone"]
                if (
                    not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance_id)
                    or region not in approved_regions
                    or not re.fullmatch(
                        re.escape(region) + r"(?:[a-z]|-[a-z0-9-]+)", zone
                    )
                ):
                    return None
                provider_id = f"aws:///{zone}/{instance_id}"
                if "SuperplaneHybridNode" in instance:
                    hybrid = instance["SuperplaneHybridNode"]
                    if not isinstance(hybrid, dict):
                        return None
                    from .node_inventory import hybrid_provider_id

                    provider_id = hybrid_provider_id(
                        plan.data["cluster_arn"], hybrid["managed_instance_id"]
                    )
                    hybrid_uids[provider_id] = hybrid["node_uid"]
                if provider_id in expected:
                    return None
                expected[provider_id] = (region, zone)
                instance_ids[provider_id] = instance_id
            if (
                len(expected) != plan.data["node_count"]
                or len({region for region, _ in expected.values()}) != 1
            ):
                return None
        except (KeyError, TypeError, AttributeError):
            return None
        selector = quote("superplane.ai/capacity=" + plan.cluster_name, safe="")
        response = await self.request(
            operation,
            target,
            "GET",
            "/api/v1/nodes?labelSelector=" + selector + "&limit=17",
        )
        if response.status_code != 200:
            return None
        try:
            listing = response.json()
            if not isinstance(listing, dict) or listing.get("metadata", {}).get(
                "continue"
            ):
                return None
        except (ValueError, TypeError, AttributeError):
            return None
        nodes = listing.get("items", [])
        if not isinstance(nodes, list) or len(nodes) != plan.data["node_count"]:
            return None
        # A joined, Ready node is not yet a usable GPU node: the device plugin
        # publishes allocatable nvidia.com/gpu only once the driver/runtime/CNI
        # stack on that node is actually working. Requiring it here, in the same
        # check that gates workload admission, is what turns "the node registered"
        # into "the node can run the requested GPU workload" -- a CPU-only batch
        # workload (gpu_count 0) is unaffected.
        required_gpus = plan.data["workload"]["gpu_count"] or 0
        observed, names, uids = set(), {}, set()
        try:
            for node in nodes:
                if enabled(operation):
                    node_identity(node, target, plan, workspace_id, expected)
                provider_id = node["spec"]["providerID"]
                if provider_id not in expected or provider_id in observed:
                    return None
                region, zone = expected[provider_id]
                metadata = node["metadata"]
                name, uid = metadata.get("name"), metadata.get("uid")
                if (
                    not isinstance(name, str)
                    or not name
                    or not isinstance(uid, str)
                    or not uid
                    or name in names
                    or uid in uids
                    or metadata.get("deletionTimestamp") is not None
                    or (provider_id in hybrid_uids and uid != hybrid_uids[provider_id])
                ):
                    return None
                labels = metadata["labels"]
                if any(
                    labels.get(key) != value
                    for key, value in {
                        "superplane.ai/capacity": plan.cluster_name,
                        "superplane.ai/workspace": workspace_id,
                        "topology.kubernetes.io/region": region,
                        "topology.kubernetes.io/zone": zone,
                    }.items()
                ):
                    return None
                if not any(
                    c.get("type") == "Ready" and c.get("status") == "True"
                    for c in node.get("status", {}).get("conditions", [])
                ) or (
                    required_gpus > 0 and self._allocatable_gpus(node) < required_gpus
                ):
                    return None
                observed.add(provider_id)
                uids.add(uid)
                names[name] = (
                    uid,
                    provider_id,
                    region,
                    zone,
                    instance_ids[provider_id],
                )
            return names if observed == set(expected) else None
        except (KeyError, TypeError, AttributeError, OperationRefused):
            return None

    @staticmethod
    def _allocatable_gpus(node):
        import re
        from decimal import Decimal, DecimalException

        status = node.get("status")
        allocatable = status.get("allocatable") if isinstance(status, dict) else None
        raw = (
            allocatable.get("nvidia.com/gpu", "0")
            if isinstance(allocatable, dict)
            else "0"
        )
        if type(raw) not in {str, int} or len(str(raw)) > 64:
            return 0
        match = re.fullmatch(
            r"([+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))([eE][+-]?[0-9]+|[numkMGTPE]|[KMGTPE]i)?",
            str(raw),
        )
        if match is None:
            return 0
        try:
            number, unit = match.groups()
            value = Decimal(number)
            if unit:
                if unit.endswith("i"):
                    value *= Decimal(1024) ** ("KMGTPE".index(unit[0]) + 1)
                elif unit[0] in "eE" and len(unit) > 1:
                    value *= Decimal(10) ** int(unit[1:])
                else:
                    value *= (
                        Decimal(10)
                        ** {
                            "n": -9,
                            "u": -6,
                            "m": -3,
                            "k": 3,
                            "M": 6,
                            "G": 9,
                            "T": 12,
                            "P": 15,
                            "E": 18,
                        }[unit]
                    )
            return (
                int(value)
                if 0 <= value <= 2**63 - 1 and value == value.to_integral_value()
                else 0
            )
        except (DecimalException, ValueError, OverflowError):
            return 0

    async def workload_ready(
        self,
        operation,
        target,
        plan,
        *,
        known_references=None,
        authorize=None,
        verify_placement=None,
    ):
        spec = plan.data["workload"]
        kind = "Job" if spec["kind"] == "batch" else "Deployment"
        governed = operation is not None and (
            "controller_deployment_id" in operation.request.parameters
        )
        if governed and (known_references is None or authorize is None):
            raise OperationRefused("readiness requires original workload authority")

        def original(obj, object_kind):
            metadata = obj.get("metadata", {})
            prefix = f"kubernetes:{object_kind}:{target['namespace']}:{spec['name']}:"
            uid = metadata.get("uid")
            if (
                metadata.get("namespace") != target["namespace"]
                or metadata.get("name") != spec["name"]
                or not isinstance(uid, str)
                or not uid
                or ":" in uid
                or {r for r in known_references if r.startswith(prefix)}
                != {prefix + uid}
                or metadata.get("deletionTimestamp") is not None
                or metadata.get("annotations", {}).get("superplane.io/deployment")
                != operation.request.parameters["controller_deployment_id"]
                or metadata.get("annotations", {}).get("superplane.io/approved-request")
                != operation.plan_digest
            ):
                raise OperationRefused("original workload UID readiness unavailable")
            return (
                uid,
                metadata.get("generation"),
                metadata.get("resourceVersion"),
            )

        response = await self.request(
            operation, target, "GET", self.path(target, kind, spec["name"])
        )
        if response.status_code != 200:
            return False
        obj = response.json()
        identity = original(obj, kind) if governed else None
        if governed:
            containers = (
                obj.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers", [])
            )
            if len(containers) != 1 or any(
                containers[0].get(key, [] if key == "args" else None) != value
                for key, value in {
                    "name": "workload",
                    "image": spec["image"],
                    "command": spec["command"],
                    "args": spec["args"],
                }.items()
            ):
                raise OperationRefused("approved workload readiness changed")
        if (
            obj.get("metadata", {}).get("labels", {}).get("superplane.ai/capacity")
            != plan.cluster_name
        ):
            return False
        if kind == "Job":
            if obj.get("status", {}).get("succeeded", 0) != 1:
                return False
            if governed:
                from .workload_observation import completed_batch

                return await completed_batch(
                    self,
                    operation,
                    target,
                    plan,
                    obj,
                    authorize,
                    verify_placement=verify_placement,
                )
            return True
        status = obj.get("status", {})
        if governed and obj.get("spec", {}).get("replicas") != plan.data.get(
            "serving_replicas", 1
        ):
            raise OperationRefused("approved serving replica count changed")
        if status.get("observedGeneration", 0) < obj.get("metadata", {}).get(
            "generation", 1
        ) or status.get("availableReplicas", 0) < plan.data.get("serving_replicas", 1):
            return False

        async def service_identity():
            response = await self.request(
                operation, target, "GET", self.path(target, "Service", spec["name"])
            )
            if response.status_code != 200:
                raise OperationRefused("original serving Service unavailable")
            service = response.json()
            identity = original(service, "Service")
            service_spec = service.get("spec", {})
            ports = service_spec.get("ports", [])
            if (
                service_spec.get("type") != "ClusterIP"
                or service_spec.get("selector")
                != {"superplane.ai/capacity": plan.cluster_name}
                or len(ports) != 1
                or any(
                    ports[0].get(key) != value
                    for key, value in {
                        "name": "http",
                        "port": spec["port"],
                        "targetPort": "http",
                    }.items()
                )
            ):
                raise OperationRefused("approved serving route changed")
            return identity

        async def unchanged():
            response = await self.request(
                operation, target, "GET", self.path(target, kind, spec["name"])
            )
            if (
                response.status_code != 200
                or original(response.json(), kind) != identity
            ):
                raise OperationRefused("workload changed during readiness")
            if await service_identity() != service:
                raise OperationRefused("Service changed during readiness")
            await authorize()

        if governed:
            service = await service_identity()
            await authorize()
        secret = await self.request(
            operation, target, "GET", self.path(target, "Secret", spec["auth_secret"])
        )
        if secret.status_code != 200:
            return False
        token = (
            base64.b64decode(
                secret.json().get("data", {}).get("token", ""), validate=True
            )
            .decode()
            .strip()
        )
        if len(token) < 32:
            return False
        # Serving images must implement this explicit token header contract. Probe
        # the same private Service using Kubernetes's scoped service proxy; only a
        # 401/403 without the token followed by 200 with it establishes readiness.
        path = (
            self.path(target, "Service", "http:" + spec["name"] + ":http")
            + "/proxy/healthz"
        )
        denied = await self.request(operation, target, "GET", path)
        if denied.status_code not in (401, 403):
            return False
        if governed:
            await unchanged()
        admitted = await self.request(
            operation, target, "GET", path, headers={"X-Superplane-Token": token}
        )
        if governed:
            await unchanged()
        if admitted.status_code != 200:
            return False
        if governed and is_registered_aws_request(operation.request.parameters):
            from .workload_observation import serving_pod

            return await serving_pod(
                self, operation, target, plan, obj, authorize, verify_placement
            )
        return True

    async def delete(
        self, operation, target, plan, authorize, *, known_references=None
    ):
        observed_objects = []
        for obj in reversed(self.objects(operation, target, plan)):
            path = self.path(target, obj["kind"], obj["metadata"]["name"])
            observed = await self.request(operation, target, "GET", path)
            if observed.status_code == 404:
                continue
            if (
                observed.status_code != 200
                or observed.json()
                .get("metadata", {})
                .get("labels", {})
                .get("superplane.ai/capacity")
                != plan.cluster_name
            ):
                raise OperationRefused("workload ownership unavailable")
            uid = observed.json()["metadata"]["uid"]
            if "controller_deployment_id" in operation.request.parameters:
                reference = self.reference(obj["kind"], observed.json())
                prefix = reference.rsplit(":", 1)[0] + ":"
                originals = {
                    item for item in (known_references or ()) if item.startswith(prefix)
                }
                if originals != {reference}:
                    raise OperationRefused(
                        "original workload UID ownership unavailable"
                    )
            observed_objects.append((path, uid))
        # Verify every object before the first delete. UID preconditions also
        # refuse replacement between this read and the actual provider mutation.
        for path, uid in observed_objects:
            await authorize()
            response = await self.request(
                operation,
                target,
                "DELETE",
                path,
                body={
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "propagationPolicy": "Foreground",
                    "preconditions": {"uid": uid},
                },
            )
            if response.status_code not in (200, 202, 404):
                raise OperationRefused("workload removal uncertain")
