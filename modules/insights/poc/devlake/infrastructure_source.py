"""Measure selected IAM, publication, lineage and artifact-cleanup sources."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import finalize
import finalize_artifacts
import finalizer_execution
import cell_registry
import collection_result_source
import disabled_mode_source
import migration_receipt
import mode
import optional_resource_cleanup
import optional_workload_cleanup
import shared_state_source
import workload_source
import publish
import s09_publisher_reader
import s09_registry_image
import source_reader
import verify_campaign
from provider_profile_source import private_json

DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def selected_role(account, role, label, broker=publish.broker):
    if (not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account) or
            not isinstance(role, str) or not migration_receipt.ROLE.fullmatch(role) or
            not isinstance(label, str) or not label):
        raise ValueError("selected source account and role are required")
    identity = json.loads(broker(label, "aws", "sts", "get-caller-identity", "--output", "json"))
    if (not isinstance(identity, dict) or identity.get("Account") != account or
            not isinstance(identity.get("Arn"), str) or
            not identity["Arn"].startswith(f"arn:aws:sts::{account}:assumed-role/{role}/")):
        raise ValueError("selected source account or exact role differs")


def iam_policy(config, aws=finalize.aws):
    required = ("account", "role", "label", "region", "worker_role", "resource_id",
                "writer_username", "forbidden_username")
    if not isinstance(config, dict) or any(not config.get(field) for field in required):
        raise ValueError("selected IAM scope and denial probe are required")
    selected_role(config["account"], config["role"], config["label"])
    account, region, resource = (config[field] for field in ("account", "region", "resource_id"))
    if (not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region) or
            not migration_receipt.RESOURCE_ID.fullmatch(resource) or
            any(not migration_receipt.ROLE.fullmatch(config[field]) for field in
                ("worker_role", "writer_username", "forbidden_username")) or
            config["writer_username"] == config["forbidden_username"]):
        raise ValueError("IAM probe resources differ from selected worker and database")
    resources = [f"arn:aws:rds-db:{region}:{account}:dbuser:{resource}/{config[field]}"
                 for field in ("writer_username", "forbidden_username")]
    response = aws(config["label"], "iam", "simulate-principal-policy", "--policy-source-arn",
                   f"arn:aws:iam::{account}:role/{config['worker_role']}",
                   "--action-names", "rds-db:connect", "--resource-arns", *resources)
    results = response.get("EvaluationResults")
    if (not isinstance(results, list) or len(results) != 2 or response.get("IsTruncated") or
            any(not isinstance(row, dict) or row.get("EvalActionName") != "rds-db:connect"
                for row in results)):
        raise ValueError("IAM policy simulation did not deny the unselected database user")
    decisions = {row.get("EvalResourceName"): row.get("EvalDecision") for row in results}
    if (set(decisions) != set(resources) or decisions[resources[0]] != "allowed" or
            decisions[resources[1]] not in ("implicitDeny", "explicitDeny")):
        raise ValueError("IAM policy simulation did not deny the unselected database user")
    return {"scope": "policy-simulation-only", "selected_role_verified": True,
            "denied_resource_sha256": hashlib.sha256(resources[1].encode()).hexdigest()}


def s3_document(source, key, version, limit, broker=publish.broker):
    if (not isinstance(key, str) or not key or not isinstance(version, str) or
            not version or version in ("null", "latest")):
        raise ValueError("lineage requires exact S3 object keys and version IDs")
    label, region, bucket = (source[field] for field in ("label", "region", "bucket"))
    base = ("aws", "s3api")
    metadata = json.loads(broker(label, *base, "head-object", "--region", region,
                                 "--bucket", bucket, "--key", key, "--version-id", version, "--output", "json"))
    if metadata.get("VersionId") != version or not 0 < metadata.get("ContentLength", 0) <= limit:
        raise ValueError("lineage object version or size differs")
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "observation.json"
        receipt = json.loads(broker(label, *base, "get-object", "--region", region,
                                    "--bucket", bucket, "--key", key, "--version-id", version,
                                    str(destination), "--output", "json"))
        if receipt.get("VersionId") != version or destination.stat().st_size != metadata["ContentLength"]:
            raise ValueError("lineage object was not read from selected version")
        raw = destination.read_bytes()
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("lineage object is invalid JSON") from error
    if not isinstance(document, dict):
        raise ValueError("lineage object is not a document")
    return document, hashlib.sha256(raw).hexdigest()


def lineage(config, read=s3_document, *, include_documents=False):
    required = ("account", "role", "label", "region", "bucket", "tenant_id", "project_id",
                "dataset_version", "pointer_version", "snapshot_version", "policy_version", "quality_version")
    if not isinstance(config, dict) or any(not config.get(field) for field in required):
        raise ValueError("versioned lineage source and selected role are required")
    from modules.insights import results
    try:
        for field in ("tenant_id", "project_id", "dataset_version"):
            results._identifier(config[field])
    except results.ReadError as error:
        raise ValueError("selected lineage identifiers are invalid") from error
    selected_role(config["account"], config["role"], config["label"])
    prefix = f"results/v1/{config['tenant_id']}/{config['project_id']}/"
    pointer, _ = read(config, prefix + "published.json", config["pointer_version"], 4096)
    version = config["dataset_version"]
    if (pointer.get("schema_version") != "results-publication/1.0" or
            pointer.get("dataset_version") != version or
            any(not isinstance(pointer.get(field), str) or not DIGEST.fullmatch(pointer[field])
                for field in ("snapshot_sha256", "policy_sha256", "quality_sha256"))):
        raise ValueError("published lineage pointer differs from selected dataset")
    objects = {}
    for kind in ("snapshot", "policy", "quality"):
        if not config.get(kind + "_version"):
            raise ValueError("pinned lineage object version is missing")
        digest = pointer[kind + "_sha256"]
        plural = {"snapshot": "snapshots", "policy": "policies", "quality": "quality"}[kind]
        document, observed_digest = read(config, prefix + f"datasets/{version}/{plural}/{digest}.json",
                                         config[kind + "_version"], 1024 * 1024)
        if observed_digest != digest:
            raise ValueError("pinned lineage object digest differs")
        objects[kind] = document
    snapshot, policy, quality = (objects[name] for name in ("snapshot", "policy", "quality"))
    try:
        dependencies = results.policy_dependencies(policy, config["tenant_id"], config["project_id"])
    except results.ReadError as error:
        raise ValueError("published lineage policy is invalid") from error
    required_policies = {item["ref"] for envelope in policy["envelopes"]
                         for item in envelope["required_policies"]}
    try:
        snapshot_digest = results.snapshot_digest(snapshot)
    except results.ReadError as error:
        raise ValueError("published lineage snapshot is invalid") from error
    if (snapshot.get("status") != "complete" or snapshot.get("dataset_version") != version or
            quality.get("dataset_version") != version or quality.get("coverage") != "complete" or
            quality.get("cost_basis") != "actual_charge" or
            not {quality.get("source_scope"), quality.get("evidence_scope")} <= required_policies or
            policy.get("snapshot_sha256") != snapshot_digest or
            not set(results.snapshot_references(snapshot)) <= dependencies):
        raise ValueError("published lineage does not include qualified source dependencies")
    if include_documents:
        return {"pointer": pointer, "snapshot": snapshot, "policy": policy, "quality": quality}
    return {"pointer_version_sha256": hashlib.sha256(config["pointer_version"].encode()).hexdigest(),
            "snapshot_sha256": pointer["snapshot_sha256"], "policy_sha256": pointer["policy_sha256"],
            "quality_sha256": pointer["quality_sha256"], "dependency_count": len(dependencies)}


def finalized_cleanup(revision, read=finalize.get_registered, inspect=finalize_artifacts.inspect_image, optional=None,
                      execution_request=None, tool_inspect=None, tool_readers=None, tool_read=None):
    scope, _, record = read("finalizer", allow_expired=True)
    if (record.get("finalizer_revision") != revision or
            not record.get("finalization_requested") or not record.get("finalization_complete")):
        raise ValueError("terminal cleanup is incomplete or optional resources lack a qualified finalizer")
    optional_receipts = None
    if (record.get("optional_resources") or record.get("shared_state_baseline_sha256") or
            record.get("retained_reads_baseline_sha256") or record.get("disabled_mode_baseline_sha256") or optional is not None):
        if not isinstance(optional, dict) or set(optional) != {"campaign_store", "campaign_sources"}:
            raise ValueError("optional resources lack independent private cleanup readback")
        import checkpoint_store
        import optional_resource_cleanup
        sources = private_json(optional["campaign_sources"])
        store = checkpoint_store.Store(optional["campaign_store"])
        if record.get("shared_state_baseline_sha256") and "shared_state" not in sources:
            raise ValueError("shared state observation differs from protected cleanup binding")
        if record.get("retained_reads_baseline_sha256") and "retained_reads" not in sources:
            raise ValueError("retained read observation differs from protected cleanup binding")
        if record.get("disabled_mode_baseline_sha256") and "disabled_mode" not in sources:
            raise ValueError("disabled-mode observation differs from protected cleanup binding")
        if record.get("optional_resources"):
            optional_receipts = optional_resource_cleanup.observe_receipts(sources, store, scope, record)
    states = {}
    for component, artifact in record["artifacts"].items():
        observed = inspect(scope, component, artifact)
        if (artifact["state"] == "cleaned" and observed is None and
                artifact.get("receipt", {}).get("outcome") == "absent"):
            states[component] = "absent"
        elif (artifact["state"] == "held" and observed == artifact["digest"] and
              artifact.get("receipt", {}).get("outcome") == "retained"):
            states[component] = "held"
        else:
            raise ValueError("registered artifact cleanup differs from independent ECR readback")
    result = {"scope": "registered-artifacts-only", "states": states,
              "pilot_id": scope[0], "account_id": scope[2], "region": scope[3]}
    if record.get("tool_sources") is not None:
        import tool_sources
        intent = record["tool_sources"]
        observer = tool_inspect if tool_inspect is not None else tool_sources.Kubernetes(intent).inspect
        result["tool_sources"] = tool_sources.observe_finalized(
            intent, record, observer, readers=tool_readers, read=tool_read)
    if "foreign_registry_baseline" in record:
        import registry_preservation_source
        result[registry_preservation_source.MEASUREMENT] = registry_preservation_source.observe(
            scope, record, datetime.now(timezone.utc), finalize_artifacts.registry_inventory)
        result["untagged_digests"] = registry_preservation_source.untagged_digests(
            scope, record, finalize_artifacts.untagged_inventory)
    recovery = finalize_artifacts.deletion_recovery(scope, record)
    if recovery is not None:
        result["artifact_deletion_recovery"] = recovery
    execution = finalizer_execution.observe(record, request=execution_request)
    if execution is not None:
        result["finalizer_execution"] = execution
    if optional is not None and "shared_state" in sources:
        import shared_state_source
        result["shared_state"] = shared_state_source.observe(sources, store, record)
    if optional is not None and "retained_reads" in sources:
        import retained_read_source
        result["retained_reads"] = retained_read_source.observe(sources, store, record)
    if optional is not None and "disabled_mode" in sources:
        import disabled_mode_source
        result["disabled_mode"] = disabled_mode_source.observe(sources, store, record)
    if optional_receipts is not None:
        result["optional_owned_resources"] = {"scope": "independent-owned-resource-absence",
                                               "receipts_sha256": hashlib.sha256(
                                                   json.dumps(optional_receipts, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                                               "count": len(optional_receipts)}
        if any(receipt["outcome"] == "retained" for receipt in optional_receipts):
            result["optional_owned_resources"].update(scope="independent-owned-resource-disposition",
                                                      remaining_cost="shared database cost unverified")
        if any("removal_history" in receipt for receipt in optional_receipts):
            result["optional_removal_recovery"] = {"scope": "independent-optional-removal-history", "histories": {
                receipt["intent_sha256"]: receipt.get("removal_history") for receipt in optional_receipts}}
            result["optional_removal_execution"] = optional_resource_cleanup.observe_execution(
                store, record, optional_receipts, request=execution_request)
    result["owned_inventory"] = {
        "scope": "independently-read-owned-inventory",
        "artifacts": {component: {"repository_uri": artifact["repository_uri"],
                                  "tag": artifact["tag"], "digest": artifact["digest"],
                                  "state": states[component]}
                      for component, artifact in record["artifacts"].items()},
        "optional_resources": optional_receipts or [],
        "tool_resources": result.get("tool_sources", {}).get("owned", []),
    }
    return result


def publication_preflight_readback(config, revision, publisher_sources, broker):
    preflights = {name: source.get("preflight") for name, source in publisher_sources.items()}
    if not any(preflights.values()) and not any(source.get("post_readback") for source in publisher_sources.values()):
        return None
    if (set(preflights) != {"api", "worker"} or any(not isinstance(value, dict) for value in preflights.values()) or
            not isinstance(config.get("ledger_table"), str) or not finalize.TABLE.fullmatch(config["ledger_table"]) or
            not isinstance(config.get("finalizer_role"), str) or
            not migration_receipt.ROLE.fullmatch(config["finalizer_role"]) or
            config["finalizer_role"] in (config["publisher_role"], config["role"])):
        raise ValueError("publication finalizer and protected ledger selection are required")
    pilot = "devlake-" + revision
    account, region, label, table = (config[field] for field in ("account", "region", "label", "ledger_table"))

    def read(selected, *arguments):
        return json.loads(broker(selected, "aws", *arguments, "--output", "json"))

    finalize.protected_table(table, account, region, label, read=read)
    previous, record = finalize.load(pilot, table, region, label, read=read)
    digest = hashlib.sha256(previous.encode()).hexdigest()
    scope = (pilot, table, account, region, config["finalizer_role"], config["publisher_role"], label)
    components = {}
    for component, proof in preflights.items():
        receipt = config["receipts"][component]
        post_readback = publisher_sources[component].get("post_readback")
        if not isinstance(post_readback, dict):
            raise ValueError("publication post-readback finalizer check is missing")
        try:
            checked_at = finalize.timestamp(proof["checked_at"])
            rechecked_at = finalize.timestamp(post_readback["checked_at"])
        except (KeyError, AttributeError, ValueError, TypeError) as error:
            raise ValueError("publication preflight timestamp is invalid") from error
        if (proof.get("pilot_id") != pilot or proof.get("ledger_table") != table or
                proof.get("ledger_sha256") != digest or
                any(post_readback.get(field) != proof.get(field) for field in
                    ("pilot_id", "ledger_table", "ledger_sha256", "operator")) or
                not checked_at <= rechecked_at <= datetime.now(timezone.utc)):
            raise ValueError("publication preflight differs from independently read ledger")
        for instant in (checked_at, rechecked_at):
            finalize.validate(record, pilot, account, region, instant)
            finalize.publication_preflight(record, scope, receipt["repository_uri"], receipt["image_digest"],
                                           component, instant, proof.get("operator"))
        components[component] = {"checked_at": proof["checked_at"],
                                 "post_checked_at": post_readback["checked_at"],
                                 "image_digest": receipt["image_digest"],
                                 "artifact_id": publisher_sources[component]["artifact_id"]}
    return {"scope": "independent-ledger-prepublication", "pilot_id": pilot, "ledger_sha256": digest,
            "components": components}


def publication_registry(config, revision, broker=publish.broker, publisher_read=s09_publisher_reader.read):
    """Corroborate protected publisher receipts with independent ECR and ledger reads."""
    if (
        not isinstance(config, dict)
        or not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
        or any(
            not isinstance(config.get(field), str) or not config[field]
            for field in ("account", "region", "role", "publisher_role", "label")
        )
        or config["role"] == config["publisher_role"]
        or not migration_receipt.ROLE.fullmatch(config["publisher_role"])
        or not isinstance(config.get("receipts"), dict)
        or set(config["receipts"]) != {"api", "worker"}
    ):
        raise ValueError(
            "independent publication observer and two receipts are required"
        )
    account, region, label = (config[field] for field in ("account", "region", "label"))
    schema_digest = hashlib.sha256(publish.SCHEMA.read_bytes()).hexdigest()
    for component, receipt in config["receipts"].items():
        if (
            not isinstance(receipt, dict)
            or set(receipt)
            != {
                "component",
                "revision",
                "image_digest",
                "repository_uri",
                "schema_sha256",
                "sbom_sha256",
            }
            or receipt["component"] != component
            or receipt["revision"] != revision
            or receipt["schema_sha256"] != schema_digest
            or not isinstance(receipt["image_digest"], str)
            or not publish.DIGEST.fullmatch(receipt["image_digest"])
            or not isinstance(receipt["sbom_sha256"], str)
            or not DIGEST.fullmatch(receipt["sbom_sha256"])
        ):
            raise ValueError("publication receipt differs from checked source")
        publish.verify_target(
            receipt["repository_uri"], account, region, "devlake-poc/" + component
        )
    artifacts = config.get("publisher_artifacts")
    if artifacts is not None and (
        not isinstance(artifacts, dict)
        or set(artifacts) != {"api", "worker"}
        or any(
            not isinstance(binding, dict)
            or set(binding) != {"artifact_id", "sha256"}
            or not isinstance(binding["artifact_id"], str)
            or not binding["artifact_id"].isdecimal()
            or binding["artifact_id"] == "0"
            or not isinstance(binding["sha256"], str)
            or not DIGEST.fullmatch(binding["sha256"])
            for binding in artifacts.values()
        )
    ):
        raise ValueError("publisher artifact bindings are incomplete")
    publisher_sources = {}
    if artifacts is not None:
        for component, binding in artifacts.items():
            published, source = publisher_read(
                binding["artifact_id"], binding["sha256"], revision, component
            )
            if published != config["receipts"][component]:
                raise ValueError("protected publisher receipt differs from selected registry image")
            publisher_sources[component] = source
    selected_role(account, config["role"], label, broker=broker)
    preflight = (publication_preflight_readback(config, revision, publisher_sources, broker)
                 if publisher_sources else None)
    images = {}
    for component, receipt in config["receipts"].items():
        repository = "devlake-poc/" + component
        catalog = json.loads(
            broker(
                label,
                "aws",
                "ecr",
                "describe-repositories",
                "--region",
                region,
                "--repository-names",
                repository,
                "--output",
                "json",
            )
        )
        repositories = catalog.get("repositories") if isinstance(catalog, dict) else None
        if (
            not isinstance(repositories, list)
            or len(repositories) != 1
            or not isinstance(repositories[0], dict)
            or repositories[0].get("registryId") != account
            or repositories[0].get("repositoryUri") != receipt["repository_uri"]
            or repositories[0].get("imageTagMutability") != "IMMUTABLE"
        ):
            raise ValueError("publication registry is missing or mutable")
        tag = revision + "-" + component
        result = json.loads(
            broker(
                label,
                "aws",
                "ecr",
                "batch-get-image",
                "--region",
                region,
                "--repository-name",
                repository,
                "--image-ids",
                "imageTag=" + tag,
                "--output",
                "json",
            )
        )
        matches = result.get("images") if isinstance(result, dict) else None
        if (not isinstance(result, dict) or result.get("failures") != [] or
                not isinstance(matches, list) or len(matches) != 1):
            raise ValueError("publication registry has no single matching image")
        image = matches[0]
        raw = image.get("imageManifest") if isinstance(image, dict) else None
        if (
            not isinstance(raw, str)
            or not 0 < len(raw) <= 1024 * 1024
            or image.get("registryId") != account
            or image.get("repositoryName") != repository
            or image.get("imageId")
            != {"imageTag": tag, "imageDigest": receipt["image_digest"]}
            or hashlib.sha256(raw.encode()).hexdigest() != receipt["image_digest"][7:]
        ):
            raise ValueError(
                "publication registry manifest differs from checked digest"
            )
        manifest = json.loads(raw)
        if (
            not isinstance(manifest, dict)
            or manifest.get("schemaVersion") != 2
            or manifest.get("mediaType") != "application/vnd.oci.image.manifest.v1+json"
            or not isinstance(manifest.get("config"), dict)
            or manifest["config"].get("mediaType") != "application/vnd.oci.image.config.v1+json"
            or type(manifest["config"].get("size")) is not int
            or manifest["config"]["size"] <= 0
            or not isinstance(manifest["config"].get("digest"), str)
            or not publish.DIGEST.fullmatch(manifest["config"]["digest"])
            or not isinstance(manifest.get("layers"), list)
            or len(manifest["layers"]) < 2
            or any(
                not isinstance(layer, dict)
                or layer.get("mediaType") != "application/vnd.oci.image.layer.v1.tar+gzip"
                or type(layer.get("size")) is not int
                or layer["size"] <= 0
                or not isinstance(layer.get("digest"), str)
                or not publish.DIGEST.fullmatch(layer["digest"])
                for layer in manifest["layers"]
            )
        ):
            raise ValueError("publication registry OCI manifest is incomplete")
        images[component] = {
            "image_digest": receipt["image_digest"],
            "manifest_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "schema_sha256": schema_digest,
        }
        if config.get("inspect_content") is True:
            images[component]["content"] = s09_registry_image.inspect(
                raw, manifest, receipt, revision, label, region, component, broker=broker
            )
    result = {"scope": "independent-ecr-oci-content-inspection"
              if config.get("inspect_content") is True else "independent-ecr-manifest-only",
              "images": images}
    if artifacts is not None:
        result["publisher_sources"] = publisher_sources
    if preflight is not None:
        result["preflight"] = preflight
    return result


def publication_criterion(manifest, measurement):
    """Carry verified publication or incomplete observations into the pinned row."""
    pins = verify_campaign._pilot_pins(manifest)
    mapping = publish.ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
    raw = mapping.read_bytes()
    if (manifest.get("acceptance_mapping_sha256") != hashlib.sha256(raw).hexdigest() or
            pins["source_revision"] != measurement.get("source_revision")):
        raise ValueError("S09 publication source differs from accepted inventory")
    row = verify_campaign.required_pilot_criteria(json.loads(raw)).get("S09-AC-02")
    if (not isinstance(row, dict) or row.get("scenario_id") != "SCN-02" or
            row.get("scenario_reference") !=
            "modules/insights/tests/devlake_poc/test_s09.py::test_publication"):
        raise ValueError("S09 publication source differs from frozen criterion")
    observations = measurement.get("observations") if isinstance(measurement, dict) else None
    registry = observations.get("publication_registry") if isinstance(observations, dict) else None
    if (not isinstance(measurement, dict) or
            measurement.get("scope") != "live-source-measurement" or
            measurement.get("phase") != "publication" or
            not isinstance(registry, dict) or
            registry.get("scope") != "independent-ecr-oci-content-inspection" or
            not isinstance(registry.get("images"), dict) or
            set(registry["images"]) != {"api", "worker"} or
            not isinstance(registry.get("publisher_sources"), dict) or
            set(registry["publisher_sources"]) != {"api", "worker"}):
        raise ValueError("S09 publication image contents or publisher sources are missing")
    qualified = registry.get("preflight", {}).get("scope") == "independent-ledger-prepublication" if isinstance(
        registry.get("preflight"), dict) else False
    return {**pins, "criterion_id": "S09-AC-02", "scenario_id": "SCN-02",
            "observer": "independent-publication-source",
            "evidence_ref": row["scenario_reference"], "outcome": "pass" if qualified else "not-run",
            "observations": {"publication_measurement": measurement}}


def cleanup_criterion(manifest, measurement):
    import shared_state_source

    pins = verify_campaign._pilot_pins(manifest)
    mapping = publish.ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
    raw = mapping.read_bytes()
    if (manifest.get("acceptance_mapping_sha256") != hashlib.sha256(raw).hexdigest() or
            pins["source_revision"] != measurement.get("source_revision")):
        raise ValueError("S08 cleanup source differs from accepted inventory")
    row = verify_campaign.required_closure_criteria(json.loads(raw)).get("S08-AC-03")
    if (not isinstance(row, dict) or row.get("scenario_id") != "SCN-03" or
            row.get("scenario_reference") !=
            "modules/insights/tests/devlake_poc/test_s08.py::test_cleanup_resume"):
        raise ValueError("S08 cleanup source differs from frozen criterion")
    observations = measurement.get("observations") if isinstance(measurement, dict) else None
    cleanup = observations.get("cleanup") if isinstance(observations, dict) else None
    if (not isinstance(measurement, dict) or
            measurement.get("scope") != "live-source-measurement" or
            measurement.get("phase") != "finalized" or
            not isinstance(cleanup, dict) or
            cleanup.get("scope") != "registered-artifacts-only" or
            not isinstance(cleanup.get("states"), dict) or not cleanup["states"] or
            any(state not in ("absent", "held") for state in cleanup["states"].values())):
        raise ValueError("S08 cleanup source lacks independent artifact readback")
    return {**pins, "criterion_id": "S08-AC-03", "scenario_id": "SCN-03",
            "observer": "independent-cleanup-source", "evidence_ref": row["scenario_reference"],
            "outcome": shared_state_source.cleanup_outcome(cleanup),
            "observations": {"cleanup_measurement": measurement}}


def tool_cleanup_criterion(manifest, measurement):
    pins = verify_campaign._pilot_pins(manifest)
    mapping = publish.ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
    raw = mapping.read_bytes()
    if (manifest.get("acceptance_mapping_sha256") != hashlib.sha256(raw).hexdigest() or
            pins["source_revision"] != measurement.get("source_revision")):
        raise ValueError("S14 cleanup source differs from accepted inventory")
    row = verify_campaign.required_closure_criteria(json.loads(raw))["S14-AC-04"]
    if (row.get("scenario_id") != "SCN-04" or row.get("scenario_reference") !=
            "modules/insights/tests/devlake_poc/test_s14_tool_sources.py"):
        raise ValueError("S14 tool cleanup source differs from frozen criterion")
    proof = measurement.get("observations", {}).get("cleanup", {}).get("tool_sources")
    if (measurement.get("scope") != "live-source-measurement" or
            measurement.get("phase") != "finalized" or proof is not None and (
                not isinstance(proof, dict) or
                proof.get("scope") != "independent-tool-owned-absence" or proof.get("status") != "absent" or
                not isinstance(proof.get("owned"), list) or not proof["owned"] or
                len(set(proof["owned"])) != len(proof["owned"]) or
                not isinstance(proof.get("unavailable_sources"), list) or
                not isinstance(proof.get("unverified_sources"), list))):
        raise ValueError("S14 cleanup lacks independent owned absence")
    return {**pins, "criterion_id": "S14-AC-04", "scenario_id": "SCN-04",
            "observer": "independent-tool-cleanup-source", "evidence_ref": row["scenario_reference"],
            "outcome": "not-run" if proof is None or proof["unverified_sources"] else "pass",
            "observations": {"cleanup_measurement": measurement}}


def s02_readback(config, revision, database, registry=cell_registry.read_cell, pod=workload_source.observe_pod):
    if (not isinstance(config, dict) or set(config) not in ({"cells", "workloads"},
                                                          {"cells", "workloads", "sql"}) or
            not isinstance(config["cells"], list) or len(config["cells"]) != 2 or
            not isinstance(config["workloads"], list) or len(config["workloads"]) != 2):
        raise ValueError("S02 requires two selected cells and admitted worker assignments")
    registrations = []
    for selected in config["cells"]:
        if (not isinstance(selected, dict) or
                any(selected.get(field) != database[field] for field in ("account", "region"))):
            raise ValueError("S02 registered cells differ from selected database authority")
        registrations.append(registry(selected))
    if (registrations[0]["tenant_id"] != registrations[1]["tenant_id"] or
            registrations[0]["project_id"] == registrations[1]["project_id"] or
            registrations[0]["cell_id"] == registrations[1]["cell_id"] or
            registrations[0]["consumer"] == registrations[1]["consumer"]):
        raise ValueError("S02 cell isolation selection is incomplete")
    pods = []
    for registered, selected, selection in zip(registrations, config["cells"], config["workloads"]):
        worker = selection.get("config") if isinstance(selection, dict) else None
        assignment = selection.get("assignment") if isinstance(selection, dict) else None
        job = worker.get("job") if isinstance(worker, dict) else None
        if (not isinstance(job, dict) or
                any(job.get(field) != registered[field] for field in ("tenant_id", "project_id")) or
                worker.get("cell_id") != registered["cell_id"] or
                worker.get("source_revision") != revision or
                worker.get("worker_role_arn") != selected["role_arn"] or
                not isinstance(assignment, dict) or assignment.get("source_revision") != revision):
            raise ValueError("S02 worker does not match registered cell identity")
        pods.append(pod(worker, assignment))
    if (any(not isinstance(measured, dict) or
            measured.get("scope") != "independent-collector-pod-readback" or
            measured.get("source_revision") != revision or
            measured.get("job_uid") != selection["assignment"].get("job_uid") or
            not isinstance(measured.get("pod_uid"), str) or
            not workload_source.UID.fullmatch(measured["pod_uid"])
            for measured, selection in zip(pods, config["workloads"])) or
            pods[0]["pod_uid"] == pods[1]["pod_uid"]):
        raise ValueError("S02 independent worker Pod observations are incomplete")
    result = {"scope": "independent-cell-and-worker-readback", "source_revision": revision,
              "cells": registrations, "pods": pods}
    if "sql" in config:
        result["sql"] = s02_sql_readback(config["sql"], registrations, config["cells"], database)
    return result


def s02_denied_connection(target, foreign_database, role_arn, label, broker=None, execute=None):
    broker = broker or publish.broker
    execute = execute or subprocess.run
    collection_result_source.database_selection(target)
    account = target["account"]
    role = role_arn.rsplit("/", 1)[-1] if isinstance(role_arn, str) else None
    if (not isinstance(label, str) or not label or
            not isinstance(foreign_database, str) or
            not migration_receipt.IDENTIFIER.fullmatch(foreign_database) or
            foreign_database == target["database"] or
            not isinstance(role_arn, str) or
            not re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@/-]+", role_arn) or
            role == target["role"]):
        raise ValueError("S02 denied-connection selection requires a distinct registered worker role")
    selected_role(account, role, label, broker)
    worker_connection = None
    for database_name in (target["database"], foreign_database):
        token = broker(label, "aws", "rds", "generate-db-auth-token", "--hostname", target["host"],
                       "--port", "5432", "--username", target["writer_username"], "--region", target["region"])
        if not isinstance(token, str) or not token:
            raise ValueError("S02 selected worker IAM token is unavailable")
        environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
        environment.update(PGPASSWORD=token, PGSSLMODE="verify-full", PGSSLROOTCERT=target["ca_path"],
                           PGOPTIONS="-c statement_timeout=15000 -c default_transaction_read_only=on")
        statement = ("SELECT json_build_object('database', current_database(), 'writer', current_user, "
                     "'backend_pid', pg_backend_pid(), 'backend_start', "
                     "(SELECT backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()), "
                     "'verified_tls', (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()))"
                     if database_name == target["database"] else "SELECT 1")
        command = ["psql", "-X", "-w", "-A", "-t", "-q", "--set=ON_ERROR_STOP=1",
                   "--set=VERBOSITY=verbose", "--host", target["host"], "--port", "5432",
                   "--username", target["writer_username"], "--dbname", database_name,
                   "--command", statement]
        try:
            result = execute(command, env=environment, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("S02 worker database connection probe is unavailable") from error
        if database_name == target["database"]:
            if (result.returncode != 0 or not isinstance(result.stdout, bytes) or
                    not 0 < len(result.stdout) <= 4096):
                raise ValueError("S02 worker own database connection did not succeed")
            try:
                worker_connection = json.loads(result.stdout)
            except (UnicodeError, ValueError) as error:
                raise ValueError("S02 worker connection readback is invalid") from error
            if (not isinstance(worker_connection, dict) or set(worker_connection) !=
                    {"database", "writer", "backend_pid", "backend_start", "verified_tls"} or
                    worker_connection["database"] != target["database"] or
                    worker_connection["writer"] != target["writer_username"] or
                    type(worker_connection["backend_pid"]) is not int or worker_connection["backend_pid"] <= 0 or
                    worker_connection["verified_tls"] is not True):
                raise ValueError("S02 worker own database connection lacks IAM/TLS readback")
            workload_source._instant(worker_connection["backend_start"])
        elif (result.returncode == 0 or not isinstance(result.stderr, bytes) or
              len(result.stderr) > 4096 or
              not re.search(rb"\b42501:\s+permission denied for database\b", result.stderr)):
            raise ValueError("S02 foreign database did not return a SQL permission denial")
    return {"scope": "worker-iam-foreign-database-connect-denied", "foreign_database": foreign_database,
            "worker_connection": worker_connection}


def s02_sql_readback(selections, registrations, cells, selected_database,
                     read=shared_state_source.read_state, probe=None):
    if not isinstance(selections, list) or len(selections) != 2:
        raise ValueError("S02 requires two independently selected cell SQL readers")
    if probe is None:
        probe = lambda database, query: collection_result_source._read_query(
            database, query, publish.broker, subprocess.run)
    names = []
    results = []
    for selection, registered, cell in zip(selections, registrations, cells):
        if (not isinstance(selection, dict) or set(selection) not in
                ({"cell_id", "database_ref", "state"},
                 {"cell_id", "database_ref", "state", "worker_connection_label"}) or
                selection["cell_id"] != registered["cell_id"] or
                selection["database_ref"] != registered["database_ref"] or
                not isinstance(selection["state"], dict)):
            raise ValueError("S02 SQL selection differs from registered cell")
        state = selection["state"]
        shared_state_source.selection(state)
        target = state["database"]
        if (any(target[field] != selected_database[field] for field in
                ("host", "resource_id", "account", "region", "ca_path")) or
                target["worker_role"] != cell["role_arn"].rsplit("/", 1)[-1] or
                target["database"] in names):
            raise ValueError("S02 SQL reader differs from selected cell and instance")
        names.append(target["database"])
        measured = read(state)
        shared_state_source.validate_state(state, measured, require_authorization=True,
                                           require_definitions=True, require_sequences=True,
                                           require_catalog=True, require_programs=True)
        results.append({"cell_id": registered["cell_id"], "database": target["database"],
                        "state_sha256": shared_state_source.digest(measured)})
    for selection, result, foreign in zip(selections, results, reversed(names)):
        target = selection["state"]["database"]
        observation = probe(target, "SELECT json_build_object('database', current_database(), "
                            "'reader', current_user, 'backend_pid', pg_backend_pid(), "
                            "'backend_start', (SELECT backend_start FROM pg_stat_activity "
                            "WHERE pid = pg_backend_pid()), 'verified_tls', "
                            "(SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()), "
                            "'own_connect', "
                            "has_database_privilege(current_database(), 'CONNECT'), "
                            "'foreign_connect', has_database_privilege('" + foreign + "', 'CONNECT'))")
        if (not isinstance(observation, dict) or set(observation) !=
                {"database", "reader", "backend_pid", "backend_start", "verified_tls",
                 "own_connect", "foreign_connect"} or
                observation["database"] != target["database"] or
                observation["reader"] != target["username"] or
                type(observation["backend_pid"]) is not int or observation["backend_pid"] <= 0 or
                not isinstance(observation["backend_start"], str) or
                not workload_source._instant(observation["backend_start"]) or
                observation["verified_tls"] is not True or
                observation["own_connect"] is not True or
                observation["foreign_connect"] is not False):
            raise ValueError("S02 independent cross-cell SQL CONNECT readback differs")
        result["cross_cell_connect_denied"] = True
        result["connection"] = {"backend_pid": observation["backend_pid"],
                                "backend_start": observation["backend_start"], "verified_tls": True}
    if all("worker_connection_label" in selection for selection in selections):
        for selection, cell, result, foreign in zip(selections, cells, results, reversed(names)):
            target = selection["state"]["database"]
            result["worker_denial"] = s02_denied_connection(
                target, foreign, cell["role_arn"], selection["worker_connection_label"])
    elif any("worker_connection_label" in selection for selection in selections):
        raise ValueError("S02 both worker connection labels must be selected")
    return {"scope": "independent-cell-sql-and-acl-readback", "cells": results}


def s02_mode_readback(config, read_gateway=disabled_mode_source.read_state,
                      gateway_api=optional_workload_cleanup.kubernetes,
                      optional_api=optional_resource_cleanup.kubernetes):
    if (not isinstance(config, dict) or set(config) != {"mode", "gateway", "optional", "profile_discovery_consumer"} or
            config["mode"] not in ("off", "connector-only", "collection") or
            not isinstance(config["gateway"], dict) or
            not isinstance(config["optional"], dict)):
        raise ValueError("S02 selected mode and Gateway/optional workload readbacks are required")
    gateway = config["gateway"]
    disabled_mode_source.selection(gateway)
    if len(gateway["deployments"]) != 1:
        raise ValueError("S02 Gateway requires one selected immutable deployment")
    optional = config["optional"]
    if (set(optional) != {"connector_namespace", "collection_namespace", "connector_deployment",
                          "collection_deployment"} or
            any(not isinstance(optional.get(field), str) or
                not disabled_mode_source.NAME.fullmatch(optional[field]) for field in optional) or
            optional["connector_namespace"] == optional["collection_namespace"]):
        raise ValueError("S02 optional namespaces and deployments are not pinned")
    selected = gateway["deployments"][0]
    before = gateway_api(gateway, "get", "deployment", selected["name"])
    state = read_gateway(gateway)
    after = gateway_api(gateway, "get", "deployment", selected["name"])
    if (not isinstance(before, dict) or before != after or
            not isinstance(state, dict) or state.get("status") not in ("enabled", "disabled") or
            not isinstance(state.get("readback_sha256"), str) or
            not DIGEST.fullmatch(state["readback_sha256"])):
        raise ValueError("S02 Gateway deployment or owned Pod flags are unavailable")
    try:
        if (before["metadata"]["uid"] != selected["uid"] or
                before["metadata"]["namespace"] != gateway["namespace"] or
                before["spec"]["template"]["spec"]["containers"][0]["name"] != selected["container"] or
                before["spec"]["template"]["spec"]["containers"][0]["image"] != selected["image"]):
            raise ValueError
        environment = before["spec"]["template"]["spec"]["containers"][0]["env"]
        flags = {}
        for name in (mode.MASTER, mode.COLLECTION):
            entries = [item for item in environment if item.get("name") == name and set(item) == {"name", "value"}]
            if len(entries) != 1:
                raise ValueError
            flags[name] = mode.parse(entries[0]["value"], name)
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError("S02 Gateway served flags differ from pinned deployment") from error
    expected = {"off": (False, False), "connector-only": (True, False),
                "collection": (True, True)}[config["mode"]]
    consumer = config["profile_discovery_consumer"]
    if (not isinstance(consumer, str) or
            (expected[0] and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", consumer)) or
            (not expected[0] and consumer)):
        raise ValueError("S02 Gateway selected connector consumer differs from mode")
    expected_profile = {"CONNECTOR_PROFILE_DISCOVERY_URL": (
        f"http://connector-api.{optional['connector_namespace']}.svc.cluster.local:8080/v1/profile-discovery"
        if expected[0] else ""), "CONNECTOR_PROFILE_DISCOVERY_CONSUMER": consumer}
    try:
        profile = {}
        for name, value in expected_profile.items():
            entries = [item for item in environment if item.get("name") == name and set(item) == {"name", "value"}]
            if len(entries) != 1 or entries[0]["value"] != value:
                raise ValueError
            profile[name] = entries[0]["value"]
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("S02 Gateway profile discovery wiring differs from selected connector") from error
    if (tuple(flags.values()) != expected or
            state["status"] != ("enabled" if any(expected) else "disabled")):
        raise ValueError("S02 Gateway served flags differ from selected mode")
    namespaces = {}
    for kind, namespace, deployment in (
            ("connector", optional["connector_namespace"], optional["connector_deployment"]),
            ("collection", optional["collection_namespace"], optional["collection_deployment"])):
        selector = {"kubeconfig": gateway["kubeconfig"], "namespace": namespace}
        observed_namespace = optional_api(selector, "get", "kubernetes_namespace", namespace)
        observed_deployment = (gateway_api(selector, "get", "deployment", deployment)
                               if observed_namespace is not None else None)
        if (observed_namespace is not None and
                (not isinstance(observed_namespace, dict) or
                 observed_namespace.get("metadata", {}).get("name") != namespace or
                 observed_namespace.get("metadata", {}).get("deletionTimestamp")) or
                observed_deployment is not None and
                (not isinstance(observed_deployment, dict) or
                 observed_deployment.get("metadata", {}).get("name") != deployment or
                 observed_deployment.get("metadata", {}).get("namespace") != namespace or
                 observed_deployment.get("metadata", {}).get("deletionTimestamp"))):
            raise ValueError("S02 optional workload readback differs from selected identity")
        present = observed_namespace is not None and observed_deployment is not None
        should_exist = expected[0] if kind == "connector" else expected[1]
        if ((observed_namespace is not None) != should_exist or present != should_exist):
            raise ValueError("S02 optional workload presence differs from selected mode")
        namespaces[kind] = {"namespace_present": observed_namespace is not None,
                            "deployment_present": present}
    return {"scope": "selected-gateway-and-optional-mode-readback", "mode": config["mode"],
            "gateway_flags": flags, "gateway_readback_sha256": state["readback_sha256"],
            "gateway_profile": profile, "optional_workloads": namespaces}


def s02_compare_source_snapshots(before, after, restarted_cell_id):
    snapshots = []
    for source in (before, after):
        if (not isinstance(source, dict) or source.get("scope") != "live-source-measurement" or
                source.get("phase") != "active" or not isinstance(source.get("observations"), dict)):
            raise ValueError("S02 continuity needs two active infrastructure receipts")
        measured = source["observations"].get("s02")
        if (not isinstance(measured, dict) or
                measured.get("scope") != "independent-cell-and-worker-readback" or
                measured.get("source_revision") != source.get("source_revision") or
                not isinstance(measured.get("cells"), list) or len(measured["cells"]) != 2 or
                not isinstance(measured.get("pods"), list) or len(measured["pods"]) != 2 or
                not isinstance(measured.get("sql"), dict) or
                measured["sql"].get("scope") != "independent-cell-sql-and-acl-readback" or
                not isinstance(measured["sql"].get("cells"), list) or
                len(measured["sql"]["cells"]) != 2):
            raise ValueError("S02 continuity source is missing cell, Pod or SQL observations")
        snapshots.append((workload_source._instant(source.get("observed_at")), measured))
    first_time, first = snapshots[0]
    last_time, last = snapshots[1]
    if (before["source_revision"] != after["source_revision"] or
            last_time <= first_time or first["cells"] != last["cells"] or
            not isinstance(restarted_cell_id, str) or
            restarted_cell_id not in [cell.get("cell_id") for cell in first["cells"]]):
        raise ValueError("S02 continuity selections or ordering differ")
    first_sql, last_sql = first["sql"]["cells"], last["sql"]["cells"]
    retained = all(
        isinstance(old, dict) and isinstance(new, dict) and
        isinstance(first_sql[1 - index], dict) and
        isinstance(old.get("worker_denial"), dict) and
        isinstance(new.get("worker_denial"), dict) and
        old.get("cell_id") == cell["cell_id"] == new.get("cell_id") and
        old.get("database") == new.get("database") and
        old.get("database") != first_sql[1 - index].get("database") and
        old.get("worker_denial", {}).get("foreign_database") ==
        new.get("worker_denial", {}).get("foreign_database") == first_sql[1 - index].get("database") and
        isinstance(old.get("state_sha256"), str) and DIGEST.fullmatch(old["state_sha256"]) and
        old["state_sha256"] == new.get("state_sha256") and
        old.get("worker_denial", {}).get("scope") ==
        new.get("worker_denial", {}).get("scope") == "worker-iam-foreign-database-connect-denied"
        for index, (cell, old, new) in enumerate(zip(first["cells"], first_sql, last_sql)))
    renewed = last_time - first_time > timedelta(minutes=15) and all(
        isinstance(old.get("connection"), dict) and isinstance(new.get("connection"), dict) and
        old["connection"].get("verified_tls") is True and
        new["connection"].get("verified_tls") is True and
        type(old["connection"].get("backend_pid")) is int and
        type(new["connection"].get("backend_pid")) is int and
        old["connection"]["backend_pid"] != new["connection"]["backend_pid"] and
        first_time >= workload_source._instant(old["connection"].get("backend_start")) and
        first_time < workload_source._instant(new["connection"].get("backend_start")) <= last_time
        for old, new in zip(first_sql, last_sql))
    worker_renewed = last_time - first_time > timedelta(minutes=15) and retained and all(
        isinstance(old["worker_denial"].get("worker_connection"), dict) and
        isinstance(new["worker_denial"].get("worker_connection"), dict) and
        old["worker_denial"]["worker_connection"].get("database") ==
        new["worker_denial"]["worker_connection"].get("database") == old["database"] and
        old["worker_denial"]["worker_connection"].get("writer") ==
        new["worker_denial"]["worker_connection"].get("writer") and
        old["worker_denial"]["worker_connection"].get("verified_tls") is True and
        new["worker_denial"]["worker_connection"].get("verified_tls") is True and
        type(old["worker_denial"]["worker_connection"].get("backend_pid")) is int and
        type(new["worker_denial"]["worker_connection"].get("backend_pid")) is int and
        old["worker_denial"]["worker_connection"]["backend_pid"] !=
        new["worker_denial"]["worker_connection"]["backend_pid"] and
        first_time >= workload_source._instant(old["worker_denial"]["worker_connection"].get("backend_start")) and
        first_time < workload_source._instant(new["worker_denial"]["worker_connection"].get("backend_start")) <= last_time
        for old, new in zip(first_sql, last_sql))
    restarted = retained and all(
        old.get("scope") == new.get("scope") == "independent-collector-pod-readback" and
        old.get("source_revision") == new.get("source_revision") == before["source_revision"] and
        (old.get("pod_uid") != new.get("pod_uid") and
         old.get("job_uid") != new.get("job_uid") and
         first_time < workload_source._instant(new.get("started_at")) <= last_time
         if cell["cell_id"] == restarted_cell_id else
         old.get("pod_uid") == new.get("pod_uid") and old.get("job_uid") == new.get("job_uid"))
        for cell, old, new in zip(first["cells"], first["pods"], last["pods"]))
    return {"scope": "s02-source-snapshot-comparison", "source_revision": before["source_revision"],
            "restarted_cell_id": restarted_cell_id, "state_retained": retained,
            "replacement_worker_observed": restarted, "independent_reader_reconnected": renewed,
            "worker_role_reconnected": worker_renewed}


def s02_criterion(manifest, criterion_id, read_receipt):
    mapping = publish.ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
    raw = mapping.read_bytes()
    if manifest.get("acceptance_mapping_sha256") != hashlib.sha256(raw).hexdigest():
        raise ValueError("S02 criterion differs from accepted inventory")
    row = verify_campaign.required_pilot_criteria(json.loads(raw)).get(criterion_id)
    if not isinstance(row, dict) or row.get("story") != "S02":
        raise ValueError("S02 criterion selection differs from accepted inventory")
    outcomes, comparison, partial_checks = verify_campaign.s02_evidence(manifest, read_receipt)
    return {**verify_campaign._pilot_pins(manifest), "criterion_id": criterion_id,
            "requirement_revision": manifest["acceptance_mapping_sha256"],
            "scenario_id": row["scenario_id"], "observer": "independent-cell-iam-source",
            "evidence_ref": row["scenario_reference"], "outcome": outcomes[criterion_id],
            "observations": {"s02_sources": manifest["s02_sources"], "continuity": comparison,
                             "partial_checks": partial_checks}}


def collect(config, revision, phase):
    if config.get("source_revision") != revision or not revision:
        raise ValueError("source revision does not match selected release")
    if phase == "active":
        db = config.get("database")
        if not isinstance(db, dict) or any(not db.get(field) for field in
                                           ("host", "database", "cell", "resource_id", "username",
                                            "ca_path", "region", "account", "role", "label")):
            raise ValueError("live database and selected IAM role are required")
        iam = config.get("iam")
        if not isinstance(iam, dict) or any(db[field] != iam[field] for field in
                                            ("account", "region", "resource_id")):
            raise ValueError("database and IAM policy resource pins differ")
        observations = {"iam": iam_policy(iam),
                        "database": {"schema_manifest_sha256": migration_receipt.verify_migrated(
                            migration_receipt.readback, **db), "scope": "IAM-and-TLS-migration-readback"},
                        "lineage": lineage(config.get("lineage"))}
        if "s02" in config:
            observations["s02"] = s02_readback(config["s02"], revision, db)
    elif phase == "s02-mode":
        observations = {"s02_mode": s02_mode_readback(config.get("s02_mode"))}
    elif phase == "finalized":
        observations = {"cleanup": finalized_cleanup(revision, optional=config.get("optional_cleanup"),
                                                    tool_readers=config.get("tool_source_readers"))}
    elif phase == "publication":
        if (not isinstance(config.get("publication"), dict) or
                not isinstance(config["publication"].get("publisher_artifacts"), dict) or
                config["publication"].get("inspect_content") is not True or
                config["publication"].get("publisher_role") != os.environ.get("ADP_DEVLAKE_PUBLISH_ROLE") or
                not os.environ.get("ADP_DEVLAKE_PUBLISH_ROLE") or
                (config["publication"].get("ledger_table") is not None and
                 (config["publication"]["ledger_table"] != os.environ.get("ADP_DEVLAKE_LEDGER_TABLE") or
                  config["publication"].get("finalizer_role") != os.environ.get("ADP_DEVLAKE_FINALIZE_ROLE") or
                  config["publication"].get("account") != os.environ.get("ADP_DEVLAKE_ACCOUNT") or
                  config["publication"].get("region") != os.environ.get("ADP_DEVLAKE_REGION")))):
            raise ValueError("publication publisher role differs from protected selection")
        checked_out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=publish.ROOT, text=True, timeout=15
        ).strip()
        if checked_out != revision:
            raise ValueError("publication source checkout differs from selected revision")
        observations = {"publication_registry": publication_registry(config.get("publication"), revision)}
    else:
        raise ValueError("unknown infrastructure source phase")
    return {"scope": "live-source-measurement", "source_revision": revision,
            "phase": phase, "observed_at": datetime.now(timezone.utc).isoformat(),
            "observations": observations}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read bounded live infrastructure sources")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--phase", required=True, choices=("active", "finalized", "publication", "s02-mode", "s02-criterion"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--criterion-output", type=Path)
    parser.add_argument("--tool-criterion-output", type=Path)
    parser.add_argument("--criterion-id")
    args = parser.parse_args(argv)
    try:
        manifest = private_json(args.manifest)
        if manifest.get("source_revision") != args.revision:
            raise ValueError("campaign manifest differs from source revision")
        if args.criterion_output and (args.phase != "finalized" or args.criterion_output == args.output):
            raise ValueError("S08 criterion requires a distinct finalized source output")
        if args.tool_criterion_output and (args.phase != "finalized" or
                args.tool_criterion_output in (args.output, args.criterion_output)):
            raise ValueError("S14 criterion requires a distinct finalized source output")
        config = private_json(args.config)
        if args.phase == "s02-criterion":
            if not args.criterion_id or args.criterion_output:
                raise ValueError("S02 requires one selected criterion output")
            reader = source_reader.approved_reader(
                manifest, {"criteria": []}, config.get("s02_source_bindings"), phase="s02")
            result = s02_criterion(manifest, args.criterion_id, reader)
        else:
            if args.criterion_id:
                raise ValueError("criterion selection requires S02 criterion phase")
            result = collect(config, args.revision, args.phase)
            if args.phase == "publication":
                result = publication_criterion(manifest, result)
        criterion = cleanup_criterion(manifest, result) if args.criterion_output else None
        tool_criterion = tool_cleanup_criterion(manifest, result) if args.tool_criterion_output else None
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
        if criterion is not None:
            with os.fdopen(os.open(args.criterion_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                json.dump(criterion, output, sort_keys=True)
        if tool_criterion is not None:
            with os.fdopen(os.open(args.tool_criterion_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                json.dump(tool_criterion, output, sort_keys=True)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"FAIL infrastructure source: {error if isinstance(error, ValueError) else 'source unavailable or invalid'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
