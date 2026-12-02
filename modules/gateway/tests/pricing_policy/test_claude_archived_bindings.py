"""Live AWS map prices remain usable when reviewed legacy widgets disappear."""

import copy
import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from pricing_policy.aws_sources import SourceValidationError
from pricing_policy.claude_archived_bindings import BINDINGS
from pricing_policy.claude_sources import HEADERS, SCOPES, _price_tables, parse_claude_pricing, source_digest
from pricing_policy.policy import load_snapshot
from pricing_policy.refresh import assemble_candidate

FIXTURES = Path(__file__).parent / "fixtures/aws/claude"
VERIFIED = "2026-11-25T23:25:26+00:00"
SNAPSHOT = load_snapshot()
TEMPLATES = tuple(row for row in SNAPSHOT.rates if row.model_id in BINDINGS["models"])
PAGE = (FIXTURES / "legacy-removed-widgets-20261125.html").read_bytes()
MAP = (FIXTURES / "legacy-current-token-map-20261125.json").read_bytes()


def parse(*, page=PAGE, token_map=MAP, templates=TEMPLATES):
    return parse_claude_pricing(page, token_map, templates, SNAPSHOT.models, verified_at=VERIFIED)


def test_bindings_match_independent_archived_aws_evidence_without_prices():
    page = (FIXTURES / "pricing-widgets.html").read_bytes()
    raw = (FIXTURES / "token-map.json").read_bytes()
    assert hashlib.sha256(page).hexdigest() == BINDINGS["archived_widget_fixture_sha256"]
    assert hashlib.sha256(raw).hexdigest() == BINDINGS["archived_token_map_fixture_sha256"]
    old = load_snapshot("2026-09-12.2")
    audit = old.provenance["claude_audit"]["sources"]
    assert audit["pricing_page"]["sha256"] == BINDINGS["original_pricing_page_sha256"]
    assert audit["token_map"]["sha256"] == BINDINGS["original_token_map_sha256"]
    assert tuple(BINDINGS["columns"]) == HEADERS
    assert BINDINGS["scope_labels"] == SCOPES
    tables = _price_tables(page, old.models)
    for model, binding in BINDINGS["models"].items():
        assert binding["pricing_name"] == old.models[model]["pricing_name"]
        assert binding["tokens"] == {scope: rows[model] for scope, rows in tables.items() if model in rows}
    regions = json.loads(raw)["regions"]
    for region, tokens in BINDINGS["rate_codes"].items():
        for token, sku in tokens.items():
            assert sku == regions[region][token]["rateCode"]
    assert sum(map(len, BINDINGS["rate_codes"].values())) == 184
    assert '"price"' not in json.dumps(BINDINGS)


def test_current_aws_evidence_refreshes_all_99_removed_widget_variants():
    tables = _price_tables(PAGE, SNAPSHOT.models)
    assert all(not set(table).intersection(BINDINGS["models"]) for table in tables.values())
    rows = parse()
    assert Counter(row.model_id for row in rows) == {
        "anthropic.claude-3-haiku-20240307-v1:0": 52,
        "anthropic.claude-3-5-haiku-20241022-v1:0": 7,
        "anthropic.claude-sonnet-4-20250514-v1:0": 40,
    }
    candidate = assemble_candidate(TEMPLATES, rows, frozenset(row.variant_key for row in TEMPLATES))
    assert not candidate.retained_keys
    assert len(candidate.fresh_keys) == 99
    assert all(row.verified_at == VERIFIED and row.source == "pricing_page" for row in rows)
    assert all(row.source_effective_at == "2026-11-23T09:58:41Z" for row in rows)
    expected = source_digest(PAGE, MAP, archived_bindings=BINDINGS)
    assert all(row.source_content_sha256 == expected for row in rows)
    assert expected != source_digest(PAGE, MAP)
    assert all(";semantic-bindings=" + BINDINGS["version"] in row.source_url for row in rows)
    oracle = {
        tuple(item["key"][field] for field in ("model_id", "geography", "service_tier", "context_tier", "region")): item["usd_per_1k_tokens"]
        for item in json.loads((FIXTURES / "expected-rates.json").read_text())
    }
    for row in rows:
        for field, attribute in {
            "input": "input_price_per_1k_tokens",
            "output": "output_price_per_1k_tokens",
            "cache_read": "cache_read_price_per_1k_tokens",
            "cache_write_5m": "cache_write_price_per_1k_tokens",
            "cache_write_1h": "cache_write_1h_price_per_1k_tokens",
        }.items():
            expected = oracle[row.variant_key][field]
            assert getattr(row, attribute) == (Decimal(expected) if expected is not None else None)


