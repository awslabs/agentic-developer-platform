"""Read AWS regional vCPU quota/headroom before proposing a placement.

Uses the existing AWS credential chain. No launches, quota increases or approvals.
Observed headroom is advisory: AWS inventory is not an atomic reservation and
Spot availability is independent of quota. Run separately for independent nodes,
or pass multiple --instance arguments to check a proposed same-region group.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import re


# EC2 quota groups, independent of models and workload types. Unknown families
# are reported as unknown instead of being assigned the standard quota.
QUOTAS = {
    "P": {"spot": "L-7212CCBC", "on-demand": "L-417A185B"},
    "G/VT": {"spot": "L-3819A6DF", "on-demand": "L-DB2E81BA"},
    "standard": {"spot": "L-34B43A08", "on-demand": "L-1216C47A"},
}


def group(instance_type):
    family = instance_type.split(".")[0]
    if re.fullmatch(r"p\d[a-z]*", family):
        return "P"
    if re.fullmatch(r"(?:g\d|vt\d)[a-z]*", family):
        return "G/VT"
    if re.fullmatch(r"[acdhimrtz]\d[a-z]*", family):
        return "standard"
    return None


def instance_argument(value):
    match = re.fullmatch(r"([a-z][a-z0-9-]*\.[a-z0-9]+):(\d+)", value)
    if not match or not 1 <= int(match[2]) <= 1000:
        raise argparse.ArgumentTypeError("expected instance-type:count (count 1–1000)")
    return match[1], int(match[2])


def describe_vcpus(ec2, names):
    result = {}
    names = sorted(set(names))
    for offset in range(0, len(names), 100):
        for item in ec2.describe_instance_types(
            InstanceTypes=names[offset : offset + 100]
        )["InstanceTypes"]:
            result[item["InstanceType"]] = item["VCpuInfo"]["DefaultVCpus"]
    if set(result) != set(names):
        raise ValueError("incomplete instance-type response")
    return result


def check_region(session, region, instances, market):
    result = {"region": region, "status": "unknown", "groups": []}
    try:
        unknown = sorted(name for name in instances if group(name) is None)
        if unknown:
            result["reason"] = "unsupported quota family: " + ", ".join(unknown)
            return result
        ec2 = session.client("ec2", region_name=region)
        quota = session.client("service-quotas", region_name=region)
        wanted_groups = {group(name) for name in instances}
        used = Counter()
        instance_ids = set()
        # Include stopping/stopped instances conservatively. Default vCPUs are
        # counted even when a launch customizes its CPU options.
        for page in ec2.get_paginator("describe_instances").paginate(
            Filters=[
                {
                    "Name": "instance-state-name",
                    "Values": ["pending", "running", "stopping", "stopped"],
                }
            ]
        ):
            for reservation in page["Reservations"]:
                for item in reservation["Instances"]:
                    instance_ids.add(item["InstanceId"])
                    kind = (
                        "spot"
                        if item.get("InstanceLifecycle") == "spot"
                        else "on-demand"
                    )
                    name = item["InstanceType"]
                    if kind == market and group(name) in wanted_groups:
                        used[name] += 1
        if market == "spot":
            for page in ec2.get_paginator("describe_spot_instance_requests").paginate(
                Filters=[{"Name": "state", "Values": ["open", "active"]}]
            ):
                for item in page["SpotInstanceRequests"]:
                    # An active request and its live instance are one commitment.
                    if item.get("InstanceId") in instance_ids:
                        continue
                    name = item["LaunchSpecification"]["InstanceType"]
                    if group(name) in wanted_groups:
                        used[name] += 1
        cpus = describe_vcpus(ec2, set(instances) | set(used))
        for family in sorted(wanted_groups):
            code = QUOTAS[family][market]
            limit = quota.get_service_quota(ServiceCode="ec2", QuotaCode=code)["Quota"]
            requested = sum(
                count * cpus[name]
                for name, count in instances.items()
                if group(name) == family
            )
            current = sum(
                count * cpus[name]
                for name, count in used.items()
                if group(name) == family
            )
            headroom = max(0, limit["Value"] - current)
            result["groups"].append(
                {
                    "family": family,
                    "quota_code": code,
                    "quota_name": limit["QuotaName"],
                    "limit_vcpus": limit["Value"],
                    "observed_used_vcpus": current,
                    "requested_vcpus": requested,
                    "available_vcpus": headroom,
                    "shortfall_vcpus": max(0, requested - headroom),
                    "status": "within_observed_quota"
                    if requested <= headroom
                    else "quota_too_low",
                }
            )
        result["status"] = (
            "quota_too_low"
            if any(row["status"] == "quota_too_low" for row in result["groups"])
            else "within_observed_quota"
        )
    except Exception as exc:
        # Keep failures visible without dumping credential-bearing SDK details.
        result["reason"] = (
            getattr(exc, "response", {})
            .get("Error", {})
            .get("Code", type(exc).__name__)
        )
    result["observed_at"] = datetime.now(timezone.utc).isoformat()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True)
    parser.add_argument(
        "--instance", action="append", type=instance_argument, required=True
    )
    parser.add_argument(
        "--region",
        action="append",
        help="Repeat for candidate regions; default: all enabled regions",
    )
    parser.add_argument("--market", choices=("spot", "on-demand"), required=True)
    args = parser.parse_args()
    import boto3
    from botocore.config import Config

    # Separate sessions per thread; a finite SDK timeout/retry budget per call.
    class Session:
        def __init__(self):
            self.session = boto3.Session()

        def client(self, name, **kwargs):
            return self.session.client(
                name,
                config=Config(
                    connect_timeout=5, read_timeout=15, retries={"max_attempts": 2}
                ),
                **kwargs,
            )

    session = Session()
    identity = session.client("sts", region_name="us-east-1").get_caller_identity()
    if identity["Account"] != args.account_id:
        parser.error("AWS identity does not match the requested account")
    regions = args.region or [
        r["RegionName"]
        for r in session.client("ec2", region_name="us-east-1").describe_regions()[
            "Regions"
        ]
    ]
    instances = Counter()
    for name, count in args.instance:
        instances[name] += count
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(
            pool.map(
                lambda region: check_region(Session(), region, instances, args.market),
                sorted(set(regions)),
            )
        )
    print(
        json.dumps(
            {
                "account_id": identity["Account"],
                "principal": identity["Arn"],
                "market": args.market,
                "instances": instances,
                "regions": reports,
                "advisory": "Inventory can change and unfulfilled fleet targets may not appear in individual requests. This is not a capacity guarantee, reservation, or launch approval.",
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
