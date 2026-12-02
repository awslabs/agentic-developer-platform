"""Security setup fields are selections from Product evidence, never scan authority."""

SECURITY_FIELDS = {
    "threat_model": ("connection_id", "region", "source_id"),
    "code_review": ("connection_id", "region", "source_id", "branch", "head_revision"),
    "vulnerability_remediation": (
        "connection_id",
        "region",
        "source_id",
        "branch",
        "head_revision",
        "integration_id",
        "integration_created_at",
        "source_bucket",
    ),
}
SECURITY_CAPABILITIES = tuple(SECURITY_FIELDS)
INTEGRATION_FIELDS = ("integration_id", "integration_created_at", "source_bucket")


def validate_security_values(values, sources, context):
    """Require exact, capability-specific references; a citation alone is insufficient."""
    capability = context["capability"]
    if context.get("service_id") != "security" or capability not in SECURITY_FIELDS:
        raise ValueError("Security setup requires its selected service and capability")
    evidence = {item["id"]: item for item in context["evidence"]}
    if any(
        item.get("kind") == "security_source"
        and item.get("value", {}).get("repository_binding_id")
        == context["selection"]["repository_binding_id"]
        and item.get("value", {}).get("branch_selection_supported") is False
        for item in context["evidence"]
    ) and any(key in values for key in ("branch", "head_revision")):
        raise ValueError(
            "This Security source uses its registered revision, not a moving branch"
        )
    for key in ("connection_id", "region", "source_id", *INTEGRATION_FIELDS):
        if key not in values:
            continue
        item = evidence.get(sources[key], {})
        kind = (
            "security_source"
            if key == "source_id"
            else "continuum_integration"
            if key in INTEGRATION_FIELDS
            else "security_target"
        )
        if item.get("kind") != kind or item.get("value", {}).get(key) != values[key]:
            raise ValueError("Security setup value differs from its exact evidence")
    if "source_id" in values:
        source = evidence[sources["source_id"]]["value"]
        expected = "document" if capability == "threat_model" else "repository_commit"
        if source.get("reference", {}).get("record_type") != expected:
            raise ValueError("Security source belongs to another capability")
        if (
            expected == "repository_commit"
            and source.get("repository_binding_id")
            != context["selection"]["repository_binding_id"]
        ):
            raise ValueError("Security source differs from the selected repository")
    if any(key in values for key in INTEGRATION_FIELDS):
        if (
            not all(key in values for key in INTEGRATION_FIELDS)
            or len({sources[key] for key in INTEGRATION_FIELDS}) != 1
        ):
            raise ValueError("Select one complete Continuum integration")
