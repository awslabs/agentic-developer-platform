import { ActivityScopeContext, useActivityScope } from '@/contexts/ActivityScopeContext';
import { TaskActivity } from '@/components/activity/TaskActivity';
import './AgentActivity.css';
/**
 * Agent Activity page — paginated list of agent invocations.
 *
 * Issue #1457: Phase 3 of Agent Activity rollout.
 * Issue #1461: Phase 6 — lineage (trigger badge + chain view).
 *
 * Key behaviors:
 * - Default view = "mine" (GET /me/agent-invocations)
 * - Admin toggle switches to "all" (GET /admin/agent-invocations)
 * - Cursor-based pagination via last_key (not offset)
 * - Empty page with non-null last_key is NOT end of results
 * - Status rendering with glyphs
 * - source_url → "repo#issue ↗" link (or "(no external link)")
 * - Relative date with absolute on hover
 * - Trigger badge: human/agent/bot indicator with parent link
 * - Chain view: click correlation chain to see indented tree
 */

import { useState, useCallback, useEffect, useMemo } from 'react';
import { useQuery, keepPreviousData } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { Alert, Button, Input, Select } from '@/components/ui';
import { TableSkeleton } from '@/components/LoadingScreen';
import { FilterChips } from '@/components/activity/FilterChips';
import { ActivityCardList } from '@/components/activity/ActivityCardList';
import { LivenessBadge } from '@/components/activity/LivenessBadge';
import { useRevalidatingFeaturesQuery } from '@/hooks/useFeatures';
import { LiveStreamLink } from '@/components/activity/LiveStreamLink';
import { useMediaQuery } from '@/hooks/useMediaQuery';
import type { ActiveFilter } from '@/components/activity/FilterChips';
import InvocationChain from '@/components/InvocationChain';
import { InvocationDetail } from '@/components/InvocationDetail';
import { LastUpdated } from '@/components/LastUpdated';
import { TranscriptViewer } from '@/components/TranscriptViewer';
import { usePermissions } from '@/hooks/usePermissions';
import { getMyInvocations, getMyChains, getAllInvocations, getMyInvocationDetail, getAdminInvocationDetail } from '@/services/activity';
import { formatRelativeTime, formatDateTime } from '@/utils/format';
// Issue #4207: CostBadge/ChainCostBadge each had their own copy of the 4/2-decimal
// split and the null policy. Formatting is shared now; these only style it.
// Issue #4400: and the badges themselves are shared, so the budget drill-down
// renders cost identically instead of adding a third styling of the same policy.
import { formatAmount } from '@/utils/cost';
import { CostBadge, ChainCostBadge } from '@/components/shared/CostBadge';
// Issue #4400: STATUS_CONFIG lived here and was copied into ActivityCard and
// InvocationDetail. One map now, with `compact`/`full` label variants.
import { describeStatus, statusLabel } from '@/utils/status';
import {
  describeSkipReason,
  skipReasonLabel,
  isNonRunStatus,
  NON_RUN_STATUSES,
} from '@/utils/skipReason';
import { LIVENESS_OPTIONS } from '@/utils/liveness';
import type {
  InvocationItem,
  InvocationStatus,
  InvocationChannel,
  InvocationQueryParams,
  TriggerKind,
  ChainSummary,
} from '@/types/activity';

/**
 * Issue #4020: the badge now carries the reason.
 *
 * A bare "✗ No-op" told the operator only that nothing ran, which is exactly
 * what they already knew. `title` puts the explanation one hover away without
 * widening the column, and the same text goes in an sr-only span so it is not
 * hover-only for keyboard and screen-reader users.
 */
function StatusBadge({ status, skipReason }: { status: InvocationStatus; skipReason?: string | null }) {
  const config = describeStatus(status);
  const reasonText = isNonRunStatus(status) ? skipReasonLabel(skipReason) : null;
  return (
    <span
      className={`activity-status-badge inline-flex items-center gap-1 font-medium text-sm ${config.colorClass}`}
      data-status={status}
      title={reasonText ? `${config.label}: ${reasonText}` : undefined}
    >
      <span aria-hidden="true">{config.glyph}</span>
      <span>{config.label}</span>
      {reasonText && <span className="sr-only">: {reasonText}</span>}
    </span>
  );
}

// ---------------------------------------------------------------------------
// Trigger badge rendering (Phase 6)
// ---------------------------------------------------------------------------

const TRIGGER_CONFIG: Record<TriggerKind, { label: string; colorClass: string; icon: string }> = {
  human: { label: 'Started by you', colorClass: 'text-green-700 dark:text-green-400 bg-green-50 dark:bg-green-900/20', icon: '👤' },
  agent: { label: 'Agent-triggered', colorClass: 'text-purple-700 dark:text-purple-400 bg-purple-50 dark:bg-purple-900/20', icon: '🤖' },
  bot: { label: 'Agent-initiated', colorClass: 'text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-900/20', icon: '⚙️' },
};

interface TriggerBadgeProps {
  item: InvocationItem;
  onViewChain?: (correlationId: string) => void;
}

