"""Only two scheduler topology labels on a caller-owned, node-pinned Pod."""

import json
from copy import deepcopy
from dataclasses import dataclass

from . import MetadataRefused

TOPOLOGY_LABELS = frozenset(
    {"topology.kubernetes.io/region", "topology.kubernetes.io/zone"}
)


@dataclass(frozen=True)
class AdmittedNode:
    """Identity and topology copied from an independently UID-fenced node read."""

    name: str
    uid: str
    topology: tuple[tuple[str, str], ...]


def validate_pod_labels(pod, labels, *, node=None):
    """Allow only the scheduler's two topology labels, bound to its admitted node.

    Absence of independent node authority retains the old exact-label rule.
    Ownership labels and unknown additions are never normalized away.
    """
    actual = pod.get("metadata", {}).get("labels")
    if (
        not isinstance(actual, dict)
        or not isinstance(labels, dict)
        or any(not _same(actual.get(key), value) for key, value in labels.items())
    ):
        raise MetadataRefused("Transform Pod ownership labels changed")
    additions = set(actual) - set(labels)
    spec = pod.get("spec")
    if (
        not additions <= TOPOLOGY_LABELS
        or additions
        and not isinstance(node, AdmittedNode)
        or node is not None
        and (
            not isinstance(node, AdmittedNode)
            or not isinstance(spec, dict)
            or spec.get("nodeName") != node.name
        )
    ):
        raise MetadataRefused("Transform Pod topology lacks admitted node authority")
    topology = dict(node.topology) if isinstance(node, AdmittedNode) else {}
    if any(
        key not in topology or not _same(actual[key], topology[key])
        for key in additions
    ):
        raise MetadataRefused("Transform Pod topology differs from the admitted node")
    return deepcopy(actual)


def _same(left, right):
    # API JSON distinguishes booleans from numbers.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
