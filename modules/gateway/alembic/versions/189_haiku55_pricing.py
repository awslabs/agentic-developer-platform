"""Add verified Haiku 5.5 rates without changing existing prices or operator flags.

Frozen from 2026-11-11.1; older migrations and snapshots stay immutable.

Haiku 5.5 is the first Claude-5-generation Haiku. Publishing its rates is not
cosmetic: the curated default is Sonnet-tier ($0.003 in / $0.015 out per 1K),
while Haiku 5.5 bills at $0.0001 / $0.0005, so an unpriced registration would
overcharge roughly 30x on input and trip UnknownModelPricing on first use.

Rates were read from the AWS pricing widgets joined to their USD token map
(source_url), whose composite digest is recorded on every row. The derivation
was validated by re-deriving all 53 committed Opus 5.5 rows from the same code
path first and diffing them against migration 070 (exact match). Documented
availability and published pricing agree exactly here, so there are no
deliberately unpriced variants.
"""

import datetime
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa

from alembic import op

revision = "189_haiku55_pricing"
down_revision = "188_sonnet55_pricing"
branch_labels = None
depends_on = None
SNAPSHOT_VERSION = "2026-11-11.1"
SCHEMA_VERSION = 2
POLICY_VERSION = 2
BUNDLE_REVISION = 7
SUPPORTED_PREDECESSOR_VERSIONS = {
    "2026-09-12.1": 1,
    "2026-09-12.2": 2,
    "2026-09-24.1": 3,
    "2026-09-24.2": 4,
    "2026-09-28.1": 5,
    "2026-11-10.1": 6,
}
_MODEL_ID, _GEOGRAPHY, _SERVICE_TIER, _CONTEXT_TIER, _REGION = range(5)
SEED_ROWS = (
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "ap-northeast-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "ap-northeast-3",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "ap-southeast-2",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "ap-southeast-4",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "ca-central-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "ca-west-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-central-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-central-2",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-north-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-south-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-south-2",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-west-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-west-2",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "eu-west-3",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "us-east-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "us-east-2",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "us-west-1",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "geo_cris",
        "standard",
        "flat",
        "us-west-2",
        None,
        "0.0001100000",
        "0.0005500000",
        "0.0000110000",
        "0.0001375000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002200000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "af-south-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-east-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-northeast-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-northeast-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-northeast-3",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-south-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-south-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-3",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-4",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-5",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-6",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ap-southeast-7",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ca-central-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "ca-west-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-central-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-central-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-north-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-south-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-south-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-west-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-west-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "eu-west-3",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "il-central-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "me-central-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "me-south-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "mx-central-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "sa-east-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "us-east-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "us-east-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "us-west-1",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "global_cris",
        "standard",
        "flat",
        "us-west-2",
        None,
        "0.0001000000",
        "0.0005000000",
        "0.0000100000",
        "0.0001250000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002000000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "govcloud",
        "standard",
        "flat",
        "us-gov-east-1",
        None,
        "0.0001200000",
        "0.0006000000",
        "0.0000120000",
        "0.0001500000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002400000",
        "2026-11-11T08:45:00+00:00",
    ),
    (
        "anthropic.claude-haiku-5-5",
        "govcloud",
        "standard",
        "flat",
        "us-gov-west-1",
        None,
        "0.0001200000",
        "0.0006000000",
        "0.0000120000",
        "0.0001500000",
        "full_rate",
        "pricing_page",
        "https://aws.amazon.com/bedrock/pricing/#anthropic;token-map=https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json",
        "3b467989a58897abc09e232eb8ccea36192c00a6ee6006958e79e68bd5867ab5",
        "2026-11-09T22:43:12Z",
        "0.0002400000",
        "2026-11-11T08:45:00+00:00",
    ),
)

REQUIRED_VARIANTS = tuple(row[:5] for row in SEED_ROWS)


