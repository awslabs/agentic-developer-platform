"""Periodic controller entrypoint for operations admitted by the mounted gateway API."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import socket
import time
from pathlib import Path

import boto3
from sqlalchemy import select
from src.shared.database import get_session_factory
from src.shared.models.dev_box import DevBoxOperation

from controller.cleanup import reconcile_release
from controller.launch import LaunchTemplate, reconcile_setup
from controller.state import reconcile_state

logger = logging.getLogger(__name__)


def controller_clients(sts, manifest, outputs):
    account = manifest["account_id"]
    role = outputs["controller_role_arn"]["value"]
    if not role.startswith(f"arn:aws:iam::{account}:role/"):
        raise ValueError("Controller role is outside the approved account")
    identity = sts.assume_role(RoleArn=role, RoleSessionName="dev-box-reconciler")
    assumed = identity["AssumedRoleUser"]["Arn"]
    expected = f"arn:aws:sts::{account}:assumed-role/{role.rsplit('/', 1)[1]}/"
    if not assumed.startswith(expected):
        raise ValueError("Controller role identity mismatch")
    credentials = identity["Credentials"]
    session = boto3.session.Session(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        region_name=manifest["region"],
    )
    return session.client("ec2"), session.client("ssm")


def validate_release(manifest, outputs, deployment_id):
    release = dict(manifest)
    declared_digest = release.pop("manifest_sha256", None)
    actual_digest = hashlib.sha256(json.dumps(release, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if declared_digest != actual_digest:
        raise ValueError("Controller release digest mismatch")
    if manifest.get("image_id") != outputs["image_id"]["value"]:
        raise ValueError("Controller image differs from deployed infrastructure")
    if manifest.get("source_revision") != outputs["source_revision"]["value"]:
        raise ValueError("Controller source differs from deployed infrastructure")
    if manifest.get("component") != "dev-box" or manifest.get("deployment_id") != deployment_id:
        raise ValueError("Controller release does not match gateway deployment")
    if manifest.get("template_revision") != outputs["template_revision"]["value"]:
        raise ValueError("Controller template differs from deployed infrastructure")
    return LaunchTemplate(
        template_id=outputs["launch_template_id"]["value"],
        version=str(outputs["launch_template_version"]["value"]),
        region=manifest["region"],
        image_id=manifest["image_id"],
        revision=manifest["template_revision"],
        instance_size=manifest["instance_size"],
        disk_gb=manifest["workspace_disk_gb"],
        kms_key_arn=manifest["kms_key_arn"],
    )


async def scan_once(session_factory, ec2, ssm, deployment_id, launch_template, worker_id):
    async with session_factory() as db:
        operations = list((await db.execute(
            select(DevBoxOperation.id, DevBoxOperation.action)
            .where(DevBoxOperation.deployment_id == deployment_id,
                   DevBoxOperation.action.in_(("setup", "start", "stop", "replace", "release")),
                   DevBoxOperation.status.in_(("pending", "unknown")))
            .order_by(DevBoxOperation.created_at, DevBoxOperation.id)
            .limit(32)
        )).all())
    for operation_id, action in operations:
        if action in ("setup", "replace"):
            await reconcile_setup(session_factory, ec2, operation_id, worker_id, launch_template, ssm=ssm)
        elif action == "release":
            await reconcile_release(session_factory, ec2, operation_id, worker_id, launch_template)
        else:
            await reconcile_state(session_factory, ec2, operation_id, worker_id, launch_template)
    return len(operations)


async def serve(session_factory, client_factory, deployment_id, launch_template, *, interval=10):
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    refreshed_at = 0
    while True:
        try:
            if time.monotonic() - refreshed_at >= 2400:
                ec2, ssm = client_factory()
                refreshed_at = time.monotonic()
            await scan_once(session_factory, ec2, ssm, deployment_id, launch_template, worker_id)
        except Exception:
            logger.exception("Dev Box reconciliation tick failed")
        await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="Reconcile Dev Box operations against the approved release")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--outputs", type=Path, required=True)
    arguments = parser.parse_args()
    manifest = json.loads(arguments.manifest.read_text())
    outputs = json.loads(arguments.outputs.read_text())
    deployment = os.environ["BG_DEV_BOX_DEPLOYMENT_ID"]
    launch_template = validate_release(manifest, outputs, deployment)
    asyncio.run(serve(get_session_factory(), lambda: controller_clients(boto3.client("sts"), manifest, outputs), deployment, launch_template))


if __name__ == "__main__":
    main()
