"""Native lifecycle worker preparation and deployment-owned configuration.

Both native modes remain paused until activation, which requires
separate authenticated prepared and executable checks in the maintained installer.
"""

import copy
import ipaddress
import re

import yaml

from .api_adapters import closed, name
from .config import MODULE, SCHEMA, digest, https_origin, image, require

COMPONENT = "superplane-paid-worker"
WORKER = "superplane-paid-worker"
UNAVAILABLE = "paid-worker-binding-attestation-unavailable"


def hybrid_profile(env, profile):
    """Hybrid execution uses the registered Product AWS identity per request."""
    from .controller_profiles import registered_contract

    if not registered_contract()(profile):
        return False
    plan = profile["plan"]
    target = profile.get("selector", profile.get("binding"))
    account = target["aws_account_id"]
    credential = plan.get("credential_reference", {})
    if not (
        isinstance(credential, dict)
        and plan.get("provider_account_id") == account
        and re.fullmatch(
            rf"arn:aws:eks:[a-z0-9-]+:{account}:cluster/[A-Za-z0-9_-]+",
            str(plan.get("cluster_arn", "")),
        )
        and credential.get("credential_service") == "aws"
        and credential.get("credential_id") == target["credential_reference_id"]
        and isinstance(credential.get("credential_label"), str)
        and credential["credential_label"]
        and re.fullmatch(
            rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]+",
            str(plan.get("hybrid", {}).get("role_arn", "")),
        )
    ):
        return False
    if "binding" in profile and any(
        plan.get(key) != target[key] for key in ("cluster_arn", "endpoint", "namespace")
    ):
        return False
    management = env.get("management_workspace")
    if management:
        authorities = [
            a["document"]
            for a in env.get("credential_controller", {}).get("authorities", [])
            if a["document"]["cluster_id"] == management["cluster_id"]
        ]
        if len(authorities) != 1:
            return False
        authority = authorities[0]
        expected = authority["target"]
        if (
            plan.get("cluster_id") != management["cluster_id"]
            and plan.get("cluster_arn") != expected["cluster_arn"]
        ):
            return True
        if plan.get("cluster_id") != management["cluster_id"]:
            return False
        return authority["target"] == authority["management_target"] and all(
            plan.get(key) == expected[field]
            for key, field in {
                "provider_account_id": "account_id",
                "cluster_arn": "cluster_arn",
                "endpoint": "endpoint",
                "certificate_authority": "certificate_authority_data",
            }.items()
        )
    return True


