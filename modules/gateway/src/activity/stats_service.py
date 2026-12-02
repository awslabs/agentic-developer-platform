"""Stats aggregation service — Issue #3630.

Composes DynamoDB time-bounded queries (user-index or tenant-index GSI) with
in-memory aggregation to produce dashboard stats. Reuses ActivityService's
DynamoDB access patterns (KeyConditionExpression, status filtering, graceful
degradation on missing GSI/table).

Design decisions:
- 10K item backstop on the accumulation loop (prevents unbounded reads).
- 60s in-process TTL cache keyed by (scope, id, days).
- Status filter: excludes no_op and webhook_received (same as Issue #1658).
- Active runs: items with non-terminal status.
- Graceful degradation: missing GSI/table → empty stats (never 500).
"""

import logging
import os
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from src.activity.liveness import (
    ABORTED_STATUS,
    ACTIVE_STALENESS_HOURS,
    ACTIVE_STATUSES,
    OBSERVED_TERMINAL_STATUSES,
    last_signal_at,
    within_staleness_window,
)
from src.activity.records import activity_record, current_activity_time, invocation_filter, invocation_topic
from src.activity.stats_schemas import (
    ActiveRun,
    DailyEntry,
    PersonaStats,
    RecentFailure,
    StatsResponse,
    TodayCounts,
    TopRepo,
)

logger = logging.getLogger("bedrockgateway.activity.stats")

# Default table name; overridden via env or constructor arg for testability.
_DEFAULT_TABLE_NAME = "adp-dev-webhook-events"

# Maximum items to accumulate from DDB (prevents unbounded reads).
_ITEM_BACKSTOP = 10_000

# In-progress statuses (non-terminal).
#
# Issue #4235: this used to be a local `{"in_progress"}` literal while
# `liveness.ACTIVE_STATUSES` said `{"in_progress", "webhook_received"}`. A stale
# `webhook_received` row therefore read `unverifiable` on its badge but
# contributed 0 to the operator-facing `stale_count` — two numbers on the same
# page disagreeing about one row. It is now an alias for the single definition in
# `liveness.py`; see that module for why the union is the behaviour-preserving
# direction (`_fetch_items` already excludes `webhook_received` at the DDB layer,
# so this widening does not change any count).
#
# Canonical source of the status value itself:
# modules/agent-factory/agent-worker-image/lib/invocation_status.py
# (writes "in_progress" when pod starts; see also #3696 for the vocabulary audit).
_ACTIVE_STATUSES = ACTIVE_STATUSES

# Terminal statuses. Issue #4187: an ALIAS for the single definition in
# `liveness.py`, exactly as `_ACTIVE_STATUSES` above became one in #4235.
#
# This was a local literal `{"complete", "failed", "rate_limited", "no_op"}` and
# it had already drifted: `rejected`, `blocked` and `skipped` were terminal to
# `liveness.py` and absent here. Adding a fifth status by hand-editing a second
# copy would just widen that gap, so the copy is gone. Kept under the private
# name because existing importers (and the vocabulary-drift tests) reference it.
_TERMINAL_STATUSES = OBSERVED_TERMINAL_STATUSES

# Staleness cutoff for active runs (hours). An in_progress run whose LAST SIGNAL
# is older than this is treated as orphaned (terminal status was never
# delivered). Issue #3696 tuned the value; issue #4235 moved it to `liveness.py`
# so the per-run verdict and this stale count share one constant. Kept as an
# alias because existing importers reference this name.
_ACTIVE_STALENESS_HOURS = ACTIVE_STALENESS_HOURS

# Statuses to exclude from stats (same as Issue #1658)
_NON_TRIGGERING_STATUSES = {"no_op", "webhook_received", "tool_denied"}

# Cache TTL in seconds
_CACHE_TTL_SECONDS = 60


def _get_table_name() -> str:
    return os.environ.get("WEBHOOK_EVENTS_TABLE", _DEFAULT_TABLE_NAME)


