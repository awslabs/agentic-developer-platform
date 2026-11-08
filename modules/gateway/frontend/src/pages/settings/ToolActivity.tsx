import { useState, type FormEvent } from 'react';
import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { useAuth } from '@/hooks/useAuth';
import { Permission } from '@/types';
import { getMyToolAccess } from '@/services/toolEntitlements';
import { getToolActivity, type ToolActivityFilters, type ToolActivityItem, type ToolActivityScope, type ToolOrigin, type ToolOutcome } from '@/services/toolActivity';
import { presentTool } from './toolPresentation';
import MyToolsViews from './MyToolsViews';

const outcomes: Record<ToolOutcome, string> = {
  succeeded: 'Succeeded', failed: 'Failed', denied: 'Not permitted', authorized: 'Result not recorded', unknown: 'Outcome unknown',
};
const origins: Record<ToolOrigin, { label: string; description: string }> = {
  user_client: { label: 'User client', description: 'A signed-in client, such as the ADP CLI. Its physical device is not identified.' },
  dev_box: { label: 'Dev Box', description: 'A verified ADP Dev Box session.' },
  adp_agent: { label: 'ADP agent', description: 'An ADP agent run, including chat agents, acting for its owner.' },
};
const reasons: Record<string, string> = {
  organization_restricted: 'Your organization or team did not permit this tool.',
  personal_preference: 'Your personal tool preferences did not permit this call.',
  rate_limit: 'The tool call rate limit was reached.', budget_limit: 'The available tool budget was exceeded.',
  tool_unavailable: 'The tool was not available for this call.', admin_setup: 'An administrator needs to complete tool setup.',
  connection_required: 'A connection with the required permissions was not available.',
  access_refused: 'ADP did not authorize this call.', service_unavailable: 'ADP could not authorize the call because a required service was unavailable.',
};

function explanation(item: ToolActivityItem) {
  if (item.outcome === 'denied') return reasons[item.denial_code ?? ''] ?? reasons.access_refused;
  if (item.outcome === 'authorized') return 'ADP permitted this call, but did not record its result. This does not tell us whether the tool is still running, succeeded or failed.';
  if (item.outcome === 'unknown') return 'ADP could not confirm the execution outcome. The tool may have run.';
  if (item.outcome === 'failed') return 'The tool reported a failure. Open the agent run for more context.';
  return 'The tool reported successful completion.';
}

function Cost({ item }: { item: ToolActivityItem }) {
  const settled = item.settled_cost_usd;
  const amount = settled ?? item.estimated_cost_usd;
  if (amount == null || !Number.isFinite(amount)) return <span className="tool-activity-muted">Not reported</span>;
  return <span>{new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 }).format(amount)}
    <small>{settled == null ? 'Estimated' : 'Settled'}</small></span>;
}

