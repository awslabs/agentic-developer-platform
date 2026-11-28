"""Quota sizing must count the whole family and distinguish unknown from zero."""

import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "aws_capacity_check",
    Path(__file__).parents[1] / "agent/skills/skypilot/scripts/aws_capacity_check.py",
)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class AWS:
    def __init__(self, limit=256, fail=None):
        self.limit, self.fail = limit, fail
        self.quota_calls = []

    def client(self, name, **kwargs):
        return self

    def get_paginator(self, action):
        outer = self

        class Pages:
            def paginate(self, **kwargs):
                if outer.fail:
                    raise outer.fail
                if action == "describe_instances":
                    # Separate pages and a different P instance size: usage is
                    # account-wide, not just this deployment or requested type.
                    yield {
                        "Reservations": [
                            {
                                "Instances": [
                                    {
                                        "InstanceId": "i-p",
                                        "InstanceType": "p4d.24xlarge",
                                        "InstanceLifecycle": "spot",
                                    }
                                ]
                            }
                        ]
                    }
                    yield {
                        "Reservations": [
                            {
                                "Instances": [
                                    {
                                        "InstanceId": "i-od",
                                        "InstanceType": "p5.48xlarge",
                                    },
                                    {
                                        "InstanceId": "i-g",
                                        "InstanceType": "g5.xlarge",
                                        "InstanceLifecycle": "spot",
                                    },
                                ]
                            }
                        ]
                    }
                else:
                    yield {
                        "SpotInstanceRequests": [
                            {
                                "InstanceId": "i-p",
                                "LaunchSpecification": {"InstanceType": "p4d.24xlarge"},
                            },
                            {"LaunchSpecification": {"InstanceType": "p5.4xlarge"}},
                        ]
                    }

        return Pages()

    def describe_instance_types(self, InstanceTypes):
        cpus = {
            "p4d.24xlarge": 96,
            "p5.48xlarge": 192,
            "p5.4xlarge": 16,
            "g5.xlarge": 4,
        }
        return {
            "InstanceTypes": [
                {"InstanceType": name, "VCpuInfo": {"DefaultVCpus": cpus[name]}}
                for name in InstanceTypes
            ]
        }

    def get_service_quota(self, **kwargs):
        self.quota_calls.append(kwargs)
        return {
            "Quota": {"Value": self.limit, "QuotaName": "All P Spot Instance Requests"}
        }


def test_nonzero_quota_still_insufficient_and_active_request_not_double_counted():
    aws = AWS()
    report = check.check_region(aws, "us-east-1", {"p5.48xlarge": 1}, "spot")
    row = report["groups"][0]
    assert report["status"] == "quota_too_low"
    assert row["requested_vcpus"] == 192
    assert row["observed_used_vcpus"] == 112  # 96 live + 16 open, not 208.
    assert row["available_vcpus"] == 144
    assert row["shortfall_vcpus"] == 48
    assert aws.quota_calls == [{"ServiceCode": "ec2", "QuotaCode": "L-7212CCBC"}]


def test_mixed_sizes_sum_actual_vcpus_and_exact_fit_is_allowed():
    report = check.check_region(
        AWS(limit=352), "us-east-2", {"p5.48xlarge": 1, "p5.4xlarge": 3}, "spot"
    )
    assert report["status"] == "within_observed_quota"
    assert report["groups"][0]["requested_vcpus"] == 240
    assert report["groups"][0]["shortfall_vcpus"] == 0


def test_on_demand_usage_and_quota_are_separate():
    aws = AWS(limit=384)
    report = check.check_region(aws, "us-east-1", {"p5.48xlarge": 1}, "on-demand")
    assert report["status"] == "within_observed_quota"
    assert report["groups"][0]["observed_used_vcpus"] == 192
    assert aws.quota_calls[0]["QuotaCode"] == "L-417A185B"


def test_failed_read_is_unknown_not_zero_usage_or_quota_failure():
    report = check.check_region(
        AWS(fail=TimeoutError()), "us-east-1", {"p5.48xlarge": 1}, "spot"
    )
    assert report["status"] == "unknown"
    assert report["reason"] == "TimeoutError"
    assert report["groups"] == []


def test_new_family_is_unknown_not_standard_quota():
    report = check.check_region(AWS(), "us-east-1", {"trn2.48xlarge": 1}, "spot")
    assert report["status"] == "unknown"
    assert "unsupported quota family" in report["reason"]


@pytest.mark.parametrize(
    "name,family",
    [
        ("p5en.48xlarge", "P"),
        ("g6e.xlarge", "G/VT"),
        ("vt1.3xlarge", "G/VT"),
        ("c7i.4xlarge", "standard"),
        ("inf2.xlarge", None),
    ],
)
def test_quota_families(name, family):
    assert check.group(name) == family
