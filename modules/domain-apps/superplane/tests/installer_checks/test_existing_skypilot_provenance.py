"""Existing-version derivative keeps explicit source, base and storage identity."""

import pytest

from installation.config import MODULE, Refusal, load, validate
from installation.image_provenance import ImageProvenance, SKYPILOT_EXISTING_CONTRACT


def candidate(environment, release):
    baseline = load(MODULE / "releases/superplane.lock.yaml")
    registry = (
        f"{environment['account_id']}.dkr.ecr.{environment['region']}.amazonaws.com"
    )
    source = {
        "registry": registry,
        "repository": "adp-superplane-skypilot",
        "source_revision": "a" * 40,
        "build_contract": SKYPILOT_EXISTING_CONTRACT,
        "existing_base": registry
        + "/adp-superplane-skypilot@"
        + baseline["images"]["skypilot-api"],
    }
    release["images"]["skypilot-api"] = "sha256:" + "b" * 64
    release["image_sources"]["skypilot-api"] = source
    return source


def test_exact_existing_derivative_validates_without_claiming_retained_state(
    environment, release
):
    source = candidate(environment, release)
    validate(environment, release)
    provenance = ImageProvenance.from_source("skypilot-api", source)
    tag = (
        source["source_revision"]
        + "-existing-"
        + source["existing_base"].rsplit(":", 1)[1]
    )
    provenance.verify_tags([tag])
    provenance.verify_labels(
        {
            "org.opencontainers.image.revision": source["source_revision"],
            "org.opencontainers.image.source": "modules/domain-apps/superplane/images/skypilot",
            "org.opencontainers.image.base.name": source["existing_base"],
            "com.adp.superplane.skypilot-contract": SKYPILOT_EXISTING_CONTRACT,
        }
    )
    assert provenance.registry_tags == (tag,)


@pytest.mark.parametrize(
    "fault", ["base", "registry", "repository", "source", "retained_state", "contract"]
)
def test_existing_derivative_refuses_changed_inputs(environment, release, fault):
    source = candidate(environment, release)
    if fault == "base":
        source["existing_base"] = (
            source["existing_base"].split("@")[0] + "@sha256:" + "c" * 64
        )
    if fault == "registry":
        source["registry"] = "foreign.example"
    if fault == "repository":
        source["repository"] = "foreign"
    if fault == "source":
        source["source_revision"] = "main"
    if fault == "contract":
        source["build_contract"] = "unreviewed"
    if fault == "retained_state":
        environment["skypilot_request_state"] = {
            "claim": "existing",
            "uid": "12345678-1234-1234-1234-1234567890ab",
        }
    with pytest.raises(Refusal):
        validate(environment, release)


@pytest.mark.parametrize(
    "fault", ["base", "revision", "contract", "source_path", "tag"]
)
def test_registry_and_oci_identity_must_match_candidate(environment, release, fault):
    source = candidate(environment, release)
    provenance = ImageProvenance.from_source("skypilot-api", source)
    labels = {
        "org.opencontainers.image.revision": source["source_revision"],
        "org.opencontainers.image.source": "modules/domain-apps/superplane/images/skypilot",
        "org.opencontainers.image.base.name": source["existing_base"],
        "com.adp.superplane.skypilot-contract": SKYPILOT_EXISTING_CONTRACT,
    }
    if fault == "tag":
        with pytest.raises(Refusal):
            provenance.verify_tags([source["source_revision"]])
        return
    key = {
        "base": "org.opencontainers.image.base.name",
        "revision": "org.opencontainers.image.revision",
        "contract": "com.adp.superplane.skypilot-contract",
        "source_path": "org.opencontainers.image.source",
    }[fault]
    labels[key] = "incorrect"
    with pytest.raises(Refusal):
        provenance.verify_labels(labels)