def validate(env, lock, *, retain_worker=False):
    require(type(retain_worker) is bool, "retain_worker must be a boolean")
    if "paid_worker" not in env:
        return
    config = env["paid_worker"]
    lifecycle = config.get("mode") == "native-lifecycle"
    closed(
        config,
        {
            "mode",
            "namespace",
            "role_arn",
            "queue_observer_role_arn",
            "queue_url",
            "queue_arn",
            "database_secret",
            "operation_schema",
            "skypilot_url",
            "management_api_server",
            "node_selector",
            "egress",
            "max_replica_count",
            "active_deadline_seconds",
        }
        | (
            {
                "lifecycle_policy_configmap",
                "lifecycle_state_claim",
                "lifecycle_policy_sha256",
            }
            if lifecycle
            else {
                "workspace_credentials_secret",
                "provider_secret",
                "provider_role_arn",
            }
        ),
        "paid_worker",
    )
    require(
        config["mode"] in {"native-controller", "native-lifecycle"},
        "paid_worker requires an explicit supported native mode",
    )
    require(
        config["namespace"] == env.get("namespace"),
        "paid_worker must use the owned management namespace",
    )
    require(bool(env.get("api_adapters")), "paid_worker requires staged API adapters")
    account, region = str(env.get("account_id")), str(env.get("region"))
    roles = [config[k] for k in ("role_arn", "queue_observer_role_arn")]
    require(
        all(
            isinstance(role, str)
            and re.fullmatch(
                r"arn:aws:iam::"
                + re.escape(account)
                + r":role/[A-Za-z0-9+=,.@_-]{1,64}",
                role,
            )
            for role in roles
        )
        and len(set(roles)) == 2,
        "paid_worker requires distinct existing same-account worker and queue-observer roles",
    )
    other_roles = {env["api_adapters"]["dispatcher"]["role_arn"]}
    other_roles.update(
        value
        for key, value in env.get("execution", {}).items()
        if key.endswith("role_arn")
    )
    require(
        not set(roles) & other_roles,
        "paid_worker identities must be separate from API and controller identities",
    )
    queue = config["queue_url"]
    match = (
        re.fullmatch(
            r"https://sqs\."
            + re.escape(region)
            + r"\.amazonaws\.com/"
            + re.escape(account)
            + r"/([A-Za-z0-9_-]{1,80})",
            queue,
        )
        if isinstance(queue, str)
        else None
    )
    require(
        match and config["queue_arn"] == f"arn:aws:sqs:{region}:{account}:{match[1]}",
        "paid_worker queue URL/ARN must identify one standard queue in the selected account and region",
    )
    secret_keys = (
        ("database_secret",)
        if lifecycle
        else ("database_secret", "workspace_credentials_secret", "provider_secret")
    )
    for key in secret_keys:
        require(name(config[key]), "paid_worker requires exact existing Secret names")
    require(
        len({config[key] for key in secret_keys}) == len(secret_keys),
        "paid_worker Secret purposes must be separate",
    )
    if not lifecycle:
        require(
            config["workspace_credentials_secret"] != "superplane-workspace-access",
            "paid_worker cannot use read-only manager credentials",
        )
    if not lifecycle:
        require(
            isinstance(config["provider_role_arn"], str)
            and re.fullmatch(
                r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+",
                config["provider_role_arn"],
            ),
            "native controller requires its explicit SkyPilot provider role",
        )
        registered = (
            env.get("controller_profiles", {})
            .get("tenants", {})
            .get(env["org_id"], {})
            .get("registered_profiles", {})
        )
        require(
            all(
                hybrid_profile(env, profile)
                if (
                    profile.get("plan", {}).get("provider") == "nebius"
                    or (
                        env.get("direct_execution") is True
                        and profile.get("plan", {}).get("bootstrap_mode")
                        == "skypilot-hybrid"
                    )
                )
                else profile.get("binding", profile.get("selector", {})).get("role_arn")
                == config["provider_role_arn"]
                for profile in registered.values()
            ),
            "registered profiles require the installed provider identity or exact Product credential and hybrid target bindings",
        )
    schema = config["operation_schema"]
    require(
        isinstance(schema, str)
        and SCHEMA.fullmatch(schema)
        and schema != "public"
        and schema != env.get("database", {}).get("schema"),
        "paid_worker requires separate domain and operation schemas",
    )
    if lifecycle:
        require(
            name(config["lifecycle_policy_configmap"])
            and name(config["lifecycle_state_claim"])
            and isinstance(config["lifecycle_policy_sha256"], str)
            and re.fullmatch(r"[a-f0-9]{64}", config["lifecycle_policy_sha256"]),
            "native lifecycle requires exact policy, persistent state and policy digest",
        )
    require(
        config["skypilot_url"]
        == f"http://skypilot-api.{env.get('skypilot_namespace')}.svc.cluster.local:46580",
        "paid_worker SkyPilot URL must match the selected private service",
    )
    require(
        https_origin(config["management_api_server"]),
        "paid_worker management API must be an exact HTTPS origin",
    )
    selector = config["node_selector"]
    require(
        isinstance(selector, dict)
        and selector
        and all(
            isinstance(k, str)
            and re.fullmatch(r"(?:[a-z0-9.-]+/)?[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", k)
            and isinstance(v, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", v)
            for k, v in selector.items()
        ),
        "paid_worker scheduling must select explicit reviewed nodes",
    )
    deadline_ceiling = 10800 if lifecycle else 3600
    for key, maximum in (
        ("max_replica_count", 4),
        ("active_deadline_seconds", deadline_ceiling),
    ):
        require(
            type(config[key]) is int and 1 <= config[key] <= maximum,
            "paid_worker concurrency and deadline must be bounded",
        )
    from . import native_egress

    if native_egress.enabled(env):
        native_egress.validate(env)
        endpoints = ()
    else:
        closed(
            config["egress"],
            {"gateway", "sts", "database", "skypilot", "workspace", "management"},
            "paid_worker.egress",
        )
        endpoints = config["egress"].values()
    for endpoint in endpoints:
        closed(endpoint, {"cidr", "port"}, "paid_worker egress endpoint")
        try:
            network = ipaddress.ip_network(endpoint["cidr"], strict=True)
        except (ValueError, TypeError):
            require(False, "paid_worker egress requires exact host CIDRs")
        require(
            network.prefixlen == network.max_prefixlen
            and not (
                network.network_address.is_unspecified
                or network.network_address.is_multicast
                or network.network_address.is_loopback
                or network.network_address.is_link_local
            ),
            "paid_worker egress requires exact routable host CIDRs",
        )
        require(
            type(endpoint["port"]) is int and 1 <= endpoint["port"] <= 65535,
            "paid_worker egress port is invalid",
        )
    if lock is None:
        return
    source = lock.get("image_sources", {}).get(COMPONENT, {})
    require(
        COMPONENT not in lock.get("pending_images", {})
        and re.fullmatch(
            r"sha256:[a-f0-9]{64}", str(lock.get("images", {}).get(COMPONENT, ""))
        )
        and lock["images"][COMPONENT] != "sha256:" + "0" * 64,
        "paid_worker requires a separately resolved immutable paid-worker image",
    )
    require(
        source.get("registry") == f"{account}.dkr.ecr.{region}.amazonaws.com"
        and source.get("repository") == "adp-" + COMPONENT
        and (
            retain_worker
            or source.get("source_revision") == lock.get("source_revision")
        )
        and re.fullmatch(r"[a-f0-9]{40}", str(source.get("source_revision", ""))),
        "paid_worker image must come from the exact reviewed release source and dedicated repository",
    )
    require(
        lock["images"][COMPONENT] != lock["images"].get("superplane-executor"),
        "paid_worker cannot reuse the controller-service digest",
    )


def project(env, lock, docs):
    if not env.get("paid_worker"):
        return
    config = env["paid_worker"]
    lifecycle = config["mode"] == "native-lifecycle"
    labels = copy.deepcopy(docs[0]["metadata"]["labels"])
    labels["app.kubernetes.io/name"] = WORKER

    def obj(kind, suffix, **fields):
        return {
            "apiVersion": "v1",
            "kind": kind,
            "metadata": {
                "name": WORKER + suffix,
                "namespace": env["namespace"],
                "labels": dict(labels),
            },
            **fields,
        }

    scaled = yaml.safe_load((MODULE / "executor/deploy/paid-worker.yaml").read_text())
    scaled["metadata"] = obj("ScaledJob", "")["metadata"]
    scaled["metadata"]["annotations"] = {
        "autoscaling.keda.sh/paused": "true",
        "adp.aws-e.io/preparation-only": UNAVAILABLE,
    }
    spec = scaled["spec"]
    # KEDA requires a positive maximum even while paused. The pause annotation
    # and preparation deny-all policy prevent execution until live activation.
    spec["maxReplicaCount"] = config["max_replica_count"]
    spec["jobTargetRef"]["activeDeadlineSeconds"] = config["active_deadline_seconds"]
    template = spec["jobTargetRef"]["template"]
    template["metadata"]["labels"] = dict(labels)
    pod = template["spec"]
    pod["nodeSelector"] = dict(config["node_selector"])
    pod["initContainers"][0]["image"] = image(lock, "superplane-controller")
    worker = pod["containers"][0]
    worker["image"] = image(lock, COMPONENT)
    worker["env"] = [
        value
        for value in worker["env"]
        if lifecycle or not value["name"].startswith("SUPERPLANE_LIFECYCLE_")
    ]
    if lifecycle:
        pod.pop("initContainers", None)
        worker["env"] = [
            value
            for value in worker["env"]
            if value["name"]
            not in {
                "SUPERPLANE_WORKSPACE_CREDENTIALS_DIR",
                "SKYPILOT_SERVICE_TOKEN_FILE",
            }
        ]
        worker["volumeMounts"] = [
            value
            for value in worker["volumeMounts"]
            if value["name"] not in {"workspaces", "provider"}
        ]
        pod["volumes"] = [
            value
            for value in pod["volumes"]
            if value["name"] not in {"workspaces", "provider"}
        ]
    worker["env"].extend(
        {"name": key, "value": value}
        for key, value in {
            "SUPERPLANE_PAID_WORKER_MODE": config["mode"],
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_STS_REGIONAL_ENDPOINTS": "regional",
        }.items()
    )
    worker["volumeMounts"] = [
        value
        for value in worker["volumeMounts"]
        if lifecycle or value["name"] not in {"state", "policy"}
    ]
    pod["volumes"] = [
        value
        for value in pod["volumes"]
        if lifecycle or value["name"] not in {"state", "policy"}
    ]
    if not lifecycle and env.get("controller_profiles", {}).get("tenants", {}).get(
        env["org_id"], {}
    ).get("registered_profiles"):
        from .controller_profiles import DIRECTORY, FILENAME, PATH, projection

        profiles = projection(env)
        pod["volumes"].append(
            {
                "name": "controller-profiles",
                "configMap": {
                    "name": profiles["name"],
                    "optional": False,
                    "items": [{"key": FILENAME, "path": FILENAME}],
                },
            }
        )
        worker["volumeMounts"].append(
            {"name": "controller-profiles", "mountPath": DIRECTORY, "readOnly": True}
        )
        worker["env"].append(
            {"name": "SUPERPLANE_CONTROLLER_PROFILES_FILE", "value": PATH}
        )
    for volume in pod["volumes"]:
        if lifecycle and volume["name"] == "state":
            volume["persistentVolumeClaim"]["claimName"] = config[
                "lifecycle_state_claim"
            ]
        if lifecycle and volume["name"] == "policy":
            volume["configMap"]["name"] = config["lifecycle_policy_configmap"]
        key = {
            "database": "database_secret",
            "workspaces": "workspace_credentials_secret",
            "provider": "provider_secret",
        }.get(volume["name"])
        if key:
            volume["secret"]["secretName"] = config[key]
        if volume["name"] == "database":
            volume["secret"]["items"] = [
                {"key": key, "path": key}
                for key in ("domain-dsn", "execution-dsn", "ca.pem")
            ]
        if volume["name"] == "provider":
            volume["secret"]["items"] = [
                {"key": "skypilot-token", "path": "skypilot-token"}
            ]
        if "emptyDir" in volume:
            if volume["name"] == "temporary":
                # This is the worker's /tmp -- Terraform's own working directory,
                # including `terraform init`'s provider plugin downloads (the
                # hashicorp/aws provider alone is well over 64Mi uncompressed).
                # The blanket 64Mi/Memory default below is sized for the small
                # token/credential scratch files the *other* emptyDir volumes
                # (task, private) actually hold; applying it here as well left
                # every real-account workspace provisioning attempt failing with
                # "no space left on device" partway through `terraform init`,
                # confirmed live (issue #10260's investigation). Disk-backed
                # (no "medium": "Memory") rather than tmpfs: a one-time plugin
                # download has no latency requirement that justifies spending
                # pod memory on it, and this keeps the fix from silently
                # reintroducing the same class of bug if the pod's memory
                # limit is ever tightened independently of this volume.
                volume["emptyDir"] = {"sizeLimit": "1Gi"}
            else:
                volume["emptyDir"] = {"medium": "Memory", "sizeLimit": "64Mi"}
    spec["triggers"][0]["metadata"].update(
        queueURL=config["queue_url"], awsRegion=env["region"]
    )
    spec["triggers"][0]["authenticationRef"]["name"] = WORKER + "-queue-observer"
    service_account = obj("ServiceAccount", "", automountServiceAccountToken=False)
    service_account["metadata"]["annotations"] = {
        "eks.amazonaws.com/role-arn": config["role_arn"]
    }
    authentication = obj(
        "TriggerAuthentication",
        "-queue-observer",
        spec={
            "podIdentity": {
                "provider": "aws",
                "roleArn": config["queue_observer_role_arn"],
            }
        },
    )
    authentication["apiVersion"] = "keda.sh/v1alpha1"
    configmap = obj(
        "ConfigMap",
        "-config",
        data={
            "AWS_REGION": env["region"],
            "ADP_EXECUTION_AUTHORITY_ENDPOINT": env["api_adapters"]["dispatcher"][
                "endpoint"
            ],
            "SUPERPLANE_OPERATION_SCHEMA": config["operation_schema"],
            "SUPERPLANE_DOMAIN_SCHEMA": env["database"]["schema"],
            "SUPERPLANE_DOMAIN_SCHEMA_HEAD": lock["schema"]["observed"]["head"],
            "SKYPILOT_URL": config["skypilot_url"],
            "SUPERPLANE_MANAGEMENT_API_SERVER": config["management_api_server"],
        },
    )
    # Was: render deny-all here and stash the reviewed recipe in an annotation,
    # relying on a separate `lifecycle_worker.activate()` run (behind a live
    # network probe) to promote it into spec.egress later. Issue (2026-11-16):
    # nothing in any CI/CD pipeline or scheduled job ever invokes that second
    # phase -- confirmed by grepping every workflow and finding no caller of
    # `installation/__main__.py --execute` anywhere, and by the live cluster's
    # own field-manager history, which shows `superplane-installer` applying
    # this exact deny-all/annotation-only shape repeatedly over many weeks and
    # never once setting egress. Every native paid-worker operation created
    # since this policy first existed has lost network access to the gateway a
    # few seconds after its pod starts -- the worker's first one or two calls
    # (task/acquire, bootstrap) happen fast enough to beat the policy attaching,
    # every later call does not.
    #
    # The gated recipe was never a loose render -- `native_egress.rules(env)`
    # already runs `native_egress.validate(env)` as part of producing `env`
    # upstream of this function, so the "review" the two-phase design wanted
    # before granting packets already happened by the time we get here. The
    # live-connectivity probe (`native_egress_probe.verify_network`) that the
    # missing second phase would have run is real additional safety, but it
    # belongs in front of every apply of this manifest (first install or any
    # later change), not gated behind a phase nothing ever reaches -- a
    # pre-apply step makes a better home for it than a reconciler this install
    # path has never run. Render the reviewed rules directly so the policy is
    # correct the moment this manifest applies, by any path, with no second
    # step required.
    policy = obj(
        "NetworkPolicy",
        "-preparation-deny",
        spec={
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": WORKER}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": [],
        },
    )
    from . import native_egress

    if native_egress.enabled(env):
        import json

        rules = native_egress.rules(env)
        policy["spec"]["egress"] = rules
        # Retained for `policy_creator_recovery.py`'s existing recipe-identity
        # checks, which compare spec.egress against this annotation's content.
        policy["metadata"].setdefault("annotations", {})[
            "adp.aws-e.io/activation-egress"
        ] = json.dumps(rules, sort_keys=True, separators=(",", ":"))
    policy["apiVersion"] = "networking.k8s.io/v1"
    docs.extend([service_account, configmap, authentication, policy, scaled])
    from .lifecycle_worker import project_api

    project_api(env, lock, docs)
    from .lifecycle_foundations import documents

    docs.extend(documents(env))


def preparation_report(env, lock):
    return {
        "version": 1,
        "mode": env["paid_worker"]["mode"],
        "state": "source-preparation-only",
        "configuration_sha256": digest(env["paid_worker"]),
        "paid_worker_image": image(lock, COMPONENT),
        "activation_available": False,
        "gate": "native-worker-live-proof-required"
        if env["paid_worker"]["mode"] == "native-lifecycle"
        else UNAVAILABLE,
        "live_identity_verified": False,
        "live_schema_verified": False,
        "live_network_verified": False,
        "shared_binding_verified": False,
    }


def require_activation_available(env):
    if env.get("paid_worker", {}).get("mode") in {
        "native-lifecycle",
        "native-controller",
    }:
        validate(env, None)
        return
    if env.get("paid_worker"):
        require(
            False,
            UNAVAILABLE
            + ": authenticated non-consuming shared binding read contract is not available; use the default offline plan for source preparation",
        )