function TriggerBadge({ item, onViewChain }: TriggerBadgeProps) {
  const activityScope = useActivityScope();
  const triggerKind: TriggerKind = item.trigger_kind || 'human';
  const config = TRIGGER_CONFIG[triggerKind];

  return (
    <div className="flex flex-col gap-1">
      <span
        className={`activity-trigger-badge inline-flex items-center gap-1 text-xs font-medium px-2 py-0.5 rounded-full ${config.colorClass}`}
        data-trigger-kind={triggerKind}
        data-testid={`trigger-badge-${triggerKind}`}
      >
        <span aria-hidden="true">{config.icon}</span>
        <span>{activityScope && triggerKind === 'human' ? 'Human-triggered' : config.label}</span>
      </span>
      {/* Show parent link for agent-triggered runs */}
      {triggerKind === 'agent' && item.triggered_by_topic && (
        <span className="text-xs text-gray-500 dark:text-gray-400 truncate max-w-[150px]">
          ← {item.triggered_by_topic}
        </span>
      )}
      {/* Chain link */}
      {item.correlation_id && onViewChain && (
        <button
          onClick={(e) => {
            e.stopPropagation(); // don't trigger the row's detail-open click
            onViewChain(item.correlation_id!);
          }}
          className="text-xs text-blue-600 dark:text-blue-400 hover:underline text-left"
          title="View invocation chain"
        >
          View chain
        </button>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Chain row component (Issue #1662)
// ---------------------------------------------------------------------------

interface ChainRowProps {
  chain: ChainSummary;
  isExpanded: boolean;
  onToggle: () => void;
  onDetailClick: (item: InvocationItem) => void;
  onNodeClick: (invocationId: string) => void;
  onTranscriptClick: (invocationId: string) => void;
  liveStreamEnabled?: boolean;
}

function ChainRow({ chain, isExpanded, onToggle, onDetailClick, onNodeClick, onTranscriptClick, liveStreamEnabled }: ChainRowProps) {
  const activityScope = useActivityScope();
  const { root } = chain;
  const isSingleton = chain.descendant_count === 0;

  return (
    <div className="activity-chain-row border-b border-gray-200 dark:border-gray-700 last:border-b-0">
      {/* Chain row header */}
      <div
        className="activity-chain-main flex items-center gap-3 px-6 py-4 hover:bg-gray-50 dark:hover:bg-gray-700 cursor-pointer"
        onClick={() => {
          if (isSingleton) {
            onDetailClick(root);
          } else {
            onToggle();
          }
        }}
      >
        {/* Expand/collapse arrow (only for multi-run chains) */}
        <span className="w-4 text-gray-400 dark:text-gray-500 text-sm flex-shrink-0">
          {!isSingleton && (
            <span aria-hidden="true">{isExpanded ? '▼' : '▶'}</span>
          )}
        </span>

        {/* Topic / issue link */}
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-sm text-gray-900 dark:text-white truncate font-medium">
              {root.topic || <span className="italic text-gray-400">untitled</span>}
            </span>
          </div>
          <div className="flex items-center gap-2 mt-0.5">
            {!isSingleton && (
              <span className="text-xs text-gray-500 dark:text-gray-400">
                {chain.descendant_count} run{chain.descendant_count !== 1 ? 's' : ''}
              </span>
            )}
            {root.source_url && (
              <a
                href={root.source_url}
                target="_blank"
                rel="noopener noreferrer"
                className="text-xs text-blue-600 dark:text-blue-400 hover:underline"
                onClick={(e) => e.stopPropagation()}
              >
                {root.repo && root.issue_number
                  ? `${root.repo}#${root.issue_number}`
                  : 'link'} ↗
              </a>
            )}
          </div>
        </div>

        {/* Persona */}
        <span className="text-xs text-gray-500 dark:text-gray-400 bg-gray-100 dark:bg-gray-700 px-2 py-0.5 rounded flex-shrink-0">
          {root.persona || root.channel || 'unknown'}
        </span>

        {/* Status */}
        <StatusBadge status={root.status} skipReason={root.skip_reason} />

        {root.channel === 'tool' && root.receipt_id && (
          <span className="text-xs font-mono text-gray-500 dark:text-gray-400">Receipt {root.receipt_id}</span>
        )}

        {/* Chain total cost */}
        <div className="flex-shrink-0 text-right min-w-[60px]">
          {root.channel === 'tool' ? <CostBadge item={root} /> : <ChainCostBadge cost={chain.chain_total_cost_usd} />}
        </div>

        <LiveStreamLink enabled={liveStreamEnabled} status={root.status} onOpen={() => onDetailClick(root)} />

        {/* Transcript link (Issue #3069) */}
        {root.transcript_key && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onTranscriptClick(root.invocation_id);
            }}
            className="text-xs text-blue-600 dark:text-blue-400 hover:underline flex-shrink-0"
            title="View full run transcript"
          >
            Transcript
          </button>
        )}

        {/* Time */}
        <span
          className="text-xs text-gray-400 dark:text-gray-500 whitespace-nowrap flex-shrink-0"
          title={formatDateTime(root.invoked_at)}
        >
          {formatRelativeTime(root.invoked_at)}
        </span>
      </div>

      {/* Expanded descendants */}
      {isExpanded && !isSingleton && (
        <div className="bg-gray-50 dark:bg-gray-900/50 border-t border-gray-100 dark:border-gray-700 px-6 py-2">
          {chain.descendants.map((desc) => {
            const descStatus = describeStatus(desc.status);
            return (
              <div key={desc.invocation_id} className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => onNodeClick(desc.invocation_id)}
                  className="w-full text-left flex items-center gap-2 py-2 px-3 rounded-md hover:bg-gray-100 dark:hover:bg-gray-700/50 transition-colors"
                >
                  <span className="text-gray-300 dark:text-gray-600 text-sm" aria-hidden="true">
                    └─
                  </span>
                  <span className={`${descStatus.colorClass} text-sm font-medium`} aria-hidden="true">
                    {descStatus.glyph}
                  </span>
                  <span className="text-sm text-gray-900 dark:text-white truncate flex-1">
                    {desc.topic || <span className="italic text-gray-400">untitled</span>}
                  </span>
                  {desc.total_cost_usd != null && (
                    <span className="text-xs text-gray-500 dark:text-gray-400 bg-gray-100 dark:bg-gray-700 px-1.5 py-0.5 rounded font-mono">
                      {formatAmount(desc.total_cost_usd)}
                    </span>
                  )}
                  {desc.transcript_key && (
                    <span
                      role="link"
                      tabIndex={0}
                      onClick={(e) => {
                        e.stopPropagation();
                        onTranscriptClick(desc.invocation_id);
                      }}
                      onKeyDown={(e) => { if (e.key === 'Enter') { e.stopPropagation(); onTranscriptClick(desc.invocation_id); } }}
                      className="text-xs text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                      title="View full run transcript"
                    >
                      Transcript
                    </span>
                  )}
                  {desc.persona && (
                    <span className="text-xs text-gray-500 dark:text-gray-400 bg-gray-100 dark:bg-gray-700 px-2 py-0.5 rounded">
                      {desc.persona}
                    </span>
                  )}
                  <span
                    className="text-xs text-gray-400 dark:text-gray-500 whitespace-nowrap"
                    title={formatDateTime(desc.invoked_at)}
                  >
                    {formatRelativeTime(desc.invoked_at)}
                  </span>
                </button>
                <LiveStreamLink enabled={liveStreamEnabled} status={desc.status} onOpen={() => {
                  void (activityScope ? getMyInvocationDetail(desc.invocation_id, activityScope) : getMyInvocationDetail(desc.invocation_id)).then(onDetailClick).catch(() => onNodeClick(desc.invocation_id));
                }} />
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Source link rendering
// ---------------------------------------------------------------------------

function SourceLink({ item }: { item: InvocationItem }) {
  if (item.source_url) {
    // Extract "repo#issue_number" label from GitHub URLs
    const label =
      item.repo && item.issue_number
        ? `${item.repo}#${item.issue_number}`
        : item.source_url;
    return (
      <a
        href={item.source_url}
        target="_blank"
        rel="noopener noreferrer"
        title={label}
        className="text-blue-600 hover:text-blue-800 dark:text-blue-400 dark:hover:text-blue-300 text-sm hover:underline"
      >
        {label} ↗
      </a>
    );
  }
  return <span className="text-gray-400 dark:text-gray-500 text-sm italic">(no external link)</span>;
}

// ---------------------------------------------------------------------------
// Filter options
// ---------------------------------------------------------------------------

const STATUS_OPTIONS = [
  { value: '', label: 'All statuses' },
  { value: 'webhook_received', label: 'Webhook recv' },
  { value: 'in_progress', label: 'In progress' },
  { value: 'complete', label: 'Complete' },
  { value: 'failed', label: 'Failed' },
  { value: 'rejected', label: 'Rejected' },
  { value: 'rate_limited', label: 'Rate limited' },
  { value: 'no_op', label: 'No-op' },
  // Issue #4020: filterable so an operator can answer "show me everything a
  // guard stopped" directly, instead of eyeballing the full event trail.
  { value: 'blocked', label: 'Blocked' },
  { value: 'skipped', label: 'Skipped' },
  // Issue #4187: filterable so "what did the spend caps stop?" is one click.
  { value: 'budget_stopped', label: 'Budget stopped' },
  { value: 'tool_authorized', label: 'Tool authorized' },
  { value: 'tool_denied', label: 'Tool not permitted' },
  // Issue #3964: filterable so "which runs did we stop on purpose?" is one click —
  // the question an operator asks when reconciling a spike in ended runs against
  // deliberate intervention rather than breakage (AC-A11).
  { value: 'aborted', label: 'Aborted' },
];

const CHANNEL_OPTIONS = [
  { value: '', label: 'All sources' },
  { value: 'github', label: 'GitHub' },
  { value: 'gitlab', label: 'GitLab' },
  { value: 'slack', label: 'Slack' },
  { value: 'api', label: 'API' },
  { value: 'manual', label: 'Manual' },
  { value: 'tool', label: 'Tool' },
];

const PERSONA_OPTIONS = [
  { value: '', label: 'All personas' },
  { value: 'developer', label: 'Developer' },
  { value: 'agent-codex-developer', label: 'Codex Developer' },
  { value: 'architect', label: 'Architect' },
  { value: 'reviewer', label: 'Reviewer' },
  { value: 'ops', label: 'Ops' },
];

// ---------------------------------------------------------------------------
// Main page component
// ---------------------------------------------------------------------------

export default function AgentActivity({ productId, projectId, readerKey }: { productId?: string; projectId?: string; readerKey?: string } = {}) {
  const scope = useMemo(() => productId && projectId ? { productId, projectId, readerKey } : undefined, [productId, projectId, readerKey]);
  return <ActivityScopeContext.Provider value={scope}><AgentActivityView key={`${readerKey ?? ''}:${productId ?? 'global'}:${projectId ?? ''}`} /></ActivityScopeContext.Provider>;
}

function AgentActivityView() {
  const activityScope = useActivityScope();
  const { isPlatformAdmin, isOrgAdmin } = usePermissions();
  const isAdmin = !activityScope && (isPlatformAdmin() || isOrgAdmin());

  // Issue #3770: Responsive layout — card view below lg breakpoint
  const explanationFlags = useRevalidatingFeaturesQuery();
  const liveStreamEnabled = !explanationFlags.isPending && !explanationFlags.isError && explanationFlags.data?.agent_explanations === true;
  const assistantEnabled = !explanationFlags.isPending && !explanationFlags.isError && explanationFlags.data?.assistant_ui === true;
  const isNarrowViewport = useMediaQuery('(max-width: 1023px)');

  // Issue #3632: URL query-param deep-linking
  const [searchParams] = useSearchParams();

  // View toggle: "mine" or "all" (admin only)
  const [viewMode, setViewMode] = useState<'mine' | 'all'>(() => isAdmin && searchParams.get('scope') === 'all' ? 'all' : 'mine');

  // Issue #1662: Group-by toggle: "run" (flat) or "chain" (grouped)
  // Issue #3723 follow-up: a status filter in the URL (dashboard tile click)
  // lands on the flat run view — chain grouping filters by ROOT status, so a
  // chain whose root completed hides an in-progress child and the count would
  // disagree with the tile that was clicked.
  const [groupBy, setGroupBy] = useState<'run' | 'chain'>(() => {
    const paramStatus = searchParams.get('status');
    const validStatus = paramStatus && STATUS_OPTIONS.some((opt) => opt.value === paramStatus);
    return activityScope || validStatus || searchParams.get('view') === 'runs' ? 'run' : 'chain';
  });

  // Chain row expand/collapse state (issue #1662)
  const [expandedChains, setExpandedChains] = useState<Set<string>>(new Set());

  // Chain view state
  const [activeChainId, setActiveChainId] = useState<string | null>(null);
  const [chainHighlightId, setChainHighlightId] = useState<string | undefined>(undefined);

  // Detail modal state (#1653): the selected run to show in the detail panel
  const [detailItem, setDetailItem] = useState<InvocationItem | null>(null);

  // Issue #3069: Transcript viewer state
  const [transcriptInvocationId, setTranscriptInvocationId] = useState<string | null>(null);

  // Filters — Issue #3632: initialize from URL query params if present
  const [statusFilter, setStatusFilter] = useState(() => {
    const paramStatus = searchParams.get('status');
    if (paramStatus && STATUS_OPTIONS.some((opt) => opt.value === paramStatus)) {
      return paramStatus;
    }
    return '';
  });
  const [channelFilter, setChannelFilter] = useState('');
  const [personaFilter, setPersonaFilter] = useState('');
  /**
   * Issue #4176: liveness filter.
   *
   * Applied CLIENT-SIDE to the current page, unlike every other filter here.
   * `liveness` is derived at serialization time and is not stored, so there is
   * no DynamoDB attribute to build a FilterExpression against — the backend
   * cannot filter on it. Narrowing the page in the browser is therefore the
   * honest implementation; the UI says "on this page" so the operator is not
   * misled into reading it as a fleet-wide query.
   */
  const [livenessFilter, setLivenessFilter] = useState('');
  const [startDate, setStartDate] = useState(() => {
    const paramSince = searchParams.get('since');
    if (paramSince === 'today') {
      return new Date().toISOString().split('T')[0];
    }
    // Issue #3771: Support YYYY-MM-DD date values from trend strip navigation
    if (paramSince && /^\d{4}-\d{2}-\d{2}$/.test(paramSince)) {
      return paramSince;
    }
    return '';
  });
  const [endDate, setEndDate] = useState(() => {
    // Issue #3771: Read `until` URL param for day-click navigation from trend strip
    const paramUntil = searchParams.get('until');
    if (paramUntil && /^\d{4}-\d{2}-\d{2}$/.test(paramUntil)) {
      return paramUntil;
    }
    return '';
  });

  // Issue #1658: "Show all events" toggle — when off (default), non-triggering
  // statuses (no_op, webhook_received) are hidden from the board.
  const [showAllEvents, setShowAllEvents] = useState(false);

  // Cursor-based pagination state
  const [cursorStack, setCursorStack] = useState<string[]>([]);
  const [currentCursor, setCurrentCursor] = useState<string | undefined>(undefined);

  // Issue #3632: Deep-link — auto-open detail modal when ?id= param is present.
  // Fetches the invocation detail on mount; silently ignores 404/errors.
  useEffect(() => {
    // Story cards link descendants through the authorized chain. A child may
    // lack direct user attribution even though its parent belongs to the caller.
    const deepLinkChain = searchParams.get('chain');
    if (deepLinkChain) {
      setActiveChainId(deepLinkChain);
      setChainHighlightId(searchParams.get('highlight') || undefined);
      return;
    }
    const deepLinkId = searchParams.get('id');
    if (!deepLinkId) return;

    let cancelled = false;
    (activityScope ? getMyInvocationDetail(deepLinkId, activityScope)
      : isAdmin && searchParams.get('scope') === 'all' ? getAdminInvocationDetail(deepLinkId) : getMyInvocationDetail(deepLinkId))
      .then((item) => {
        if (!cancelled) {
          setDetailItem(item);
        }
      })
      .catch(() => {
        // Silently ignore — invocation not found or not owned by user (404)
      });

    return () => {
      cancelled = true;
    };
  }, [searchParams, activityScope, isAdmin]);

  // Build query params
  // Issue #1658: include_non_triggering=true tells the backend to include
  // no_op and webhook_received rows. We send it when:
  // - showAllEvents toggle is on (user wants the full trail), OR
  // - the selected status IS itself a non-triggering status (user explicitly
  //   wants to filter BY no_op/webhook_received).
  // Issue #3723: A normal status filter (in_progress/complete/failed) must NOT
  // set include_non_triggering — otherwise chain descendants are unfiltered,
  // causing phantom children (the dashboard tile click sends ?status=in_progress).
  // Issue #4020: `blocked` and `skipped` join no_op as non-runs. Composed from
  // the shared NON_RUN_STATUSES rather than re-listed, so this stays in step with
  // the backend's NON_TRIGGERING_STATUSES — a drift here would leave the operator
  // filtering by a status the board then refuses to fetch.
  const NON_TRIGGERING_STATUSES: InvocationStatus[] = ['webhook_received', ...NON_RUN_STATUSES];
  const shouldIncludeNonTriggering = showAllEvents ||
    (statusFilter ? NON_TRIGGERING_STATUSES.includes(statusFilter as InvocationStatus) : false);
  const queryParams: InvocationQueryParams = {
    status: (statusFilter || undefined) as InvocationStatus | undefined,
    channel: (channelFilter || undefined) as InvocationChannel | undefined,
    persona: personaFilter || undefined,
    since: startDate || undefined,
    until: endDate || undefined,
    page_size: 20,
    last_key: currentCursor,
    include_non_triggering: shouldIncludeNonTriggering ? true : undefined,
  };

  // Issue #1662: Choose fetch function based on view mode + group-by
  const isChainView = groupBy === 'chain' && viewMode === 'mine';
  const flatFetchFn = viewMode === 'all' && isAdmin ? getAllInvocations : getMyInvocations;

  // Issue #4022: shared polling options. This page was the only list view in
  // the app with no refresh path, so users watching a live run saw a static
  // page and assumed the workflow had stalled.
  // - 30 s matches PlatformDashboard's fastest tile.
  // - `refetchIntervalInBackground` is left at its `false` default, so hidden
  //   tabs do not poll.
  // - `refetchOnWindowFocus: 'always'` rather than a per-page `staleTime: 0`:
  //   the global 5-minute staleTime (main.tsx) would otherwise suppress
  //   focus-refetch, and `'always'` expresses that intent without making
  //   every remount/key-change a guaranteed network hit.
  // - `placeholderData` keeps the previous page on screen across a tick
  //   instead of blanking the table. NOTE: `keepPreviousData` must be the
  //   named v5 import — the v4 `keepPreviousData: true` boolean is a silent
  //   no-op on the pinned 5.62.0. It also makes `data` never `undefined`
  //   mid-fetch, which is why the paginators gate on `isPlaceholderData`
  //   below (see `isPageTransitioning`).
  const POLL_OPTIONS = {
    refetchInterval: 30_000,
    refetchOnWindowFocus: 'always',
    placeholderData: keepPreviousData,
    ...(activityScope ? { staleTime: 0, gcTime: 0 } : {}),
  } as const;

  // Flat list query (active when NOT in chain view)
  const flatQuery = useQuery({
    queryKey: ['agent-activity', activityScope, viewMode, 'runs', queryParams],
    queryFn: () => activityScope ? getMyInvocations(queryParams, activityScope) : flatFetchFn(queryParams),
    enabled: !isChainView,
    ...POLL_OPTIONS,
  });

  // Chain list query (active when in chain view)
  const chainQuery = useQuery({
    queryKey: ['agent-activity', activityScope, viewMode, 'chains', queryParams],
    queryFn: () => activityScope ? getMyChains(queryParams, activityScope) : getMyChains(queryParams),
    enabled: isChainView,
    ...POLL_OPTIONS,
  });

  // Unified state from whichever query is active
  const data = isChainView ? chainQuery.data : flatQuery.data;
  const isLoading = isChainView ? chainQuery.isLoading : flatQuery.isLoading;
  const error = isChainView ? chainQuery.error : flatQuery.error;
  const refetch = isChainView ? chainQuery.refetch : flatQuery.refetch;
  const isFetching = isChainView ? chainQuery.isFetching : flatQuery.isFetching;
  const dataUpdatedAt = isChainView ? chainQuery.dataUpdatedAt : flatQuery.dataUpdatedAt;

  useEffect(() => {
    if (activityScope && error) {
      setDetailItem(null); setActiveChainId(null); setTranscriptInvocationId(null);
    }
  }, [activityScope, error]);

  const detailInvocationId = detailItem?.invocation_id;
  useEffect(() => {
    if (!activityScope || !detailInvocationId) return;
    let active = true;
    const id = detailInvocationId;
    const refresh = () => getMyInvocationDetail(id, activityScope).then(item => {
      if (active) setDetailItem(item);
    }).catch(() => { if (active) setDetailItem(null); });
    void refresh();
    const timer = setInterval(() => void refresh(), 30_000);
    return () => { active = false; clearInterval(timer); };
  }, [activityScope, detailInvocationId]);

  // Issue #4022: with `placeholderData` in play, `data` is never `undefined`
  // during a cursor change — it holds the PREVIOUS page, so `data.last_key` is
  // a stale cursor until the new page lands. Before this flag, `hasNextPage`
  // being false mid-fetch (because `data` was undefined) was the only thing
  // stopping a double-click on Next from pushing two entries onto
  // `cursorStack` while advancing a single page. Every paginator control gates
  // on this so that guard survives.
  const isPageTransitioning = isChainView
    ? chainQuery.isPlaceholderData
    : flatQuery.isPlaceholderData;

  // Pagination handlers
  const handleNextPage = useCallback(() => {
    if (data?.last_key) {
      setCursorStack((prev) => [...prev, currentCursor ?? '']);
      setCurrentCursor(data.last_key);
    }
  }, [data?.last_key, currentCursor]);

  const handlePrevPage = useCallback(() => {
    setCursorStack((prev) => {
      const newStack = [...prev];
      const prevCursor = newStack.pop();
      setCurrentCursor(prevCursor || undefined);
      return newStack;
    });
  }, []);

  // Reset pagination when filters or view mode change
  const resetPagination = useCallback(() => {
    setCursorStack([]);
    setCurrentCursor(undefined);
  }, []);

  const handleViewModeChange = useCallback(
    (mode: 'mine' | 'all') => {
      setViewMode(mode);
      resetPagination();
    },
    [resetPagination],
  );

  const handleStatusChange = useCallback(
    (e: React.ChangeEvent<HTMLSelectElement>) => {
      setStatusFilter(e.target.value);
      resetPagination();
    },
    [resetPagination],
  );

  const handleChannelChange = useCallback(
    (e: React.ChangeEvent<HTMLSelectElement>) => {
      setChannelFilter(e.target.value);
      resetPagination();
    },
    [resetPagination],
  );

  const handlePersonaChange = useCallback(
    (e: React.ChangeEvent<HTMLSelectElement>) => {
      setPersonaFilter(e.target.value);
      resetPagination();
    },
    [resetPagination],
  );

  // Issue #4176: liveness filter. No resetPagination — unlike the server-side
  // filters this only narrows the page already in hand, so the cursor stack
  // stays valid and discarding it would needlessly send the operator back to
  // page 1.
  const handleLivenessChange = useCallback((e: React.ChangeEvent<HTMLSelectElement>) => {
    setLivenessFilter(e.target.value);
  }, []);

  const handleStartDateChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      setStartDate(e.target.value);
      resetPagination();
    },
    [resetPagination],
  );

  const handleEndDateChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      setEndDate(e.target.value);
      resetPagination();
    },
    [resetPagination],
  );

  // Issue #1658: "Show all events" toggle handler
  const handleShowAllEventsChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      setShowAllEvents(e.target.checked);
      resetPagination();
    },
    [resetPagination],
  );

  // Issue #1662: Group-by toggle handler
  const handleGroupByChange = useCallback(
    (mode: 'run' | 'chain') => {
      setGroupBy(mode);
      setExpandedChains(new Set());
      resetPagination();
    },
    [resetPagination],
  );

  // Issue #1662: Chain expand/collapse handler
  const toggleChainExpand = useCallback((chainId: string) => {
    setExpandedChains((prev) => {
      const next = new Set(prev);
      if (next.has(chainId)) {
        next.delete(chainId);
      } else {
        next.add(chainId);
      }
      return next;
    });
  }, []);

  // Chain view handler
  const handleViewChain = useCallback((correlationId: string, invocationId?: string) => {
    setActiveChainId(correlationId);
    setChainHighlightId(invocationId);
  }, []);

  const handleCloseChain = useCallback(() => {
    setActiveChainId(null);
    setChainHighlightId(undefined);
  }, []);

  // Determine pagination state (works for both flat and chain responses)
  const responseLastKey = data?.last_key ?? null;
  const hasNextPage = responseLastKey != null;
  const hasPrevPage = cursorStack.length > 0;
  const pageNumber = cursorStack.length + 1;

  // Issue #1662: Derive typed data from whichever query is active
  const chainData = isChainView ? chainQuery.data : undefined;
  const rawFlatData = !isChainView ? flatQuery.data : undefined;

  /**
   * Issue #4176: narrow the page by liveness verdict.
   *
   * Applied here, once, so every downstream consumer (table, card list, empty
   * states, the deep-link lookup) sees the same set — filtering at each render
   * site would let them disagree about whether the page is empty.
   *
   * Client-side by necessity: `liveness` is derived at serialization time and
   * never persisted, so there is no DynamoDB attribute for the backend to filter
   * on. Rows lacking a verdict (pre-#4176) are excluded whenever a specific
   * verdict is requested — an unknown verdict is not a match for any of them.
   */
  const flatData = useMemo(() => {
    if (!rawFlatData || !livenessFilter) return rawFlatData;
    return {
      ...rawFlatData,
      items: rawFlatData.items.filter((item: InvocationItem) => item.liveness === livenessFilter),
    };
  }, [rawFlatData, livenessFilter]);

  // Issue #3768: Derive active filter chips for visual indication
  const activeFilters: ActiveFilter[] = useMemo(() => {
    const chips: ActiveFilter[] = [];
    if (statusFilter) {
      const opt = STATUS_OPTIONS.find((o) => o.value === statusFilter);
      chips.push({ key: 'status', label: 'Status', displayValue: opt?.label ?? statusFilter });
    }
    if (channelFilter) {
      const opt = CHANNEL_OPTIONS.find((o) => o.value === channelFilter);
      chips.push({ key: 'channel', label: 'Source', displayValue: opt?.label ?? channelFilter });
    }
    if (personaFilter) {
      const opt = PERSONA_OPTIONS.find((o) => o.value === personaFilter);
      chips.push({ key: 'persona', label: 'Persona', displayValue: opt?.label ?? personaFilter });
    }
    // Issue #4176: the chip says "on this page" because this filter, alone among
    // these, is client-side — the operator must not read a narrowed page as a
    // fleet-wide answer.
    if (livenessFilter) {
      const opt = LIVENESS_OPTIONS.find((o) => o.value === livenessFilter);
      chips.push({
        key: 'liveness',
        label: 'Liveness (this page)',
        displayValue: opt?.label ?? livenessFilter,
      });
    }
    if (startDate) {
      chips.push({ key: 'startDate', label: 'Since', displayValue: startDate });
    }
    if (endDate) {
      chips.push({ key: 'endDate', label: 'Until', displayValue: endDate });
    }
    return chips;
  }, [statusFilter, channelFilter, personaFilter, livenessFilter, startDate, endDate]);

  const handleRemoveFilter = useCallback(
    (key: string) => {
      switch (key) {
        case 'status':
          setStatusFilter('');
          break;
        case 'channel':
          setChannelFilter('');
          break;
        case 'persona':
          setPersonaFilter('');
          break;
        // Issue #4176
        case 'liveness':
          setLivenessFilter('');
          break;
        case 'startDate':
          setStartDate('');
          break;
        case 'endDate':
          setEndDate('');
          break;
      }
      resetPagination();
    },
    [resetPagination],
  );

  const handleClearAllFilters = useCallback(() => {
    setStatusFilter('');
    setChannelFilter('');
    setPersonaFilter('');
    setLivenessFilter('');
    setStartDate('');
    setEndDate('');
    resetPagination();
  }, [resetPagination]);

  return (
    <div className="blueprint-activity space-y-4">
      {/* Header + view toggle */}
      <div className="activity-header flex items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 dark:text-white">
            Agent Activity
          </h1>
          <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
            {activityScope ? 'Runs in this project, shared with the current product team.' : viewMode === 'mine'
              ? <>Every run, filterable — summarized on your{' '}
                  <Link
                    to="/runs"
                    className="text-primary-600 dark:text-primary-400 hover:underline"
                  >
                    Dashboard
                  </Link>
                </>
              : 'All agent runs (admin view)'}
          </p>
        </div>

        <div className="activity-header-actions flex items-center gap-3">
          {/* Issue #4022: freshness caption — makes the 30 s poll visible */}
          <LastUpdated dataUpdatedAt={dataUpdatedAt} isFetching={isFetching} />

          {/* Issue #1662: Group-by toggle (by run / by chain) */}
          {viewMode === 'mine' && (
            <div className="activity-segmented flex gap-1 bg-gray-100 dark:bg-gray-800 rounded-lg p-1" role="tablist" aria-label="Group by">
              <button
                role="tab"
                aria-selected={groupBy === 'chain'}
                onClick={() => handleGroupByChange('chain')}
                className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors ${
                  groupBy === 'chain'
                    ? 'bg-white dark:bg-gray-700 text-gray-900 dark:text-white shadow-sm'
                    : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white'
                }`}
              >
                By chain
              </button>
              <button
                role="tab"
                aria-selected={groupBy === 'run'}
                onClick={() => handleGroupByChange('run')}
                className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors ${
                  groupBy === 'run'
                    ? 'bg-white dark:bg-gray-700 text-gray-900 dark:text-white shadow-sm'
                    : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white'
                }`}
              >
                By run
              </button>
            </div>
          )}

          {isAdmin && (
            <div className="activity-segmented flex gap-1 bg-gray-100 dark:bg-gray-800 rounded-lg p-1" role="tablist" aria-label="View scope">
              <button
                role="tab"
                aria-selected={viewMode === 'mine'}
                onClick={() => handleViewModeChange('mine')}
                className={`px-4 py-2 rounded-md text-sm font-medium transition-colors ${
                  viewMode === 'mine'
                    ? 'bg-white dark:bg-gray-700 text-gray-900 dark:text-white shadow-sm'
                    : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white'
                }`}
              >
                Mine
              </button>
              <button
                role="tab"
                aria-selected={viewMode === 'all'}
                onClick={() => handleViewModeChange('all')}
                className={`px-4 py-2 rounded-md text-sm font-medium transition-colors ${
                  viewMode === 'all'
                    ? 'bg-white dark:bg-gray-700 text-gray-900 dark:text-white shadow-sm'
                    : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white'
                }`}
              >
                All (Admin)
              </button>
            </div>
          )}
        </div>
      </div>

      {!activityScope && viewMode === 'mine' && <TaskActivity onOpen={setDetailItem} />}

      {/* Filters */}
      <div className="blueprint-card activity-filters bg-white dark:bg-gray-800 rounded-lg shadow p-4">
        <div className="activity-filter-grid grid grid-cols-1 md:grid-cols-3 lg:grid-cols-6 gap-4">
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Status
            </label>
            <Select
              value={statusFilter}
              onChange={handleStatusChange}
              options={STATUS_OPTIONS}
              aria-label="Filter by status"
            />
          </div>
          {/* Issue #4176: liveness filter — only offered on the flat run view.
              The verdict is per-run and derived; chain grouping filters by ROOT,
              so offering it there would silently hide chains whose root is fine
              but whose child is the unverifiable one. */}
          {!isChainView && (
            <div>
              <label
                className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1"
                title="Derived per run: live (recent signal), unverifiable (no signal and no observed ending), exited (ending observed)."
              >
                Liveness
              </label>
              <Select
                value={livenessFilter}
                onChange={handleLivenessChange}
                options={LIVENESS_OPTIONS}
                aria-label="Filter by liveness verdict (applies to this page only)"
              />
            </div>
          )}
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Source
            </label>
            <Select
              value={channelFilter}
              onChange={handleChannelChange}
              options={CHANNEL_OPTIONS}
              aria-label="Filter by source"
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Persona
            </label>
            <Select
              value={personaFilter}
              onChange={handlePersonaChange}
              options={PERSONA_OPTIONS}
              aria-label="Filter by persona"
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Start Date
            </label>
            <Input
              type="date"
              value={startDate}
              onChange={handleStartDateChange}
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              End Date
            </label>
            <Input
              type="date"
              value={endDate}
              onChange={handleEndDateChange}
            />
          </div>
        </div>
        {/* Issue #1658: Show all events toggle */}
        <div className="activity-all-events mt-3 pt-3 border-t border-gray-200 dark:border-gray-700">
          <label className="inline-flex items-center gap-2 cursor-pointer text-sm text-gray-700 dark:text-gray-300">
            <input
              type="checkbox"
              checked={showAllEvents}
              onChange={handleShowAllEventsChange}
              className="rounded border-gray-300 dark:border-gray-600 text-blue-600 focus:ring-blue-500"
            />
            Show all events
            <span className="text-gray-500 dark:text-gray-400 text-xs">
              (include no-op &amp; webhook-received)
            </span>
          </label>
        </div>
      </div>

      {/* Issue #3768: Active filter chips */}
      <FilterChips
        filters={activeFilters}
        onRemove={handleRemoveFilter}
        onClearAll={handleClearAllFilters}
      />

      {activityScope && isChainView && <p className="text-sm text-gray-500">Grouped by chain on this page. Open a chain to see its recorded runs in this project.</p>}
      {/* Chain view (shown when a chain is selected) */}
      {activeChainId && (
        <InvocationChain
          correlationId={activeChainId}
          isAdmin={viewMode === 'all' && isAdmin}
          highlightInvocationId={chainHighlightId}
          includeNonTriggering={showAllEvents}
          onClose={handleCloseChain}
          onNodeClick={(invocationId) => {
            // Open the detail modal for a clicked chain node. The node may not
            // be on the current list page, so find it in the loaded items;
            // if absent, the modal fetches by id is out of scope here — fall
            // back to highlighting it in the chain.
            const found = flatData?.items.find((i: InvocationItem) => i.invocation_id === invocationId);
            if (found) setDetailItem(found);
            else if (activityScope) void getMyInvocationDetail(invocationId, activityScope).then(setDetailItem).catch(() => setChainHighlightId(invocationId));
            else setChainHighlightId(invocationId);
          }}
        />
      )}

      {/* Run detail modal (#1653) — opened by clicking a list row or chain node */}
      <InvocationDetail
        item={detailItem}
        isOpen={detailItem !== null}
        onClose={() => setDetailItem(null)}
        assistantHref={!activityScope && assistantEnabled && viewMode === 'mine' && detailItem ? `/assistant/activity/${encodeURIComponent(detailItem.invocation_id)}` : undefined}
        isAdmin={viewMode === 'all' && isAdmin}
        /*
          Issue #3966: re-read the open run after a live control command.

          `detailItem` is a snapshot taken when the row was clicked, so a
          pause/resume/abort would otherwise leave the modal's status row
          contradicting the control panel beside it. Failures are ignored on
          purpose: the panel already reports the command's own outcome, and a
          refresh error is not evidence about the command.
        */
        onRefreshItem={() => {
          const openId = detailItem?.invocation_id;
          if (!openId) return;
          (activityScope ? getMyInvocationDetail(openId, activityScope) : getMyInvocationDetail(openId))
            .then((item) => {
              // Only apply if the same run is still open — the operator may have
              // closed or switched runs while this was in flight.
              setDetailItem((current) =>
                current && current.invocation_id === openId ? item : current,
              );
            })
            .catch(() => {});
        }}
      />

      {/* Issue #3069: Transcript viewer — opened from table row transcript links */}
      <TranscriptViewer
        invocationId={transcriptInvocationId}
        isOpen={transcriptInvocationId !== null}
        onClose={() => setTranscriptInvocationId(null)}
        isAdmin={viewMode === 'all' && isAdmin}
      />

      {/* Error state */}
      {error && (
        <Alert variant="error" title="Failed to load agent activity">
          <div className="flex items-center justify-between">
            <span>
              {error instanceof Error ? error.message : 'An unexpected error occurred'}
            </span>
            <Button variant="outline" size="sm" onClick={() => refetch()}>
              Retry
            </Button>
          </div>
        </Alert>
      )}

      {/* Table / Chain list */}
      {!error && (
        <div className="blueprint-card activity-results bg-white dark:bg-gray-800 rounded-lg shadow overflow-hidden">
          {isLoading ? (
            <TableSkeleton rows={10} />
          ) : isChainView && chainData && chainData.chains.length > 0 ? (
            /* Issue #1662: Chain-grouped view */
            <>
              <div>
                {chainData.chains.map((chain: ChainSummary) => (
                  <ChainRow
                    key={chain.chain_id}
                    chain={chain}
                    liveStreamEnabled={liveStreamEnabled}
                    isExpanded={expandedChains.has(chain.chain_id)}
                    onToggle={() => toggleChainExpand(chain.chain_id)}
                    onDetailClick={(item) => setDetailItem(item)}
                    onNodeClick={(invocationId) => {
                      // Try to find the root or descendant to show detail
                      const chainMatch = chainData.chains.find(
                        (c: ChainSummary) => c.root.invocation_id === invocationId ||
                          c.descendants.some((d) => d.invocation_id === invocationId)
                      );
                      if (chainMatch?.root.invocation_id === invocationId) {
                        setDetailItem(chainMatch.root);
                      } else {
                        // For descendants, open the chain view to show context
                        const parentChain = chainData.chains.find(
                          (c: ChainSummary) => c.descendants.some((d) => d.invocation_id === invocationId)
                        );
                        if (parentChain) {
                          handleViewChain(parentChain.chain_id, invocationId);
                        }
                      }
                    }}
                    onTranscriptClick={(invocationId) => setTranscriptInvocationId(invocationId)}
                  />
                ))}
              </div>

              {/* Pagination */}
              <div className="activity-pagination px-6 py-4 border-t border-gray-200 dark:border-gray-700 flex items-center justify-between">
                <div className="text-sm text-gray-500 dark:text-gray-400">
                  Page {pageNumber}
                </div>
                <div className="flex gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={!hasPrevPage || isPageTransitioning}
                    onClick={handlePrevPage}
                  >
                    Previous
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={!hasNextPage || isPageTransitioning}
                    onClick={handleNextPage}
                  >
                    Next
                  </Button>
                </div>
              </div>
            </>
          ) : !isChainView && flatData && flatData.items.length > 0 ? (
            /* Flat list view (existing) */
            <>
              {isNarrowViewport ? (
                /* Card layout for narrow viewports (<1024px) — Issue #3770 */
                <ActivityCardList
                  items={flatData.items}
                  liveStreamEnabled={liveStreamEnabled}
                  onDetailClick={(item) => setDetailItem(item)}
                  onTranscriptClick={(id) => setTranscriptInvocationId(id)}
                />
              ) : (
              /* Table layout for wide viewports (>=1024px) */
              <div className="overflow-x-auto">
                <table className="activity-table min-w-full divide-y divide-gray-200 dark:divide-gray-700">
                  <thead className="bg-gray-50 dark:bg-gray-900">
                    <tr>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Date
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Trigger
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Event Source
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Status
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Topic
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Summary
                      </th>
                      <th className="px-6 py-3 text-right text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Cost
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Link
                      </th>
                      <th className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase tracking-wider">
                        Transcript
                      </th>
                    </tr>
                  </thead>
                  <tbody className="bg-white dark:bg-gray-800 divide-y divide-gray-200 dark:divide-gray-700">
                    {flatData.items.map((item: InvocationItem) => (
                      <tr
                        key={item.invocation_id}
                        className="hover:bg-gray-50 dark:hover:bg-gray-700 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-2"
                        tabIndex={0}
                        onClick={() => setDetailItem(item)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault();
                            setDetailItem(item);
                          }
                        }}
                        aria-label={`Run: ${item.topic || 'untitled'}, Status: ${statusLabel(item.status)}, ${formatRelativeTime(item.invoked_at)}`}
                      >
                        <td
                          className="px-6 py-4 whitespace-nowrap text-sm text-gray-900 dark:text-white"
                          title={formatDateTime(item.invoked_at)}
                        >
                          {formatRelativeTime(item.invoked_at)}
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap">
                          <TriggerBadge
                            item={item}
                            onViewChain={(cid) => handleViewChain(cid, item.invocation_id)}
                          />
                        </td>
                        <td className="activity-source px-6 py-4 whitespace-nowrap text-sm text-gray-500 dark:text-gray-400">
                          <span className="capitalize">{item.channel}</span>
                          {item.persona && (
                            <span className="activity-source-persona text-xs text-gray-400 dark:text-gray-500">
                              {item.persona}
                            </span>
                          )}
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap">
                          <div className="flex flex-col items-start gap-1">
                            <StatusBadge status={item.status} skipReason={item.skip_reason} />
                            {/* Issue #4176: the verdict sits BESIDE the status, not
                                instead of it — a stalled run still reads
                                "In progress" (what it last told us) but now also
                                reads "Unverifiable" (that we no longer believe it).
                                attentionOnly keeps the dense table quiet: labelling
                                every healthy row "Live" would bury the one row that
                                is not. */}
                            <LivenessBadge
                              verdict={item.liveness}
                              attentionOnly
                              testIdSuffix={item.invocation_id}
                            />
                          </div>
                        </td>
                        <td className="px-6 py-4 text-sm text-gray-900 dark:text-white max-w-xs truncate">
                          {item.topic || <span className="text-gray-400 italic">—</span>}
                        </td>
                        <td className="px-6 py-4 text-sm text-gray-500 dark:text-gray-400 max-w-xs truncate">
                          {/* Issue #4020: a non-run has no summary of work done, so the
                              cell used to be a bare em-dash. The skip reason is the most
                              useful thing we can put there — it makes the board scannable
                              without opening every row. */}
                          {item.channel === 'tool' && item.receipt_id
                            ? `Receipt ${item.receipt_id}`
                            : item.summary ||
                            describeSkipReason(isNonRunStatus(item.status) ? item.skip_reason : null) || (
                              <span className="text-gray-400 italic">—</span>
                            )}
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap text-right">
                          <CostBadge item={item} />
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap">
                          <SourceLink item={item} />
                        </td>
                        <td className="px-6 py-4 whitespace-nowrap">
                          <LiveStreamLink enabled={liveStreamEnabled} status={item.status} onOpen={() => setDetailItem(item)} />
                          {item.transcript_key ? (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                setTranscriptInvocationId(item.invocation_id);
                              }}
                              className="text-blue-600 hover:text-blue-800 dark:text-blue-400 dark:hover:text-blue-300 text-sm hover:underline"
                              title="View full run transcript"
                            >
                              Transcript
                            </button>
                          ) : (
                            <span className="text-gray-300 dark:text-gray-600 text-sm">—</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              )}

              {/* Pagination */}
              <div className="activity-pagination px-6 py-4 border-t border-gray-200 dark:border-gray-700 flex items-center justify-between">
                <div className="text-sm text-gray-500 dark:text-gray-400">
                  Page {pageNumber}
                </div>
                <div className="flex gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={!hasPrevPage || isPageTransitioning}
                    onClick={handlePrevPage}
                  >
                    Previous
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={!hasNextPage || isPageTransitioning}
                    onClick={handleNextPage}
                  >
                    Next
                  </Button>
                </div>
              </div>
            </>
          ) : !isLoading && data && !hasNextPage && (
            (isChainView && chainData && chainData.chains.length === 0) ||
            (!isChainView && flatData && flatData.items.length === 0)
          ) ? (
            <div className="text-center py-12">
              <p className="text-gray-500 dark:text-gray-400 mb-2">
                {activityScope ? 'No project runs match this view' : 'No agent runs yet'}
              </p>
              <p className="text-sm text-gray-500 dark:text-gray-400">
                {activityScope ? 'Start work from this project’s delivery flows to keep its activity and spend together.' : 'Mention the developer agent on a GitHub issue to trigger your first run.'}{' '}
                <Link
                  to={activityScope ? `/products/${encodeURIComponent(activityScope.productId)}/projects/${encodeURIComponent(activityScope.projectId)}/build` : '/setup'}
                  className="text-primary-600 dark:text-primary-400 hover:underline"
                >
                  {activityScope ? 'View project delivery flows' : 'View setup guide'}
                </Link>
              </p>
            </div>
          ) : !isLoading && data && hasNextPage && (
            (isChainView && chainData && chainData.chains.length === 0) ||
            (!isChainView && flatData && flatData.items.length === 0)
          ) ? (
            /* Empty page with non-null last_key — more results exist beyond this cursor */
            <div className="text-center py-12">
              <p className="text-gray-500 dark:text-gray-400 mb-4">
                No matching results on this page. More results may exist.
              </p>
              <Button
                variant="outline"
                size="sm"
                disabled={isPageTransitioning}
                onClick={handleNextPage}
              >
                Load next page
              </Button>
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}