def test_binding_provenance_changes_when_reviewed_contract_changes():
    changed = copy.deepcopy(BINDINGS)
    changed["version"] += "-revised"
    assert source_digest(PAGE, MAP, archived_bindings=changed) != source_digest(PAGE, MAP, archived_bindings=BINDINGS)


def test_current_map_price_is_used_instead_of_archived_or_bundled_rate():
    data = json.loads(MAP)
    model = "anthropic.claude-3-haiku-20240307-v1:0"
    token = BINDINGS["models"][model]["tokens"]["regional"][0]
    data["regions"]["US East (N. Virginia)"][token]["price"] = "0.3750000000"
    rows = parse(token_map=json.dumps(data).encode())
    row = next(row for row in rows if row.model_id == model and row.region == "us-east-1" and row.service_tier == "standard")
    assert row.input_price_per_1k_tokens == Decimal("0.000375")


@pytest.mark.parametrize("field", ["rateCode", "RegionlessRateCode"])
def test_changed_sku_identity_rejects_entire_publication(field):
    data = json.loads(MAP)
    token = BINDINGS["models"]["anthropic.claude-3-haiku-20240307-v1:0"]["tokens"]["regional"][0]
    data["regions"]["US East (N. Virginia)"][token][field] = "unexpected"
    with pytest.raises(SourceValidationError, match="SKU changed|regionless rate code"):
        parse(token_map=json.dumps(data).encode())


@pytest.mark.parametrize("dimension", ["region", "input", "cache"])
def test_missing_current_price_retains_complete_prior_row_and_age(dimension):
    data = json.loads(MAP)
    model = "anthropic.claude-sonnet-4-20250514-v1:0"
    if dimension == "region":
        del data["regions"]["US East (N. Virginia)"]
    else:
        token = BINDINGS["models"][model]["tokens"]["regional"][0 if dimension == "input" else 4]
        del data["regions"]["US East (N. Virginia)"][token]
    fresh = parse(token_map=json.dumps(data).encode())
    candidate = assemble_candidate(TEMPLATES, fresh, frozenset(row.variant_key for row in TEMPLATES))
    key = (model, "geo_cris", "standard", "flat", "us-east-1")
    assert key in candidate.retained_keys
    original = next(row for row in TEMPLATES if row.variant_key == key)
    assert next(row for row in candidate.rows if row.variant_key == key) == original


def test_present_widget_still_uses_current_semantics_without_archived_binding():
    page = (FIXTURES / "pricing-widgets.html").read_bytes()
    rows = parse(page=page)
    assert len(rows) == 99
    assert all("semantic-bindings=" not in row.source_url for row in rows)
    assert all(row.source_content_sha256 == source_digest(page, MAP) for row in rows)


def test_unknown_current_widget_units_still_reject():
    with pytest.raises(SourceValidationError, match="columns or units"):
        parse(page=PAGE.replace(b"Price per 1M input tokens", b"Price per 1K input tokens"))


def test_unreviewed_missing_model_is_not_refreshed():
    # Its absence must remain a source gap, even when the same map carries rates.
    model = "anthropic.claude-fable-5"
    all_models = TEMPLATES + tuple(row for row in SNAPSHOT.rates if row.model_id == model)
    page = (FIXTURES / "pricing-widgets.html").read_bytes()
    page = re.sub(rb"(&lt;td&gt;)Claude Fable 5(&lt;/td&gt;)", rb"\1Unknown Fable 5\2", page)
    assert all(model not in rows for rows in _price_tables(page, SNAPSHOT.models).values())
    rows = parse(page=page, token_map=(FIXTURES / "token-map.json").read_bytes(), templates=all_models)
    assert all(row.model_id != model for row in rows)