def _canonical_content_hash(rows: Sequence[tuple]) -> str:
    """A stable hash of the seed's content, recorded on the generation row.

    Hand-rolled rather than `json.dumps` so the digest cannot shift under a
    stdlib serialization change: the hashed bytes are fully determined by this
    function's own formatting. Sorted by variant key so tuple order in the literal
    above cannot change the hash.
    """
    import hashlib

    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda r: (r[_MODEL_ID], r[_GEOGRAPHY], r[_SERVICE_TIER], r[_CONTEXT_TIER], r[_REGION])):
        digest.update("\x1f".join("\x00" if value is None else str(value) for value in row).encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def _as_rate(value) -> Decimal | None:
    """Coerce a stored rate to `Decimal`, refusing float input.

    A float here would be a silent precision bug rather than a visible one, so a
    float is an error, not something to convert. `Decimal(0.0000264)` is
    0.0000264000000000000005...; there is no safe way to recover the intended
    value once the conversion has happened.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        raise TypeError(f"rate {value!r} arrived as a float; rates must be decimal strings or Decimal to stay exact")
    return Decimal(str(value))


def _as_timestamp(value) -> datetime.datetime | None:
    """Coerce to a timezone-aware `datetime` without guessing the timezone."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            raise ValueError(f"timestamp {value!r} is naive; an ambiguous instant must not reach a TIMESTAMPTZ column")
        return value
    parsed = datetime.datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp {value!r} parsed as naive; refusing to guess a timezone")
    return parsed


def _seed_candidate() -> dict[tuple[str, str, str, str, str], dict]:
    """The seed as a variant-keyed mapping of column values."""
    candidate = {}
    for row in SEED_ROWS:
        key = (row[_MODEL_ID], row[_GEOGRAPHY], row[_SERVICE_TIER], row[_CONTEXT_TIER], row[_REGION])
        candidate[key] = {
            "model_id": row[0],
            "geography": row[1],
            "service_tier": row[2],
            "context_tier": row[3],
            "region": row[4],
            "max_input_tokens": row[5],
            "input_price_per_1k_tokens": row[6],
            "output_price_per_1k_tokens": row[7],
            "cache_read_price_per_1k_tokens": row[8],
            "cache_write_price_per_1k_tokens": row[9],
            "cache_write_policy": row[10],
            "source": "bundled_snapshot",
            # The ORIGINAL AWS evidence is kept, not replaced by a "bundle" URL:
            # an operator auditing a price needs to reach the publication it came
            # from. `source` records how it got into this database; source_url and
            # source_content_sha256 record where the number came from.
            "source_url": row[12],
            "source_content_sha256": row[13],
            "source_effective_at": row[14],
            "verified_at": row[16],
            "cache_write_1h_price_per_1k_tokens": row[15],
            "snapshot_version": SNAPSHOT_VERSION,
            "_origin_source": row[11],
        }
    return candidate


def _existing_active_rows(connection) -> tuple[int | None, dict[tuple, dict]]:
    """The active generation's rates, keyed by variant."""
    active = connection.execute(sa.text("SELECT current_generation_id FROM model_pricing_active WHERE singleton FOR UPDATE")).scalar()
    if active is None:
        return None, {}

    rows = connection.execute(
        sa.text(
            """
            SELECT model_id, geography, service_tier, context_tier, region,
                   max_input_tokens,
                   input_price_per_1k_tokens, output_price_per_1k_tokens,
                   cache_read_price_per_1k_tokens, cache_write_price_per_1k_tokens, cache_write_1h_price_per_1k_tokens,
                   cache_write_policy, source, source_url, source_content_sha256,
                   source_effective_at, verified_at, snapshot_version
              FROM model_pricing_rates_v2
             WHERE generation_id = :generation_id
            """
        ),
        {"generation_id": active},
    ).mappings()
    return active, {(r["model_id"], r["geography"], r["service_tier"], r["context_tier"], r["region"]): dict(r) for r in rows}


def _merge(candidate: dict[tuple, dict], existing: dict[tuple, dict]) -> tuple[dict[tuple, dict], list[str]]:
    """Merge the seed over existing rows without ever losing better data.

    Returns the merged rate set and a list of human-readable notes about
    retentions, which the caller logs. The rules are in the module docstring; the
    invariant behind all of them is that this migration only ever *adds*
    information.
    """
    merged = dict(existing)
    notes: list[str] = []

    for key, seed_row in candidate.items():
        current = existing.get(key)

        if current is None:
            merged[key] = seed_row
            continue

        current_source = current.get("source")

        if current_source in ("bulk_catalog", "model_card", "pricing_page"):
            # A really-fetched rate outranks a bundled one regardless of dates.
            notes.append(f"retained fetched {current_source} row for {key}")
            continue

        if current_source == "bundled_snapshot":
            current_version = current.get("snapshot_version")
            if current_version == SNAPSHOT_VERSION:
                # Same bundle already seeded; nothing to do.
                continue
            current_revision = SUPPORTED_PREDECESSOR_VERSIONS.get(current_version)
            if current_revision is None:
                # Unknown bundle version: retain and report rather than guess.
                notes.append(f"retained bundled row at unrecognized version {current_version!r} for {key}")
                continue
            if current_revision < BUNDLE_REVISION:
                merged[key] = seed_row
            else:
                notes.append(f"retained newer bundled revision {current_revision} for {key}")
            continue

        # An unrecognized source is not something to overwrite blindly.
        notes.append(f"retained row with unrecognized source {current_source!r} for {key}")

    return merged, notes


def _rows_equivalent(left: dict, right: dict) -> bool:
    """Do two rate rows carry the same pricing facts?

    Compares the pricing-relevant columns as `Decimal`, so `0.0022` read back from
    NUMERIC(14,10) as `Decimal('0.0022000000')` matches the seed's `'0.0022'`
    string. A string comparison would see those as different and republish an
    identical generation on every deploy, defeating idempotence.
    """
    from decimal import Decimal

    for column in (
        "input_price_per_1k_tokens",
        "output_price_per_1k_tokens",
        "cache_read_price_per_1k_tokens",
        "cache_write_price_per_1k_tokens",
        "cache_write_1h_price_per_1k_tokens",
    ):
        left_value = left.get(column)
        right_value = right.get(column)
        if left_value is None or right_value is None:
            # NULL means unpublished; it must match NULL exactly, never zero.
            if left_value is not right_value and (left_value is None) != (right_value is None):
                return False
            continue
        if Decimal(str(left_value)) != Decimal(str(right_value)):
            return False

    for column in ("max_input_tokens", "cache_write_policy", "source", "snapshot_version"):
        if left.get(column) != right.get(column):
            return False

    return True


def _sets_equivalent(left: dict[tuple, dict], right: dict[tuple, dict]) -> bool:
    if set(left) != set(right):
        return False
    return all(_rows_equivalent(left[key], right[key]) for key in left)


def _stored_content_hash(rows: dict[tuple, dict]) -> str:
    """Hash the complete published rows, including retained rates and provenance.

    The seed literal alone is not the generation content when convergence keeps
    existing fetched rows or adds previously published variants. Normalize DB
    Decimal/timestamp values to the same representation as the frozen strings.
    This remains a migration-local implementation, independent of runtime code.
    """
    import hashlib
    import json

    columns = (
        "model_id",
        "geography",
        "service_tier",
        "context_tier",
        "region",
        "max_input_tokens",
        "input_price_per_1k_tokens",
        "output_price_per_1k_tokens",
        "cache_read_price_per_1k_tokens",
        "cache_write_price_per_1k_tokens",
        "cache_write_1h_price_per_1k_tokens",
        "cache_write_policy",
        "source",
        "source_url",
        "source_content_sha256",
        "source_effective_at",
        "verified_at",
        "snapshot_version",
    )
    canonical = []
    for key in sorted(rows):
        row = rows[key]
        values = {}
        for column in columns:
            value = row.get(column)
            if column == "cache_write_1h_price_per_1k_tokens" and value is None:
                continue  # Frozen policy-one hash compatibility.
            if value is not None and column.endswith("_price_per_1k_tokens"):
                value = format(_as_rate(value).normalize(), "f")
            elif value is not None and column in ("source_effective_at", "verified_at"):
                value = _as_timestamp(value).astimezone(datetime.UTC).isoformat()
            values[column] = value
        canonical.append(values)
    # Frozen equivalent of the version-1 publication encoder. Do not import the
    # runtime encoder: a future runtime change must not rewrite this migration.
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _seed(connection) -> None:
    if connection.dialect.name != "postgresql":
        # The V2 schema is PostgreSQL-only (JSONB, identity, plpgsql triggers), so
        # 044 cannot have created it elsewhere and there is nothing to seed. Some
        # unit-test fixtures run the chain against SQLite; skipping is correct
        # there, and silently seeding nothing on a real PostgreSQL deployment is
        # not possible because that branch is unreachable.
        return

    candidate = _seed_candidate()
    active_generation, existing = _existing_active_rows(connection)
    flags = connection.execute(sa.text("SELECT refresh_paused, consumers_enabled FROM model_pricing_active WHERE singleton")).one()
    if flags.refresh_paused or not flags.consumers_enabled:
        print("070_opus55_pricing: operator pause/consumer disable preserved; seed deferred to an unpaused refresh")
        return
    merged, notes = _merge(candidate, existing)

    for note in notes:
        print(f"070_opus55_pricing: {note}")

    if active_generation is not None and _sets_equivalent(merged, existing):
        # Nothing would change. Publishing anyway would create a new generation on
        # every deploy and every retry, so this is where idempotence lives.
        print(f"070_opus55_pricing: active generation {active_generation} already matches the {SNAPSHOT_VERSION} seed; no new generation published")
        return

    required = sorted(set(REQUIRED_VARIANTS) | set(merged))
    generation_id = connection.execute(
        sa.text(
            """
            INSERT INTO model_pricing_generations
                (schema_version, policy_version, snapshot_version, status,
                 required_variants, content_sha256)
            VALUES (:schema_version, :policy_version, :snapshot_version, 'building',
                    CAST(:required_variants AS JSONB), :content_sha256)
            RETURNING generation_id
            """
        ),
        {
            "schema_version": SCHEMA_VERSION,
            "policy_version": POLICY_VERSION,
            "snapshot_version": SNAPSHOT_VERSION,
            "required_variants": _json_array(required),
            "content_sha256": _stored_content_hash(merged),
        },
    ).scalar_one()

    for key in sorted(merged):
        row = merged[key]
        connection.execute(
            sa.text(
                """
                INSERT INTO model_pricing_rates_v2
                    (generation_id, model_id, geography, service_tier, context_tier, region,
                     max_input_tokens, input_price_per_1k_tokens, output_price_per_1k_tokens,
                     cache_read_price_per_1k_tokens, cache_write_price_per_1k_tokens, cache_write_1h_price_per_1k_tokens,
                     cache_write_policy, source, source_url, source_content_sha256,
                     source_effective_at, verified_at, snapshot_version)
                VALUES
                    (:generation_id, :model_id, :geography, :service_tier, :context_tier, :region,
                     :max_input_tokens, :input_price_per_1k_tokens, :output_price_per_1k_tokens,
                     :cache_read_price_per_1k_tokens, :cache_write_price_per_1k_tokens, :cache_write_1h_price_per_1k_tokens,
                     :cache_write_policy, :source, :source_url, :source_content_sha256,
                     :source_effective_at, :verified_at, :snapshot_version)
                """
            ),
            {
                "generation_id": generation_id,
                "model_id": row["model_id"],
                "geography": row["geography"],
                "service_tier": row["service_tier"],
                "context_tier": row["context_tier"],
                "region": row["region"],
                "max_input_tokens": row["max_input_tokens"],
                # Bound as Decimal, never float: `float('0.0000264')` is not
                # exactly representable, and a float detour is precisely how a
                # published rate becomes a slightly wrong one.
                "input_price_per_1k_tokens": _as_rate(row["input_price_per_1k_tokens"]),
                "output_price_per_1k_tokens": _as_rate(row["output_price_per_1k_tokens"]),
                "cache_read_price_per_1k_tokens": _as_rate(row["cache_read_price_per_1k_tokens"]),
                "cache_write_price_per_1k_tokens": _as_rate(row["cache_write_price_per_1k_tokens"]),
                "cache_write_1h_price_per_1k_tokens": _as_rate(row.get("cache_write_1h_price_per_1k_tokens")),
                "cache_write_policy": row["cache_write_policy"],
                "source": row["source"],
                "source_url": row["source_url"],
                "source_content_sha256": row["source_content_sha256"],
                "source_effective_at": _as_timestamp(row["source_effective_at"]),
                "verified_at": _as_timestamp(row["verified_at"]),
                "snapshot_version": row["snapshot_version"],
            },
        )

    # Validate coverage BEFORE marking validated, so a generation that fails this
    # check never reaches a state the pointer would accept.
    inserted = {
        (r[0], r[1], r[2], r[3], r[4])
        for r in connection.execute(
            sa.text(
                "SELECT model_id, geography, service_tier, context_tier, region FROM model_pricing_rates_v2 WHERE generation_id = :generation_id"
            ),
            {"generation_id": generation_id},
        )
    }
    missing = sorted(set(required) - inserted)
    if missing:
        raise RuntimeError(f"pricing seed generation {generation_id} is missing {len(missing)} required variant key(s): {missing[:5]}")

    connection.execute(
        sa.text("UPDATE model_pricing_generations SET status='validated', validated_at=now() WHERE generation_id = :generation_id"),
        {"generation_id": generation_id},
    )

    # Activate without changing operator flags. 044's guard re-checks
    # validity and coverage here, so the pointer cannot move to an incomplete set
    # even if the check above were wrong.
    connection.execute(
        sa.text(
            """
            UPDATE model_pricing_active
               SET current_generation_id = :generation_id,
                   pointer_revision = pointer_revision + 1,
                   updated_at = now()
             WHERE singleton
            """
        ),
        {"generation_id": generation_id},
    )
    print(
        f"070_opus55_pricing: published generation {generation_id} "
        f"({len(merged)} variants, snapshot {SNAPSHOT_VERSION}) with consumer settings preserved"
    )


def _json_array(keys: Sequence[tuple[str, str, str, str, str]]) -> str:
    """Render variant keys as a JSON array of arrays, without importing json.

    The values are constrained model ids, regions and closed vocabularies from the
    literal above, so the only escaping this needs is for characters that cannot
    appear; the assertion makes that assumption explicit rather than implicit.
    """
    parts = []
    for key in keys:
        for element in key:
            if '"' in element or "\\" in element:
                raise ValueError(f"variant key element {element!r} needs JSON escaping; the seed literal should not contain quotes or backslashes")
        parts.append("[" + ",".join(f'"{element}"' for element in key) + "]")
    return "[" + ",".join(parts) + "]"


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        _seed(connection)


def downgrade():
    """Preserve immutable pricing history; rollback uses the guarded pointer."""
    pass
