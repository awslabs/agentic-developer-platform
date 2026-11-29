"""Insights registry reader and receipt-authorized pipeline publisher."""

import os
import json
from datetime import UTC, datetime
from functools import lru_cache
from urllib.request import urlopen

import boto3
from botocore.config import Config
from fastapi import FastAPI

from insights import results as results
from registry_runtime import GatewayAuthority, registry_router
from dataset_runtime import dataset_router
from schedule_runtime import schedule_router
from source_refresh import source_router
from continuous_runtime import configured_service_gateway
from pipeline_runtime import pipeline_router
from story_runtime import story_router
from deployment_runtime import deployment_router
from story_trace import trace_router
from events import events_router
from dora_runtime import dora_router
from s3_admission import S3Admission


app = FastAPI(title="Engineering Insights worker")


@lru_cache(maxsize=1)
def store():
    return S3Admission(boto3.client("s3", region_name=os.environ["AWS_REGION"],
                                   config=Config(max_pool_connections=32)),
                       os.environ["L5_INSIGHTS_EVIDENCE_BUCKET"],
                       os.environ["L5_INSIGHTS_EVIDENCE_KMS_KEY"])


@lru_cache(maxsize=1)
def authority():
    return GatewayAuthority(os.environ["INSIGHTS_GATEWAY_URL"])


def install_read_routes():
    routes = registry_router(authority(), store(),
                             profile_url=os.environ["INSIGHTS_PROFILE_URL"],
                             catalog_url=os.environ["INSIGHTS_CATALOG_URL"])
    app.router.routes.extend(route for route in routes.routes if route.name == "read_fact"
                             and route.methods == {"GET"})


install_read_routes()
publication_gateway = os.environ.get("INSIGHTS_PUBLICATION_GATEWAY_URL", os.environ["INSIGHTS_GATEWAY_URL"])
app.include_router(pipeline_router(publication_gateway,
                                   boto3.client("s3", region_name=os.environ["AWS_REGION"]),
                                   os.environ["L5_INSIGHTS_EVIDENCE_BUCKET"],
                                   read_gateway_url=os.environ["INSIGHTS_GATEWAY_URL"], sink=store(),
                                   enabled=lambda: os.environ.get("INSIGHTS_ADMISSION_ENABLED") == "true"))
app.include_router(story_router(publication_gateway, store(),
                                enabled=lambda: os.environ.get("INSIGHTS_ADMISSION_ENABLED") == "true"))
app.include_router(deployment_router(publication_gateway, store(),
    enabled=lambda: os.environ.get("INSIGHTS_ADMISSION_ENABLED") == "true"))
app.include_router(dataset_router(authority(), store(),
    enabled=lambda: os.environ.get("INSIGHTS_DATASET_PUBLICATION_ENABLED") == "true"))
app.include_router(trace_router(authority(), store(),
    enabled=lambda: os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") == "true"))
app.include_router(events_router(authority(), store(),
    enabled=lambda: os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") == "true"))
app.include_router(dora_router(authority(), store(),
    enabled=lambda: os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") == "true"))
app.include_router(schedule_router(authority(), store(),
    enabled=lambda: os.environ.get("INSIGHTS_DATASET_SCHEDULE_ENABLED") == "true",
    selection=lambda: json.loads(os.environ["INSIGHTS_DATASET_SCHEDULE_SELECTION"]),
    clock=lambda: datetime.now(UTC), opener=urlopen))
continuous_router = source_router(authority(), store(),
    enabled=lambda: os.environ.get("INSIGHTS_SOURCE_REFRESH_ENABLED") == "true",
    interval_seconds=lambda: os.environ.get("INSIGHTS_SOURCE_REFRESH_INTERVAL_SECONDS", "600"),
    selection=lambda: json.loads(os.environ["INSIGHTS_SOURCE_REFRESH_SELECTION"]),
    clock=lambda: datetime.now(UTC), opener=urlopen,
    service_gateway=configured_service_gateway(os.environ),
    native_admission_url=(os.environ.get("INSIGHTS_NATIVE_ADMISSION_URL")
                          if os.environ.get("INSIGHTS_NATIVE_REFRESH_ENABLED") == "true" else None))
app.include_router(continuous_router)


@app.get("/health")
def health():
    return {"status": "ok"}
