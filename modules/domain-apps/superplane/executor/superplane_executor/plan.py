"""Closed, approval-bound AWS/EKS controller plan; never accept worker arguments."""

import base64
import hashlib
import json
import re
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime

from harness_jobs.identity import MAX_PARAMETER_VALUE_LENGTH, OperationRefused
from harness_jobs.recovery_grant import RecoveryGrant

REGIONAL_BINDING_FIELDS = frozenset(
    {
        "region",
        "image_id",
        "vpc_name",
        "security_group",
        "instance_profile",
        "vpc_id",
        "security_group_id",
        "subnet_ids",
    }
)


@dataclass(frozen=True)
class Plan:
    data: dict
    cluster_name: str
    steps: tuple
    network: dict | None = None
    node_bootstrap: dict | None = None
    cleanup_graph: dict | None = None
    spot_only: bool = False
    hybrid: dict | None = None

    @classmethod
    def read(cls, operation, target):
        try:
            # Recovery validates the original structure under its own finite
            # claim. It cannot renew the immutable deadline for execution.
            if not isinstance(operation.grant, RecoveryGrant):
                cls.operation_deadline(operation)
            return cls.validate_request(
                operation.request,
                target,
                org_id=operation.grant.lease.org_id,
                workspace_id=operation.grant.lease.workspace_id,
                max_resource_units=operation.max_resource_units,
                max_runtime_seconds=operation.max_runtime_seconds,
                max_cost_micros=operation.max_cost_micros,
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OperationRefused(
                "approved controller plan is invalid or unsupported"
            ) from None

    @staticmethod
    def operation_deadline(operation):
        deadline = operation.grant.lease.runtime_deadline
        request = getattr(operation, "request", None)
        parameters = getattr(request, "parameters", {})
        if "registered_deadline_utc" in parameters:
            supplied = parameters["registered_deadline_utc"]
            parsed = datetime.strptime(supplied, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC
            )
            if getattr(request, "action", None) == "teardown":
                return deadline
            if datetime.now(UTC) >= parsed:
                raise OperationRefused("registered workload deadline expired")
            return min(deadline, parsed)
        return deadline

    @classmethod
    def validate_request(
        cls,
        request,
        target,
        *,
        org_id,
        workspace_id,
        max_resource_units,
        max_runtime_seconds,
        max_cost_micros,
    ):
        """Pure plan validation shared by preview and execution.

        This method neither grants authority nor constructs an execution identity.
        Execution still obtains its request and envelope from VerifiedOperation.
        """
        try:
            if request.action not in {"provision", "teardown"}:
                raise ValueError("unsupported controller action")
            data = json.loads(request.parameters["controller_plan"])
            steps = json.loads(request.parameters["execution_steps"])
            allocation = request.parameters["allocation_id"]
            required = {
                "version",
                "cluster_arn",
                "endpoint",
                "namespace",
                "provider_account_id",
                "region",
                "image_id",
                "instance_type",
                "node_count",
                "disk_size",
                "instance_profile",
                "vpc_name",
                "security_group",
                "service_cidr",
                "certificate_authority",
                "workload",
            }
            if data.get("version") in {2, 3, 4, 5}:
                fields = (required - {"certificate_authority"}) | {
                    "certificate_authority_sha256"
                }
                if data["version"] in {3, 4, 5}:
                    fields = (fields - {"instance_type"}) | {
                        "accelerators",
                        "max_gpus_per_node",
                        "cpus",
                        "memory_gb",
                    }
                if data["version"] == 4:
                    fields = (fields - REGIONAL_BINDING_FIELDS) | {"regions_sha256"}
                    if "aws_native_placement" in data:
                        fields |= {"aws_native_placement"}
                    if (
                        "registered_hybrid" in request.parameters
                        and "batch_parallelism" in data
                    ):
                        fields |= {"batch_parallelism"}
                if data["version"] == 5:
                    fields = (
                        fields
                        - {"image_id", "instance_profile", "vpc_name", "security_group"}
                    ) | {"compute_connection", "spot"}
                    if "batch_parallelism" in data:
                        fields |= {"batch_parallelism"}
                if "serving_replicas" in data:
                    fields |= {"serving_replicas"}
                if set(data) != fields:
                    raise ValueError("unsupported versioned plan")
                ca = request.parameters["controller_certificate_authority"]
                if (
                    not isinstance(ca, str)
                    or not 1 <= len(ca) <= MAX_PARAMETER_VALUE_LENGTH
                    or hashlib.sha256(ca.encode()).hexdigest()
                    != data["certificate_authority_sha256"]
                ):
                    raise ValueError("approved certificate binding changed")
                # Public trust material only. Parsing a local in-memory trust
                # store verifies this is a real PEM certificate, with no network
                # discovery or credential construction at preview time.
                pem = base64.b64decode(ca, validate=True).decode("ascii")
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                tls.load_verify_locations(cadata=pem)
                data.pop("certificate_authority_sha256")
                data["certificate_authority"] = ca
            elif (
                set(data) != required
                or data.get("version") != 1
                or "controller_certificate_authority" in request.parameters
            ):
                raise ValueError("unsupported plan")
            if any(
                data[key] != target[key]
                for key in ("cluster_arn", "endpoint", "namespace")
            ):
                raise ValueError("workspace target mismatch")
            if data["version"] == 4:
                encoded = request.parameters["controller_regions"]
                if len(encoded) > MAX_PARAMETER_VALUE_LENGTH or hashlib.sha256(
                    encoded.encode()
                ).hexdigest() != data.pop("regions_sha256"):
                    raise ValueError("regional binding digest mismatch")
                regions = data["regions"] = json.loads(encoded)
                native_aws = data.get("aws_native_placement")
                if "aws_native_placement" in data:
                    from superplane_contracts.registered_profiles import (
                        valid_native_aws_policy,
                    )

                    if (
                        not valid_native_aws_policy(native_aws)
                        or regions != []
                        or "registered_hybrid" not in request.parameters
                    ):
                        raise ValueError("native AWS placement policy differs")
                if (
                    not isinstance(regions, list)
                    or not (
                        regions == []
                        if native_aws is not None
                        else 1 <= len(regions) <= 4
                    )
                    or any(set(entry) != REGIONAL_BINDING_FIELDS for entry in regions)
                    or any(
                        not re.fullmatch(
                            r"[a-z]{2}(?:-gov)?-[a-z]+-\d", entry["region"]
                        )
                        or not re.fullmatch(r"ami-[a-f0-9]{8,17}", entry["image_id"])
                        or not re.fullmatch(r"vpc-[a-f0-9]{8,17}", entry["vpc_id"])
                        or not re.fullmatch(
                            r"sg-[a-f0-9]{8,17}", entry["security_group_id"]
                        )
                        or not isinstance(entry["subnet_ids"], list)
                        or not 1 <= len(entry["subnet_ids"]) <= 8
                        or len(set(entry["subnet_ids"])) != len(entry["subnet_ids"])
                        or any(
                            not re.fullmatch(r"subnet-[a-f0-9]{8,17}", subnet)
                            for subnet in entry["subnet_ids"]
                        )
                        or not re.fullmatch(
                            r"[A-Za-z0-9+=,.@_-]{1,128}", entry["instance_profile"]
                        )
                        or any(
                            not isinstance(entry[key], str)
                            or not 1 <= len(entry[key]) <= 255
                            for key in ("vpc_name", "security_group")
                        )
                        for entry in regions
                    )
                    # Regional AMI IDs are not portable across regions: a repeated
                    # image id across two entries is a copy-paste error, not a
                    # legitimate alternative. Repeated regions are ambiguous.
                    or len({entry["region"] for entry in regions}) != len(regions)
                    or len({entry["image_id"] for entry in regions}) != len(regions)
                ):
                    raise ValueError("unbounded regional resources")
                if (
                    not re.fullmatch(r"\d{12}", data["provider_account_id"])
                    or type(data["node_count"]) is not int
                    or not 1 <= data["node_count"] <= 16
                    or type(data["disk_size"]) is not int
                    or not 20 <= data["disk_size"] <= 2048
                ):
                    raise ValueError("unbounded resources")
            elif data["version"] == 5:
                from superplane_contracts.registered_profiles import (
                    valid_nebius_capacity,
                )

                if not valid_nebius_capacity(data) or not re.fullmatch(
                    r"\d{12}", data["provider_account_id"]
                ):
                    raise ValueError("unbounded Nebius resources")
                if "batch_parallelism" in data and (
                    type(data["batch_parallelism"]) is not int
                    or not 1 <= data["batch_parallelism"] <= data["node_count"]
                ):
                    raise ValueError("unbounded batch parallelism")
            elif (
                not re.fullmatch(r"\d{12}", data["provider_account_id"])
                or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", data["region"])
                or not re.fullmatch(r"ami-[a-f0-9]{8,17}", data["image_id"])
                or (
                    data["version"] != 3
                    and not re.fullmatch(r"[a-z0-9]+\.[a-z0-9]+", data["instance_type"])
                )
                or not re.fullmatch(
                    r"[A-Za-z0-9+=,.@_-]{1,128}", data["instance_profile"]
                )
                or any(
                    not isinstance(data[key], str) or not 1 <= len(data[key]) <= 255
                    for key in ("vpc_name", "security_group")
                )
                or type(data["node_count"]) is not int
                or not 1 <= data["node_count"] <= 16
                or type(data["disk_size"]) is not int
                or not 20 <= data["disk_size"] <= 2048
            ):
                raise ValueError("unbounded resources")
            control = (
                request.action == "teardown"
                and data["version"] in {2, 3, 4, 5}
                and bool(request.parameters.get("controller_deployment_id"))
                and bool(request.parameters.get("controller_source_operation_id"))
            )
            if (
                type(max_resource_units) is not int
                or type(max_runtime_seconds) is not int
                or max_runtime_seconds <= 0
                or type(max_cost_micros) is not int
                or (control and (max_resource_units != 0 or max_cost_micros != 0))
                or (
                    not control
                    and (
                        data["node_count"] > max_resource_units or max_cost_micros <= 0
                    )
                )
            ):
                raise ValueError("approved finite envelope required")
            # The EKS control plane keeps its own fixed region regardless of which
            # approved compute region SkyPilot selects (#5926 carries the resulting
            # cross-region traffic). Versions 1-3 keep the stricter same-region
            # check: their one compute region must be the cluster's own region.
            if data["version"] in {4, 5}:
                if data["cluster_arn"].split(":")[4] != data["provider_account_id"]:
                    raise ValueError("cloud target mismatch")
            elif data["cluster_arn"].split(":")[3:5] != [
                data["region"],
                data["provider_account_id"],
            ]:
                raise ValueError("cloud target mismatch")
            if (
                request.parameters.get("provider")
                != ("nebius" if data["version"] == 5 else "aws")
                or request.parameters.get("provider_account_id")
                != data["provider_account_id"]
            ):
                raise ValueError("provider identity mismatch")
            name = (
                "sp-"
                + hashlib.sha256(
                    json.dumps(
                        [
                            org_id,
                            workspace_id,
                            allocation,
                        ]
                    ).encode()
                ).hexdigest()[:32]
            )
            # Exact actions use the shared reviewed AWS effect vocabulary. Creating
            # steps remain blocked by allocation seals; delete_cluster cannot create.
            from .node_command_plan import (
                actions as node_actions,
                read as read_node_bootstrap,
            )

            aws_hybrid = (
                data["version"] == 4 and "registered_hybrid" in request.parameters
            )
            hybrid = None
            if data["version"] == 5 or aws_hybrid:
                if request.action != "provision" and not (
                    control
                    and request.parameters.get("registered_execution_mode")
                    == "issue-agent"
                ):
                    raise ValueError("Hybrid cleanup requires approved direct teardown")
                if any(
                    key.startswith("controller_network_")
                    or key == "controller_node_bootstrap"
                    for key in request.parameters
                ):
                    raise ValueError(
                        "Legacy AWS bootstrap cannot be mixed with the hybrid script path"
                    )
                from .nebius_hybrid_plan import (
                    validate as validate_hybrid,
                    steps as hybrid_steps,
                )

                hybrid = json.loads(request.parameters["registered_hybrid"])
                validate_hybrid(hybrid, data["node_count"], data["cluster_arn"])
                if aws_hybrid and data["node_count"] > 8:
                    raise ValueError(
                        "AWS hybrid node count exceeds the supported bound"
                    )
                if (
                    aws_hybrid
                    and not data.get("aws_native_placement")
                    and (
                        len(data["regions"]) != 1
                        or data["node_count"] > 8
                        or data["regions"][0]["region"]
                        == data["cluster_arn"].split(":")[3]
                    )
                ):
                    raise ValueError(
                        "AWS hybrid requires one explicit remote compute region"
                    )
                if (
                    aws_hybrid
                    and "batch_parallelism" in data
                    and (
                        type(data["batch_parallelism"]) is not int
                        or not 1 <= data["batch_parallelism"] <= data["node_count"]
                    )
                ):
                    raise ValueError("unbounded batch parallelism")
                node_bootstrap = None
            else:
                node_bootstrap = read_node_bootstrap(request.parameters, data, target)
            actions = node_actions(
                request.action,
                node_bootstrap is not None,
                cleanup=request.parameters.get("registered_retention") == "cleanup",
            )
            if (
                "registered_execution_mode" in request.parameters
                and data["version"] != 5
                and not aws_hybrid
            ):
                if (
                    request.parameters["registered_execution_mode"] != "issue-agent"
                    or request.action != "provision"
                    or request.parameters.get("registered_bootstrap")
                    != "skypilot-native"
                    or request.parameters.get("registered_retention") != "cleanup"
                    or node_bootstrap is not None
                    or data.get("network") is not None
                ):
                    raise ValueError("unsupported direct execution plan")
                actions = ("launch", "delete_cluster")
            expected = tuple(
                {
                    "step_id": str(index + 1),
                    "provider": "aws",
                    "operation_kind": action,
                    "target": name,
                }
                for index, action in enumerate(actions)
            )
            if data["version"] == 5 or aws_hybrid:
                expected = tuple(
                    hybrid_steps(
                        org_id,
                        workspace_id,
                        allocation,
                        data["node_count"],
                        provider="aws" if aws_hybrid else "nebius",
                        teardown=control,
                    )
                )
            from .cleanup_graph import (
                PARAMETER as GRAPH,
                read as read_graph,
                steps as graph_steps,
            )

            graph = None
            if GRAPH in request.parameters:
                if not control or data["version"] == 5:
                    raise ValueError("staged cleanup requires governed teardown")
                from .workspace import Workspace

                Workspace.require_dedicated_node_authority(target)
                graph = read_graph(request.parameters[GRAPH])
                expected = tuple(json.loads(graph_steps(graph, name)))
            if steps != list(expected):
                raise ValueError("plan descriptors mismatch")
            workload = data["workload"]
            if set(workload) != {
                "kind",
                "name",
                "image",
                "command",
                "args",
                "gpu_count",
                "cpu",
                "memory",
                "port",
                "auth_secret",
            }:
                raise ValueError("unsupported workload")
            if (data["version"] == 5 or aws_hybrid) and not control:
                if (
                    type(workload["gpu_count"]) is not int
                    or data.get("batch_parallelism", 1) * workload["gpu_count"]
                    > max_resource_units
                ):
                    raise ValueError("parallel workload exceeds approved physical GPUs")
            if workload["kind"] not in ("batch", "serving") or not re.fullmatch(
                r"[a-z][a-z0-9-]{0,50}", workload["name"]
            ):
                raise ValueError("invalid workload")
            if not re.fullmatch(
                r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", workload["image"]
            ):
                raise ValueError("workload image must be immutable")
            for key in ("command", "args"):
                if (
                    not isinstance(workload[key], list)
                    or len(workload[key]) > 32
                    or any(
                        not isinstance(x, str) or len(x) > 1024 for x in workload[key]
                    )
                ):
                    raise ValueError("invalid workload invocation")
            if (
                type(workload["gpu_count"]) is not int
                or not 0 <= workload["gpu_count"] <= 8
            ):
                raise ValueError("invalid GPU request")
            if data["version"] in {3, 4, 5}:
                choices = data["accelerators"]
                limit = data["max_gpus_per_node"]
                if (
                    type(limit) is not int
                    or not 1 <= limit <= 8
                    or not isinstance(choices, list)
                    or not choices
                    or any(
                        not isinstance(choice, str)
                        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}:[1-8]", choice)
                        for choice in choices
                    )
                    or len(set(choices)) != len(choices)
                    or any(
                        not max(1, workload["gpu_count"])
                        <= int(choice.rsplit(":", 1)[1])
                        <= limit
                        for choice in choices
                    )
                    or (
                        not control and data["node_count"] * limit != max_resource_units
                    )
                ):
                    raise ValueError(
                        "GPU choices must fit the approved physical capacity"
                    )
            if not re.fullmatch(
                r"[1-9][0-9]{0,4}m?", workload["cpu"]
            ) or not re.fullmatch(r"[1-9][0-9]{0,4}[MG]i", workload["memory"]):
                raise ValueError("invalid workload resources")
            if data["version"] in {3, 4, 5}:
                cpu_millis = int(workload["cpu"].removesuffix("m")) * (
                    1 if workload["cpu"].endswith("m") else 1000
                )
                memory_mib = int(workload["memory"][:-2]) * (
                    1024 if workload["memory"].endswith("Gi") else 1
                )
                if (
                    type(data["cpus"]) is not int
                    or not 1 <= data["cpus"] <= 1024
                    or type(data["memory_gb"]) is not int
                    or not 1 <= data["memory_gb"] <= 16384
                    or data["cpus"] * 1000 <= cpu_millis
                    or data["memory_gb"] * 1024 <= memory_mib
                ):
                    raise ValueError(
                        "machine CPU and memory minimums must leave room for node services"
                    )
            if "serving_replicas" in data and workload["kind"] != "serving":
                raise ValueError("batch cannot declare serving replicas")
            if workload["kind"] == "serving":
                replicas = data.get("serving_replicas", 1)
                gpus = workload["gpu_count"]
                per_node = data.get("max_gpus_per_node")
                if per_node is not None and data.get("accelerators"):
                    per_node = min(
                        [per_node]
                        + [
                            int(choice.rsplit(":", 1)[1])
                            for choice in data["accelerators"]
                        ]
                    )
                if (
                    type(replicas) is not int
                    or replicas < 1
                    or gpus < 1
                    or (not control and replicas * gpus > max_resource_units)
                    or (
                        per_node is not None
                        and replicas > data["node_count"] * (per_node // gpus)
                    )
                ):
                    raise ValueError("serving replicas do not fit approved nodes")
                if (
                    type(workload["port"]) is not int
                    or not 1024 <= workload["port"] <= 65535
                    or not re.fullmatch(
                        r"[a-z][a-z0-9-]{0,62}", workload["auth_secret"]
                    )
                ):
                    raise ValueError("serving authentication required")
            elif workload["port"] is not None or workload["auth_secret"] is not None:
                raise ValueError("batch cannot expose a serving endpoint")
            from .network_plan import read_network

            network = read_network(request.parameters, data)
            if network is not None and network["cluster"]["cluster_id"] != target.get(
                "cluster_id"
            ):
                raise ValueError("approved network cluster identity changed")
            from .network_probe_contract import read as probe_contract

            probe_contract(
                data,
                org_id=org_id,
                workspace_id=workspace_id,
                request_id=request.idempotency_key
                if request.action == "provision"
                else None,
                allocation_id=allocation,
            )
            spot_only = any(key.startswith("registered_") for key in request.parameters)
            if data["version"] == 5:
                if "registered_compute_connection" in request.parameters:
                    if request.parameters[
                        "registered_compute_connection"
                    ] != json.dumps(
                        data["compute_connection"],
                        sort_keys=True,
                        separators=(",", ":"),
                    ):
                        raise ValueError("Nebius compute binding changed")
                # The producer's first profile preview has only the public hybrid
                # descriptor; final registered execution also seals its admission.
                if "registered_spot" in request.parameters and (
                    request.parameters.get("registered_spot")
                    != str(data["spot"]).lower()
                    or request.parameters.get("registered_regions")
                    != json.dumps([data["region"]], separators=(",", ":"))
                    or request.parameters.get("registered_execution_mode")
                    != "issue-agent"
                    or request.parameters.get("registered_bootstrap")
                    != "skypilot-hybrid"
                    or request.parameters.get("registered_retention") != "cleanup"
                    or "registered_compute_connection" not in request.parameters
                ):
                    raise ValueError("registered Nebius hybrid binding changed")
                spot_only = data["spot"]
            elif aws_hybrid:
                regions = [binding["region"] for binding in data["regions"]]
                spot_only = data.get("aws_native_placement", {}).get("spot", True)
                if "registered_spot" in request.parameters and (
                    request.parameters.get("registered_spot") != str(spot_only).lower()
                    or request.parameters.get("registered_retention") != "cleanup"
                    or request.parameters.get("registered_execution_mode")
                    != "issue-agent"
                    or request.parameters.get("registered_bootstrap")
                    != "skypilot-hybrid"
                    or request.parameters.get("registered_regions")
                    != json.dumps(regions, separators=(",", ":"))
                ):
                    raise ValueError("registered AWS hybrid binding changed")
            elif spot_only:
                regions = (
                    [binding["region"] for binding in data["regions"]]
                    if data["version"] == 4
                    else []
                )
                if (
                    request.parameters.get("registered_spot") != "true"
                    or request.parameters.get("registered_retention")
                    not in {"cleanup", "retain"}
                    or not regions
                    or request.parameters.get("registered_regions")
                    != json.dumps(regions, separators=(",", ":"))
                    or not (
                        (
                            request.parameters.get("registered_bootstrap")
                            == "skypilot-native"
                            and node_bootstrap is None
                            and regions == [data["cluster_arn"].split(":")[3]]
                        )
                        or (
                            "registered_bootstrap" not in request.parameters
                            and node_bootstrap is not None
                            and network is not None
                        )
                    )
                ):
                    raise ValueError(
                        "registered Spot plan requires an exact regional bootstrap"
                    )
            return cls(
                data,
                name,
                expected,
                network,
                node_bootstrap,
                graph,
                spot_only,
                hybrid,
            )
        except (KeyError, TypeError, ValueError, AttributeError, ssl.SSLError):
            raise OperationRefused(
                "approved controller plan is invalid or unsupported"
            ) from None

    @property
    def native_aws(self):
        return self.data.get("aws_native_placement")

    @property
    def region_bindings(self):
        """Every approved region binding, uniformly, regardless of plan version.

        Versions 1-3 have exactly one binding (their flat single-region fields);
        version 4 has the approved bounded set. Callers that must check or search
        every approved region -- pre-create authorization and inventory discovery
        -- iterate this instead of special-casing `data["regions"]`.
        """
        if self.data["version"] == 5:
            return ({"region": self.data["region"]},)
        if self.data["version"] == 4:
            return tuple(self.data["regions"])
        return (
            {
                key: self.data[key]
                for key in (
                    "region",
                    "image_id",
                    "vpc_name",
                    "security_group",
                    "instance_profile",
                )
            },
        )

    def resource_reference(self, kind, reference, region):
        """Use one durable identity in launch receipts, recovery and inventory."""
        if self.data["version"] == 5:
            if (
                region != self.data["region"]
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", kind)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reference)
            ):
                raise OperationRefused("Nebius resource identity outside approval")
            return f"nebius://{self.data['compute_connection']['project_id']}/{region}/{kind}/{reference}"
        if self.data["version"] != 4:
            return reference
        if (
            (
                not isinstance(region, str)
                or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region)
            )
            if self.native_aws
            else region not in {binding["region"] for binding in self.region_bindings}
        ):
            raise OperationRefused("resource region is outside approval")
        resource_type = "elastic-ip" if kind == "address" else kind.replace("_", "-")
        return f"arn:aws:ec2:{region}:{self.data['provider_account_id']}:{resource_type}/{reference}"

    @property
    def cluster_region(self):
        """The EKS control plane's own fixed region, independent of compute region."""
        return self.data["cluster_arn"].split(":")[3]

    def join_path(self, region):
        native_aws = self.data.get("aws_native_placement")
        if (
            native_aws
            and isinstance(region, str)
            and re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region)
        ):
            return "hybrid"
        if (
            (
                not isinstance(region, str)
                or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region)
            )
            if native_aws
            else region not in {binding["region"] for binding in self.region_bindings}
        ):
            raise OperationRefused("compute region is outside approval")
        return (
            "native"
            if self.data["version"] != 5 and region == self.cluster_region
            else "hybrid"
        )

    def require_supported_join(self):
        if self.hybrid is not None:
            from .nebius_hybrid_plan import validate

            validate(self.hybrid, self.data["node_count"], self.data["cluster_arn"])
            return
        if self.data["version"] == 4 and any(
            self.join_path(binding["region"]) == "hybrid"
            for binding in self.region_bindings
        ):
            from .node_command_plan import validate

            try:
                descriptor = validate(self.node_bootstrap)
                hybrid = descriptor["hybrid"]
                account = re.escape(self.data["provider_account_id"])
                if (
                    self.network is None
                    or not {"wrapper_sha256", "nodeadm_commit", "nodeadm_sha256"}
                    <= hybrid.keys()
                    or not re.fullmatch(
                        rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_-]{{1,64}}",
                        hybrid["role_arn"],
                    )
                    or not re.fullmatch(
                        rf"arn:aws:kms:{re.escape(self.cluster_region)}:{account}:key/[a-f0-9-]{{36}}",
                        hybrid["secret_key_arn"],
                    )
                ):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise OperationRefused(
                    "cross-region capacity requires approved hybrid joining"
                ) from None

    @property
    def user_id(self):
        return hashlib.sha256(self.cluster_name.encode()).hexdigest()[:8]

    @property
    def cloud_cluster_name(self):
        # Pinned AWS permits 248 characters; this name needs no truncation.
        return self.cluster_name + "-" + self.user_id

    @property
    def request_environment(self):
        return {
            "SKYPILOT_USER_ID": self.user_id,
            "SKYPILOT_USER": "superplane-executor",
        }

    def node_config(self, operation, instance=None):
        data = self.data
        config = {
            "apiVersion": "node.eks.aws/v1alpha1",
            "kind": "NodeConfig",
            "spec": {
                "cluster": {
                    "name": data["cluster_arn"].split("/")[-1],
                    "apiServerEndpoint": data["endpoint"],
                    "certificateAuthority": data["certificate_authority"],
                    "cidr": data["service_cidr"],
                },
                "kubelet": {
                    "flags": [
                        "--node-labels=superplane.ai/capacity="
                        + self.cluster_name
                        + ",superplane.ai/workspace="
                        + operation.grant.lease.workspace_id,
                        "--register-with-taints=superplane.ai/capacity="
                        + self.cluster_name
                        + ":NoSchedule",
                    ]
                },
            },
        }
        if (
            instance is not None
            and self.join_path(instance["SuperplaneRegion"]) == "hybrid"
        ):
            config["spec"]["kubelet"]["flags"][0] += (
                ",topology.kubernetes.io/region="
                + instance["SuperplaneRegion"]
                + ",topology.kubernetes.io/zone="
                + instance["Placement"]["AvailabilityZone"]
            )
        return config

    def task(self, operation):
        data = self.data
        if data["version"] == 5:
            from .nebius_task import task

            return task(self, operation)
        config = self.node_config(operation)
        # JSON is YAML-compatible. This generated nodeadm configuration contains
        # only public EKS discovery data. Node auth uses the existing instance role;
        # no hybrid activation code or service credential enters SkyPilot task state.
        encoded = base64.b64encode(json.dumps(config).encode()).decode()
        task = {
            "name": self.cluster_name,
            "num_nodes": data["node_count"],
            "resources": {
                "cloud": "aws",
                "use_spot": self.spot_only,
                "disk_size": data["disk_size"],
                "labels": {"superplane-capacity": self.cluster_name},
            },
            "setup": "set -eu\nprintf '%s' '"
            + encoded
            + "' | base64 -d | sudo tee /etc/eks/superplane-node.json >/dev/null\nsudo nodeadm init --config-source file:///etc/eks/superplane-node.json",
            "run": "remaining=$(("
            + str(int(self.operation_deadline(operation).timestamp()))
            + ' - $(date +%s))); if [ "$remaining" -gt 0 ]; then sleep "$remaining"; fi',
        }
        if self.hybrid is not None:
            from .nebius_task import setup_with_marker

            task["setup"] = setup_with_marker(self.hybrid, operation)
            task["resources"]["labels"].update(
                {
                    "superplane-org": operation.grant.lease.org_id,
                    "superplane-workspace": operation.grant.lease.workspace_id,
                    "superplane-operation": operation.grant.lease.operation_id,
                    "superplane-allocation": operation.request.parameters[
                        "allocation_id"
                    ],
                }
            )
        if self.node_bootstrap is not None:
            # SSM is the sole bootstrap owner for this explicitly approved path.
            # Neither public NodeConfig nor bootstrap invocation enters SkyPilot.
            task["setup"] = "true"
            task["resources"]["labels"].update(
                {
                    "superplane-org": operation.grant.lease.org_id,
                    "superplane-workspace": operation.grant.lease.workspace_id,
                }
            )
        if self.spot_only:
            task["resources"]["labels"]["superplane-spot-only"] = "true"
        if self.native_aws:
            task["resources"]["labels"].update(
                {
                    "superplane-spot-only": str(self.spot_only).lower(),
                    "superplane-placement": "native-aws-v1",
                    "superplane-account": data["provider_account_id"],
                    "superplane-profile": self.native_aws["instance_profile"],
                    "superplane-disk-gb": str(data["disk_size"]),
                    "superplane-node-count": str(data["node_count"]),
                    "superplane-max-gpus-per-node": str(data["max_gpus_per_node"]),
                }
            )
            task["resources"].update(
                cpus=f"{data['cpus']}+", memory=f"{data['memory_gb']}+"
            )
            if len(data["accelerators"]) == 1:
                task["resources"]["accelerators"] = data["accelerators"][0]
            else:
                labels = task["resources"].pop("labels")
                task["resources"]["any_of"] = [
                    {"accelerators": gpu, "labels": dict(labels)}
                    for gpu in data["accelerators"]
                ]
        elif data["version"] == 4:
            # Eligible region x GPU alternatives for this allocation. SkyPilot
            # performs the actual selection; every candidate retains its own
            # approved region's image, VPC, security group and node identity.
            # No executor-side ranking, instance choice or provider fallback.
            task["resources"]["any_of"] = [
                {
                    "region": region["region"],
                    "image_id": region["image_id"],
                    "accelerators": accelerator,
                    "_cluster_config_overrides": {
                        "aws": {
                            "remote_identity": region["instance_profile"],
                            "vpc_name": region["vpc_name"],
                            "security_group_name": region["security_group"],
                            "disk_encrypted": True,
                        }
                    },
                }
                for region in data["regions"]
                for accelerator in data["accelerators"]
            ]
            task["resources"]["labels"]["superplane-max-gpus-per-node"] = str(
                data["max_gpus_per_node"]
            )
            # The pinned backend guard (installation/skypilot_runtime.py) re-checks
            # this exact approved [region, image_id] set at the moment EC2 would
            # create the instance -- SkyPilot's own selection is re-verified, not
            # trusted, before any resource exists.
            task["resources"]["labels"]["superplane-approved-regions"] = json.dumps(
                [[region["region"], region["image_id"]] for region in data["regions"]],
                separators=(",", ":"),
            )
            for candidate in task["resources"]["any_of"]:
                if self.spot_only and self.node_bootstrap is None:
                    # SkyPilot 0.12 drops AWS overrides during Resources.copy.
                    # Provider supplies the one selected region's four AWS
                    # fields on the supported launch API instead. Cloud-init
                    # creates SkyPilot's default SSH user on the vendor image.
                    candidate.pop("_cluster_config_overrides")
                binding = next(
                    b for b in data["regions"] if b["region"] == candidate["region"]
                )
                candidate["labels"] = {
                    **task["resources"]["labels"],
                    "superplane-binding-version": "1",
                    "superplane-account": data["provider_account_id"],
                    "superplane-region": binding["region"],
                    "superplane-image": binding["image_id"],
                    "superplane-vpc": binding["vpc_id"],
                    "superplane-subnets": ",".join(binding["subnet_ids"]),
                    "superplane-security-group": binding["security_group_id"],
                    "superplane-profile": binding["instance_profile"],
                    "superplane-disk-gb": str(data["disk_size"]),
                    "superplane-node-count": str(data["node_count"]),
                }
                if self.spot_only:
                    candidate["use_spot"] = True
            task["resources"]["cpus"] = f"{data['cpus']}+"
            task["resources"]["memory"] = f"{data['memory_gb']}+"
        elif data["version"] == 3:
            # Alternatives for this allocation. SkyPilot performs selection;
            # every candidate retains the installed AWS identity/network/image.
            task["resources"]["region"] = data["region"]
            task["resources"]["image_id"] = data["image_id"]
            task["resources"]["any_of"] = [
                {"accelerators": value} for value in data["accelerators"]
            ]
            task["resources"]["labels"]["superplane-max-gpus-per-node"] = str(
                data["max_gpus_per_node"]
            )
            task["resources"]["cpus"] = f"{data['cpus']}+"
            task["resources"]["memory"] = f"{data['memory_gb']}+"
        else:
            task["resources"]["region"] = data["region"]
            task["resources"]["image_id"] = data["image_id"]
            task["resources"]["instance_type"] = data["instance_type"]
        return json.dumps(task)
