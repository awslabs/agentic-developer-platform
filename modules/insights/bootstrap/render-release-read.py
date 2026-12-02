#!/usr/bin/env python3
"""Preview operator-owned read permissions for exact Insights prerequisites.

Terraform in bootstrap/release-read owns these resources. This compatibility
preview emits a Kubernetes List; it never applies it or changes access.
"""

import argparse
import json
import re
from uuid import UUID


NAME = "adp-insights-release-read"
GROUP = "adp:insights-release-read"
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def render(cell_id: str, gateway_workload: str) -> dict:
    if str(UUID(cell_id)) != cell_id:
        raise ValueError("Collector cell must be a canonical UUID")
    parts = gateway_workload.split("/")
    if len(parts) != 2 or not all(DNS_LABEL.fullmatch(part) for part in parts):
        raise ValueError("Gateway workload must be one exact namespace/deployment")
    gateway_namespace, gateway_deployment = parts
    items = []
    targets = [
        (None, "", "namespaces", "adp-insights"),
        (
            "adp-insights-devlake-" + cell_id,
            "apps",
            "deployments",
            "devlake-" + cell_id + "-worker",
        ),
        (gateway_namespace, "apps", "deployments", gateway_deployment),
    ]
    if gateway_namespace in {"adp-insights", targets[1][0]}:
        raise ValueError("Gateway must be outside the Insights workload namespaces")
    for namespace, api_group, resource, resource_name in targets:
        kind = "Role" if namespace else "ClusterRole"
        metadata = {"name": NAME, **({"namespace": namespace} if namespace else {})}
        items.extend(
            [
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": kind,
                    "metadata": metadata,
                    "rules": [
                        {
                            "apiGroups": [api_group],
                            "resources": [resource],
                            "resourceNames": [resource_name],
                            "verbs": ["get"],
                        }
                    ],
                },
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": kind + "Binding",
                    "metadata": metadata,
                    "subjects": [
                        {
                            "kind": "Group",
                            "name": GROUP,
                            "apiGroup": "rbac.authorization.k8s.io",
                        }
                    ],
                    "roleRef": {
                        "apiGroup": "rbac.authorization.k8s.io",
                        "kind": kind,
                        "name": NAME,
                    },
                },
            ]
        )
    return {"apiVersion": "v1", "kind": "List", "items": items}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector-cell-id", required=True)
    parser.add_argument("--gateway-workload", required=True)
    args = parser.parse_args()
    try:
        result = render(args.collector_cell_id, args.gateway_workload)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
