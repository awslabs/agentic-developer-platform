"""Publish von configuration without taking ownership of its replica count."""

import copy
import sys

import yaml
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException


def publish(api, manifest):
    body = copy.deepcopy(manifest)
    name = body["metadata"]["name"]
    namespace = body["metadata"]["namespace"]
    if (name, namespace) != ("von", "smart-gateway"):
        raise ValueError("Only smart-gateway/von may be published")
    body["spec"]["replicas"] = 0
    try:
        api.create_namespaced_deployment(namespace, body, _request_timeout=(5, 30))
    except ApiException as error:
        if error.status != 409:
            raise
        del body["spec"]["replicas"]
        api.patch_namespaced_deployment(name, namespace, body, _request_timeout=(5, 30))


if __name__ == "__main__":
    config.load_kube_config()
    publish(client.AppsV1Api(), yaml.safe_load(sys.stdin))