export default function ToolActivity() {
  const { user, hasPermission } = useAuth();
  const [params, setParams] = useSearchParams();
  const canInspectOrganization = hasPermission(Permission.ACTIVITY_READ_ALL);
  const scope: ToolActivityScope = canInspectOrganization && params.get('scope') === 'organization' ? 'organization' : 'mine';
  const [today] = useState(() => new Date().toISOString().slice(0, 10));
  const [weekAgo] = useState(() => new Date(Date.now() - 6 * 86400000).toISOString().slice(0, 10));
  const filters: ToolActivityFilters = {
    since: params.get('since') || weekAgo, until: params.get('until') || today,
    tool: params.get('tool') || undefined, run_id: params.get('run_id') || undefined,
    outcome: params.get('outcome') || undefined,
  };
  const identity = [user?.id, user?.orgId, user?.teamId];
  const query = useInfiniteQuery({
    queryKey: ['tool-activity', ...identity, scope, filters],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }) => {
      const response = await getToolActivity(scope, filters, pageParam);
      if (response.tenant_id !== user?.orgId || response.scope !== scope || !Array.isArray(response.items)) {
        throw new Error('Tool activity scope changed');
      }
      return response;
    },
    getNextPageParam: page => page.last_key || undefined,
    enabled: !!user?.id && !!user?.orgId,
    staleTime: 30_000, retry: false,
  });
  const catalog = useQuery({
    queryKey: ['tool-activity-catalog', ...identity], queryFn: getMyToolAccess,
    enabled: !!user?.id && !!user?.orgId, staleTime: 60_000, retry: false,
  });
  const items = query.isError ? [] : [...new Map(query.data?.pages.flatMap(page => page.items).map(item => [item.id, item])).values()];
  const choices = [...new Set([
    ...(catalog.data?.tenant_id === user?.orgId ? catalog.data?.tools.map(tool => tool.name) ?? [] : []),
    ...items.map(item => item.tool), ...(filters.tool ? [filters.tool] : []),
  ])].sort((a, b) => presentTool(a).title.localeCompare(presentTool(b).title));

  function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const next = new URLSearchParams({ tab: 'activity' });
    if (scope === 'organization') next.set('scope', scope);
    for (const field of ['tool', 'run_id', 'outcome', 'since', 'until']) {
      const value = String(values.get(field) ?? '').trim();
      if (value) next.set(field, value);
    }
    setParams(next);
  }

  return <div className="my-tools">
    <header className="my-tools-header"><div><h1>My Tools</h1><p>Inspect tool calls from your clients and agents.</p></div>
      <button className="my-tools-button" disabled={query.isFetching} onClick={() => void query.refetch()}>
        {query.isFetching ? 'Loading activity…' : 'Refresh activity'}
      </button>
    </header>
    <MyToolsViews active="activity" />
    <section aria-label="Tool activity">
      <div className="tool-activity-heading"><div><h2>Tool activity</h2><p>{scope === 'mine' ? 'Calls attributed to you in this workspace.' : 'Calls in your current organization.'}</p></div>
        {canInspectOrganization && <label>Show<select aria-label="Activity scope" value={scope} onChange={event => {
          const next = new URLSearchParams(params); next.set('scope', event.target.value); setParams(next);
        }}><option value="mine">My activity</option><option value="organization">Organization activity</option></select></label>}
      </div>
      <form key={params.toString()} onSubmit={apply} className="tool-activity-filters" aria-label="Filter tool activity">
        <label>Tool<select name="tool" defaultValue={filters.tool ?? ''}><option value="">All tools</option>
          {choices.map(name => <option key={name} value={name}>{presentTool(name).title} · {presentTool(name).group}</option>)}
        </select></label>
        <label>Agent run<input name="run_id" defaultValue={filters.run_id ?? ''} placeholder="Run ID" maxLength={256} /></label>
        <label>Outcome<select name="outcome" defaultValue={filters.outcome ?? ''}><option value="">All outcomes</option>
          {Object.entries(outcomes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <label>From<input type="date" name="since" required defaultValue={filters.since} /></label>
        <label>To<input type="date" name="until" required defaultValue={filters.until} /></label>
        <button className="my-tools-button" type="submit">Apply filters</button>
      </form>
      {query.isPending && <p role="status" className="my-tools-empty">Loading tool activity…</p>}
      {query.isError && <div role="alert" className="my-tools-error">Tool activity could not be loaded. Check your filters and refresh to try again.</div>}
      {items.some(item => !item.origin) && <p className="my-tools-footnote">Some calls in this view have no saved source. Calls made before source logging was enabled can show “Not recorded”, including calls from earlier the same day.</p>}
      {!query.isPending && !query.isError && <>
        {items.length > 0 ? <table className="tool-activity-table"><caption className="sr-only">Recorded tool calls</caption>
          <thead><tr><th>Time</th><th>Tool</th><th>Source</th><th>Agent / run</th><th>Outcome</th><th>Cost</th><th>Details</th></tr></thead>
          <tbody>{items.map(item => <tr key={item.id}>
            <td data-label="Time"><time dateTime={item.occurred_at}>{new Date(item.occurred_at).toLocaleString()}</time></td>
            <td data-label="Tool"><strong>{presentTool(item.tool).title}</strong><small>{presentTool(item.tool).group}</small></td>
            <td data-label="Source" title={item.origin ? origins[item.origin]?.description : undefined}>{item.origin ? origins[item.origin]?.label ?? 'Not recorded' : 'Not recorded'}</td>
            <td data-label="Agent / run">{item.run_id ? <Link to={`/activity?view=runs&id=${encodeURIComponent(item.run_id)}${scope === 'organization' ? '&scope=all' : ''}`}>Run {item.run_id}</Link> : <span className="tool-activity-muted">No linked agent run</span>}</td>
            <td data-label="Outcome"><span className={`tool-activity-outcome tool-activity-${item.outcome}`}>{outcomes[item.outcome] ?? 'Outcome unknown'}</span>{item.outcome === 'authorized' && <small>Access permitted</small>}</td>
            <td data-label="Cost"><Cost item={item} /></td>
            <td data-label="Details"><details><summary aria-label={`Inspect ${presentTool(item.tool).title} call`}>Inspect</summary>
              <p>{explanation(item)}</p><dl>
                <dt>Operation</dt><dd>{item.tool}</dd>
                {scope === 'organization' && <><dt>User</dt><dd>{item.user_id}</dd></>}
                {([['Request', item.request_id], ['Receipt', item.receipt_id], ['Execution', item.execution_id], ['Task', item.task_id]] as const).map(([label, value]) => value && <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
              </dl>
            </details></td>
          </tr>)}</tbody>
        </table> : <div className="my-tools-empty" role="status"><h3>{query.hasNextPage ? 'No matches in this part of your history' : 'No tool activity found'}</h3>
          <p>{query.hasNextPage ? 'Load more to continue through older records.' : 'Try a different date range or tool. Recorded calls will appear here.'}</p></div>}
        {query.hasNextPage && <button className="my-tools-button tool-activity-more" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>
          {query.isFetchingNextPage ? 'Loading more…' : 'Load more activity'}
        </button>}
      </>}
      <p className="my-tools-footnote">Source reflects the verified caller. User client can run on a laptop or another machine; older calls may have no recorded source. Times use your local time zone; date filters use UTC. Authorization confirms permission, not completion. Older calls may have no recorded outcome. Requests rejected before ADP verifies the user are not included. Tool inputs, outputs and credentials are not shown.</p>
    </section>
  </div>;
}