class _CacheEntry:
    """Simple TTL cache entry."""

    __slots__ = ("value", "expires_at")

    def __init__(self, value: StatsResponse, ttl: float):
        self.value = value
        self.expires_at = time.monotonic() + ttl


class StatsService:
    """Service for aggregating agent run statistics from DynamoDB."""

    def __init__(self, table_name: str | None = None, dynamodb_resource=None):
        """Initialize the stats service.

        Args:
            table_name: Override DynamoDB table name (for testing).
            dynamodb_resource: Override boto3 DynamoDB resource (for testing).
        """
        self._table_name = table_name or _get_table_name()
        self._dynamodb = dynamodb_resource or boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1"))
        self._table = self._dynamodb.Table(self._table_name)
        self._cache: dict[str, _CacheEntry] = {}

    def get_stats_by_user(self, user_id: str, days: int = 7, *, tenant_id: str | None = None) -> StatsResponse:
        """Get aggregated stats for a specific user.

        Issue #3705: Queries BOTH user-index (direct runs) and root-human-index
        (chain runs attributed to the user via root_human_id), merges with dedup
        on event_id, then aggregates. Falls back to user-index only if the
        root-human-index GSI is missing (deploy-order tolerance).

        Args:
            user_id: The canonical user_id (resolved from token).
            days: Number of days in the stats window (1-30).

        Returns:
            StatsResponse with aggregated dashboard data.
        """
        cache_key = f"user:{tenant_id}:{user_id}:{days}" if tenant_id is not None else f"user:{user_id}:{days}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        items = self._fetch_items_merged(user_id=user_id, days=days, tenant_id=tenant_id)
        result = self._aggregate(items, days)
        self._set_cached(cache_key, result)
        return result

    def get_stats_by_tenant(self, tenant_id: str, days: int = 7) -> StatsResponse:
        """Get aggregated stats for a tenant (org-wide).

        Args:
            tenant_id: The tenant/org ID.
            days: Number of days in the stats window (1-30).

        Returns:
            StatsResponse with aggregated dashboard data.
        """
        cache_key = f"tenant:{tenant_id}:{days}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        items = self._fetch_items(
            index_name="tenant-index",
            partition_key_name="tenant_id",
            partition_key_value=tenant_id,
            days=days,
        )
        result = self._aggregate(items, days)
        self._set_cached(cache_key, result)
        return result

    def _get_cached(self, key: str) -> StatsResponse | None:
        """Return cached result if within TTL, else None."""
        entry = self._cache.get(key)
        if entry and time.monotonic() < entry.expires_at:
            return entry.value
        # Expired or missing — evict
        self._cache.pop(key, None)
        return None

    def _set_cached(self, key: str, value: StatsResponse) -> None:
        """Store a result in the cache with TTL."""
        self._cache[key] = _CacheEntry(value, _CACHE_TTL_SECONDS)

    def _fetch_items_merged(self, *, user_id: str, days: int, tenant_id: str | None = None) -> list[dict]:
        """Fetch items from BOTH user-index and root-human-index, deduplicated.

        Issue #3705: Chain runs carry user_id=<bot> but root_human_id=<human>.
        To surface those in /me stats, we query both indexes for the same
        canonical user_id, then merge with dedup on event_id (a run where
        user_id == root_human_id == caller must not be double-counted).

        Falls back to user-index-only if root-human-index is missing (graceful
        degradation for deploy-order tolerance).
        """
        # Primary: direct runs (user_id = caller)
        user_items = self._fetch_items(
            index_name="user-index",
            partition_key_name="user_id",
            partition_key_value=user_id,
            days=days,
            tenant_id=tenant_id,
        )

        # Secondary: chain runs (root_human_id = caller)
        root_human_items = self._fetch_items(
            index_name="root-human-index",
            partition_key_name="root_human_id",
            partition_key_value=user_id,
            days=days,
            tenant_id=tenant_id,
        )

        # Merge with dedup on event_id (user_items take precedence)
        if not root_human_items:
            return user_items

        seen_ids: set[str] = set()
        merged: list[dict] = []
        for item in user_items:
            eid = item.get("event_id", "")
            if eid and eid not in seen_ids:
                seen_ids.add(eid)
                merged.append(item)
            elif not eid:
                merged.append(item)

        for item in root_human_items:
            eid = item.get("event_id", "")
            if eid and eid not in seen_ids:
                seen_ids.add(eid)
                merged.append(item)
            elif not eid:
                merged.append(item)

        return merged

    def _fetch_items(
        self,
        *,
        index_name: str,
        partition_key_name: str,
        partition_key_value: str,
        days: int,
        tenant_id: str | None = None,
    ) -> list[dict]:
        """Fetch all items from DDB within the time window.

        Semantics: days=N means the N calendar days ending today (UTC).
        For days=1, only today's items are returned (since = today 00:00 UTC).
        For days=7, items from the last 7 calendar days including today
        (since = 6 days ago at 00:00 UTC).

        Accumulates across pages up to _ITEM_BACKSTOP items. Applies status
        filter to exclude no_op and webhook_received. Uses KeyConditionExpression
        on the date sort key for time-bounding.
        """
        # Compute time window: days=N → (N-1) days before today at midnight UTC
        now = datetime.now(UTC)
        since = (now - timedelta(days=days - 1)).strftime("%Y-%m-%dT00:00:00Z")

        # Build KeyConditionExpression with date lower bound
        key_condition = Key(partition_key_name).eq(partition_key_value) & Key("arrived_at").between(since, current_activity_time())

        # Filter out non-triggering statuses
        filter_expression = invocation_filter() & ~Attr("status").is_in(list(_NON_TRIGGERING_STATUSES))
        if tenant_id is not None:
            filter_expression = filter_expression & Attr("tenant_id").eq(tenant_id)

        query_kwargs: dict = {
            "IndexName": index_name,
            "KeyConditionExpression": key_condition,
            "FilterExpression": filter_expression,
            "ScanIndexForward": False,  # newest first
            "Limit": 500,  # large page size for bulk accumulation
        }

        items: list[dict] = []
        scanned = 0
        pages = 0
        try:
            while scanned < _ITEM_BACKSTOP and pages < _ITEM_BACKSTOP // query_kwargs["Limit"]:
                response = self._table.query(**query_kwargs)
                pages += 1
                rows = response.get("Items", [])
                scanned += response.get("ScannedCount", len(rows))
                items.extend(item for item in rows if activity_record(item))
                lek = response.get("LastEvaluatedKey")
                if lek is None:
                    break
                query_kwargs["ExclusiveStartKey"] = lek
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in ("ValidationException", "ResourceNotFoundException"):
                logger.warning(
                    "DynamoDB query failed (likely missing GSI/table) — returning empty stats",
                    extra={"index_name": index_name, "error_code": error_code},
                )
                return []
            raise

        return items

    def _aggregate(self, items: list[dict], days: int) -> StatsResponse:
        """Aggregate raw DDB items into the stats response shape."""
        now = datetime.now(UTC)
        today_str = now.strftime("%Y-%m-%d")

        # Initialize containers
        active_runs: list[ActiveRun] = []
        stale_count = 0
        today_counts = TodayCounts()
        # Issue #3964: `aborted` is initialized here rather than only incremented,
        # because these dicts are splatted into `DailyEntry(**counts)` /
        # `PersonaStats(**counts)` below. A key present on some days and absent on
        # others would still validate (the field defaults to 0) but would make the
        # response shape vary by whether anything was aborted that day — a client
        # reading `entry.aborted` should not have to care.
        daily_map: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "completed": 0, "failed": 0, "aborted": 0})
        persona_map: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "completed": 0, "failed": 0, "aborted": 0})
        repo_counts: dict[str, int] = defaultdict(int)
        failures: list[RecentFailure] = []

        for item in items:
            status = item.get("status", "")
            arrived_at = item.get("arrived_at", "")
            persona = item.get("persona")
            repo = item.get("repo")
            invocation_id = item.get("event_id", "")

            # Extract date part from ISO timestamp
            date_part = arrived_at[:10] if len(arrived_at) >= 10 else ""

            # Issue #4235: freshness is dated from the run's LAST SIGNAL, not from
            # when it started. Computed once per item and shared with the
            # today.active branch below so the two cannot disagree. Uses the same
            # helpers as `compute_liveness`, which is what makes `stale_count`
            # agree with the per-run liveness badge on every row.
            is_fresh = within_staleness_window(
                last_signal_at(arrived_at, item.get("status_updated_at")),
                now,
            )

            # Active runs (non-terminal status) — exclude stale orphans (#3696)
            if status in _ACTIVE_STATUSES:
                if is_fresh:
                    active_runs.append(
                        ActiveRun(
                            invocation_id=invocation_id,
                            invoked_at=arrived_at,
                            persona=persona,
                            repo=repo,
                            topic=invocation_topic(item),
                        )
                    )
                else:
                    stale_count += 1

            # Today's counts
            if date_part == today_str:
                today_counts.total += 1
                if status == "complete":
                    today_counts.completed += 1
                elif status == "failed":
                    today_counts.failed += 1
                # Issue #3964: an `elif` on the SAME chain, deliberately. It is what
                # makes an aborted row contribute exactly once — to `total` and
                # `aborted` — and never also to `active`/`failed`/`completed`
                # (AC-A10). An independent `if` would be a second count on the same
                # row the moment any status matched two branches.
                elif status == ABORTED_STATUS:
                    today_counts.aborted += 1
                elif status in _ACTIVE_STATUSES and is_fresh:
                    today_counts.active += 1

            # Daily breakdown
            if date_part:
                daily_map[date_part]["total"] += 1
                if status == "complete":
                    daily_map[date_part]["completed"] += 1
                elif status == "failed":
                    daily_map[date_part]["failed"] += 1
                elif status == ABORTED_STATUS:
                    daily_map[date_part]["aborted"] += 1

            # Per-persona
            if persona:
                persona_map[persona]["total"] += 1
                if status == "complete":
                    persona_map[persona]["completed"] += 1
                elif status == "failed":
                    persona_map[persona]["failed"] += 1
                elif status == ABORTED_STATUS:
                    persona_map[persona]["aborted"] += 1

            # Repo counts
            if repo:
                repo_counts[repo] += 1

            # Recent failures (collect up to 10)
            if status == "failed" and len(failures) < 10:
                failures.append(
                    RecentFailure(
                        invocation_id=invocation_id,
                        invoked_at=arrived_at,
                        persona=persona,
                        repo=repo,
                        topic=invocation_topic(item),
                        error_message=item.get("error_message"),
                    )
                )

        # Build daily list sorted by date descending
        daily = sorted(
            [DailyEntry(date=d, **counts) for d, counts in daily_map.items()],
            key=lambda e: e.date,
            reverse=True,
        )

        # Build persona list sorted by total descending
        by_persona = sorted(
            [PersonaStats(persona=p, **counts) for p, counts in persona_map.items()],
            key=lambda e: e.total,
            reverse=True,
        )

        # Top repos (up to 10) sorted by count descending
        top_repos = sorted(
            [TopRepo(repo=r, total=c) for r, c in repo_counts.items()],
            key=lambda e: e.total,
            reverse=True,
        )[:10]

        return StatsResponse(
            window_days=days,
            active_runs=active_runs,
            stale_count=stale_count,
            today=today_counts,
            daily=daily,
            by_persona=by_persona,
            recent_failures=failures,
            top_repos=top_repos,
            spend=None,  # Cost enriched by route layer (cross-store pattern)
        )

    def get_run_ids(self, items: list[dict]) -> list[str]:
        """Extract invocation IDs from raw DDB items (for cost enrichment)."""
        return [item.get("event_id", "") for item in items if item.get("event_id")]
