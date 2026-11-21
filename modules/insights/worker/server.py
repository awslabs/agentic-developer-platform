"""Insights registry reader and receipt-authorized pipeline publisher."""

import os
from functools import lru_cache

import boto3
from fastapi import FastAPI

from insights import results as results
from registry_runtime import GatewayAuthority, registry_router
from pipeline_runtime import pipeline_router
from s3_admission import S3Admission


app = FastAPI(title="Engineering Insights worker")


@lru_cache(maxsize=1)
def store():
    return S3Admission(boto3.client("s3", region_name=os.environ["AWS_REGION"]),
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
app.include_router(pipeline_router(os.environ["INSIGHTS_GATEWAY_URL"],
                                   boto3.client("s3", region_name=os.environ["AWS_REGION"]),
                                   os.environ["L5_INSIGHTS_EVIDENCE_BUCKET"]))


@app.get("/health")
def health():
    return {"status": "ok"}
