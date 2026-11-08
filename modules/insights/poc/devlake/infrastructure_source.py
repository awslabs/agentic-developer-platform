"""Measure selected IAM, publication, lineage and artifact-cleanup sources."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import finalize
import finalize_artifacts
import finalizer_execution
import migration_receipt
import publish
import s09_publisher_reader
import s09_registry_image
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


def lineage(config, read=s3_document):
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
    return {"pointer_version_sha256": hashlib.sha256(config["pointer_version"].encode()).hexdigest(),
            "snapshot_sha256": pointer["snapshot_sha256"], "policy_sha256": pointer["policy_sha256"],
            "quality_sha256": pointer["quality_sha256"], "dependency_count": len(dependencies)}


def finalized_cleanup(revision, read=finalize.get_registered, inspect=finalize_artifacts.inspect_image, optional=None,
                      execution_request=None):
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
    if "foreign_registry_baseline" in record:
        import registry_preservation_source
        result[registry_preservation_source.MEASUREMENT] = registry_preservation_source.observe(
            scope, record, datetime.now(timezone.utc), finalize_artifacts.registry_inventory)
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
    elif phase == "finalized":
        observations = {"cleanup": finalized_cleanup(revision, optional=config.get("optional_cleanup"))}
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
    parser.add_argument("--phase", required=True, choices=("active", "finalized", "publication"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--criterion-output", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = private_json(args.manifest)
        if manifest.get("source_revision") != args.revision:
            raise ValueError("campaign manifest differs from source revision")
        if args.criterion_output and (args.phase != "finalized" or args.criterion_output == args.output):
            raise ValueError("S08 criterion requires a distinct finalized source output")
        result = collect(private_json(args.config), args.revision, args.phase)
        if args.phase == "publication":
            result = publication_criterion(manifest, result)
        criterion = cleanup_criterion(manifest, result) if args.criterion_output else None
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
        if criterion is not None:
            with os.fdopen(os.open(args.criterion_output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                json.dump(criterion, output, sort_keys=True)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"FAIL infrastructure source: {error if isinstance(error, ValueError) else 'source unavailable or invalid'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
