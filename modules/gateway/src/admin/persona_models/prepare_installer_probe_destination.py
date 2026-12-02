"""Prepare the normal install's platform probe identity through operator exec.

This is an installer command, not a public API or a human session. The normal
installer verifies STS identity, original state and the gateway image before
invoking it; the server independently binds the configured model account/region.
It creates no IAM resources, model evidence, routing mapping or spend grant.
"""

import argparse
import asyncio
import json
import re

from src.shared.config import get_settings
from src.shared.database import get_session_factory

from .probe_destination_setup import prepare_destination


def validate(args, settings):
    if args.account != settings.platform_bedrock_account_id or args.region != settings.aws_region:
        raise ValueError("Installer target differs from the gateway model account or region")
    if not re.fullmatch(r"[0-9a-f]{40}", args.source_sha):
        raise ValueError("Installer source must be an exact commit")
    if not re.fullmatch(
        rf"arn:aws:(?:sts::{re.escape(args.account)}:assumed-role/[A-Za-z0-9+=,.@_/-]+"
        rf"|iam::{re.escape(args.account)}:(?:root|user/[A-Za-z0-9+=,.@_/-]+))",
        args.operator_arn,
    ):
        raise ValueError("Installer principal must belong to the deployment account")


async def prepare(args):
    validate(args, get_settings())
    async with get_session_factory()() as db:
        return await prepare_destination(
            db,
            account=args.account,
            region=args.region,
            environment=args.environment,
            actor_id=None,
            installer={"kind": "canonical_deployment", "principal_arn": args.operator_arn, "source_sha": args.source_sha},
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("account", "region", "environment", "source-sha", "operator-arn"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(prepare(args))))


if __name__ == "__main__":
    main()
