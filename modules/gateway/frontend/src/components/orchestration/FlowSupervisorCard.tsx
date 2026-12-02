import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { usePermissions } from '@/hooks/usePermissions';
import { Permission } from '@/types';
import { apiClient } from '@/services/api';
import { Badge } from '@/components/ui/Badge';
import { LineIcon } from '@/components/ui/LineIcon';

type Activity = { id: string; node_id: string; run_id: string; status: string; reason: string; instruction: string; outcome: string | null; created_at: string };
export type SupervisorState = {
  enabled: boolean; revision: number; model_id: string; status: string;
  last_check_at: string | null; next_check_at: string | null; summary: string | null; error: string | null;
  readiness?: { status: 'ready' | 'blocked' | 'unavailable'; code: string | null; message: string | null } | null;
  checks: { id: string; trigger: string; status: string; created_at: string; completed_at: string | null }[];
  activities: Activity[];
  tool_activities?: { id: string; node_id: string | null; operation: string; status: string; detail: string | null; created_at: string }[];
  contexts?: { node_id: string; url: string; status: string; branch: string }[];
};

const labels: Record<string, string> = {
  off: 'Supervisor off', complete: 'Flow complete', paused: 'Checks paused',
  checking: 'Checking progress', monitoring: 'Monitoring', overdue: 'Check-in overdue',
  blocked: 'Supervisor needs attention', unavailable: 'Supervisor unavailable', admission_pending: 'Awaiting admission',
  pending: 'Guidance pending', queued: 'Guidance queued', delivered: 'Guidance delivered',
  handoff_authorized: 'Handoff authorized — delivery not yet confirmed', uncertain: 'Delivery unconfirmed',
  superseded: 'Guidance no longer applicable',
  progress_observed: 'Progress observed after guidance',
};

function timestamp(value: string | null) {
  return value ? new Date(value).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : 'No check-in yet';
}

export function FlowSupervisorCard({ flowId, archived = false }: { flowId: string; archived?: boolean }) {
  const key = ['orchestration', 'supervisor', flowId];
  const queryClient = useQueryClient();
  const { hasPermission } = usePermissions();
  const [now, setNow] = useState(Date.now());
  const [assessmentOpen, setAssessmentOpen] = useState(false);
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer); }, []);
  const query = useQuery({ queryKey: key,
    queryFn: () => apiClient.get<SupervisorState>(`/orchestration/flows/${encodeURIComponent(flowId)}/supervisor`),
    refetchInterval: 15000, refetchIntervalInBackground: false,
  });
  const state = query.data;
  const mutation = useMutation({
    mutationFn: (enabled: boolean) => apiClient.put<SupervisorState>(`/orchestration/flows/${encodeURIComponent(flowId)}/supervisor`, {
      enabled, expected_revision: state!.revision,
    }),
    onSuccess: result => { queryClient.setQueryData(key, result); },
    onError: () => { void queryClient.invalidateQueries({ queryKey: key }); },
  });
  const remaining = state?.next_check_at ? Math.ceil((Date.parse(state.next_check_at) - now) / 1000) : null;
  const overdue = remaining !== null && remaining < 0 && ['monitoring', 'overdue'].includes(state?.status ?? '');

  const status = overdue ? 'overdue' : state?.status ?? 'off';
  const latest = state?.activities[0];
  const investigations = state?.tool_activities?.filter(tool => !state.activities.some(activity => activity.id === tool.id)) ?? [];
  const activityCount = (state?.activities.length ?? 0) + investigations.length + (state?.checks.length ?? 0);
  const model = state?.model_id === 'global.anthropic.claude-opus-5-5' ? 'Claude Opus 5.5' : state?.model_id;
  const muted = 'text-gray-500 dark:text-gray-400';
  const label = (value: string) => labels[value] ?? value.replace(/_/g, ' ');
  const variant = status === 'complete' ? 'success' : ['overdue', 'blocked', 'unavailable'].includes(status) ? 'warning' : ['checking', 'monitoring'].includes(status) ? 'info' : 'default';

  return <section aria-label="Delivery flow supervisor" className="min-w-0 overflow-hidden rounded-xl border border-gray-200 bg-white text-gray-900 shadow-sm dark:border-gray-700 dark:bg-gray-800 dark:text-gray-100 [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center justify-between gap-4 border-b border-gray-100 px-5 py-4 dark:border-gray-700">
      <div className="flex min-w-0 items-center gap-3">
        <span className="rounded-lg bg-blue-50 p-2 text-blue-600 dark:bg-blue-950 dark:text-blue-300"><LineIcon><path d="M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6l-8-3Z" /><path d="m8.5 12 2.5 2.5 4.5-5" /></LineIcon></span>
        <div><h2 className="text-base font-semibold">Supervisor</h2><p className={`mt-0.5 text-xs ${muted}`}>Guidance across this flow</p></div>
      </div>
      <label className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-gray-200 px-3 py-2 text-sm dark:border-gray-600">
        <input type="checkbox" className="h-4 w-4 accent-blue-600" checked={state?.enabled ?? false} disabled={!state || query.isError || archived || mutation.isPending || !hasPermission(Permission.PLAN_APPROVE)}
          aria-label="Enable supervisor monitoring" onChange={event => mutation.mutate(event.target.checked)} />
        Monitoring {state?.enabled ? 'on' : 'off'}
      </label>
    </div>
    <div className="space-y-5 p-5">
      {!state && <p role="status" className={`text-sm ${muted}`}>{query.isError ? 'Supervisor status unavailable.' : 'Loading supervisor status…'}</p>}
      {state && <>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span role="status"><Badge variant={variant} size="sm">{label(status)}</Badge></span>
          <Link className={`text-xs underline decoration-gray-300 underline-offset-4 hover:text-blue-600 ${muted}`} to="/settings/agent-models" aria-label="Persona and model mapping" title={state.model_id}>{model} · Model settings</Link>
        </div>
        <dl className="grid gap-4 rounded-lg bg-gray-50 p-4 sm:grid-cols-2 dark:bg-gray-900/50">
          <div><dt className={`text-xs ${muted}`}>Last check-in</dt><dd className="mt-1 text-sm font-medium"><time dateTime={state.last_check_at ?? undefined} title={state.last_check_at ? new Date(state.last_check_at).toLocaleString() : undefined}>{timestamp(state.last_check_at)}</time></dd></div>
          <div><dt className={`text-xs ${muted}`}>Upcoming check-in</dt><dd className="mt-1 text-sm font-medium">{state.status === 'unavailable' ? 'Waiting for service' : state.status === 'blocked' ? 'Waiting for recovery' : state.status === 'checking' ? 'Check in progress' : state.next_check_at ? <>
            <time dateTime={state.next_check_at} title={new Date(state.next_check_at).toLocaleString()}>{timestamp(state.next_check_at)}</time>
            <span className={`mt-0.5 block text-xs font-normal ${overdue ? 'text-amber-700 dark:text-amber-300' : muted}`}>{overdue ? `${Math.abs(remaining!)} seconds overdue` : `in ${Math.floor(remaining! / 60)}m ${remaining! % 60}s`}</span>
          </> : 'No check-in scheduled'}</dd></div>
        </dl>
        {latest && <div className="rounded-lg border border-blue-100 bg-blue-50/50 p-4 dark:border-blue-900 dark:bg-blue-950/30">
          <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-sm font-semibold">Latest guidance</h3><Badge variant={latest.status === 'progress_observed' ? 'success' : 'info'} size="sm">{label(latest.status)}</Badge></div>
          <p className="mt-3 whitespace-pre-wrap text-sm leading-relaxed">{latest.instruction}</p>
          {latest.outcome && <p className="mt-3 text-sm font-medium text-gray-700 dark:text-gray-300">{latest.outcome}</p>}
          <p className={`mt-2 text-xs ${muted}`}>{timestamp(latest.created_at)}</p>
        </div>}
        {state.summary && <div>
          <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-sm font-semibold">Assessment at last check-in</h3><button type="button" className="text-xs font-medium text-blue-700 underline-offset-4 hover:underline dark:text-blue-300" aria-expanded={assessmentOpen} aria-controls={`supervisor-assessment-${flowId}`} onClick={() => setAssessmentOpen(open => !open)}>{assessmentOpen ? 'Show less' : 'Read full assessment'}</button></div>
          <p id={`supervisor-assessment-${flowId}`} className={`mt-2 whitespace-pre-wrap text-sm leading-relaxed text-gray-600 dark:text-gray-300 ${assessmentOpen ? '' : 'line-clamp-3'}`}>{state.summary}</p>
          <p className={`mt-2 text-xs ${muted}`}>Reflects the last check. Guidance may include later outcomes.</p>
        </div>}
        {!state.summary && !latest && <p className={`text-sm leading-relaxed ${muted}`}>{state.enabled ? ['blocked', 'unavailable'].includes(state.status) ? 'Check-ins will appear here after the issue below is resolved.' : 'Check-ins and guidance will appear here as the supervisor monitors this flow.' : 'Turn on monitoring for periodic check-ins and guidance. Delivery continues normally while supervision is off.'}</p>}
        {state.error && <p role="alert" className="rounded-lg bg-amber-50 p-3 text-sm text-amber-800 dark:bg-amber-950 dark:text-amber-200">{state.error}</p>}
        {query.isError && <p role="alert" className="text-sm text-amber-700 dark:text-amber-300">Updates unavailable. Showing the last confirmed supervisor state.</p>}
        <details className="border-t border-gray-100 pt-4 text-sm dark:border-gray-700">
          <summary className="cursor-pointer font-medium">Supervisor activity ({activityCount})</summary>
          <div className="mt-4 space-y-5">
            {!!state.activities.length && <ol className="space-y-4" aria-label="Supervisor guidance history">{state.activities.map(activity => <li key={activity.id} className="border-l-2 border-blue-200 pl-4 dark:border-blue-800">
              <p className="font-medium">{label(activity.status)}</p><p className={`mt-0.5 text-xs ${muted}`}>{timestamp(activity.created_at)}</p>
              <p className={`mt-2 ${muted}`}>{activity.reason}</p><p className="mt-1 whitespace-pre-wrap leading-relaxed">{activity.instruction}</p>
              {activity.outcome && <p className="mt-2 text-gray-600 dark:text-gray-300">{activity.outcome}</p>}
            </li>)}</ol>}
            {!!investigations.length && <div><h3 className={`mb-2 text-xs font-medium ${muted}`}>Investigations and recovery</h3><ol className="divide-y divide-gray-100 dark:divide-gray-700" aria-label="Supervisor investigations and recovery">{investigations.map(activity => <li key={activity.id} className="py-3 first:pt-0">
              <div className="flex flex-wrap items-center justify-between gap-2"><p className="font-medium">{({ inspect: 'Evidence inspected', steer: 'Steering request', preview: 'Recovery preview', recover: 'Recovery request' } as Record<string, string>)[activity.operation] ?? activity.operation}</p><Badge size="sm" variant={['refused', 'rejected', 'failed'].includes(activity.status) ? 'warning' : 'default'}>{label(activity.status)}</Badge></div>
              <p className={`mt-1 text-xs ${muted}`}>{timestamp(activity.created_at)}</p>{activity.detail && <p className="mt-2 leading-relaxed">{activity.detail}</p>}
            </li>)}</ol></div>}
            {!!state.checks.length && <div><h3 className={`mb-2 text-xs font-medium ${muted}`}>Check-in history</h3><ul className="space-y-3">{state.checks.map(check => <li key={check.id} className="flex flex-wrap items-center justify-between gap-2">
              <div><p>{check.trigger === 'stall' ? 'Engine stall triggered check' : 'Scheduled check'}</p><p className={`mt-0.5 text-xs ${muted}`}>{timestamp(check.created_at)}</p></div><Badge size="sm">{label(check.status)}</Badge>
            </li>)}</ul></div>}
            {!!state.contexts?.length && <div><h3 className={`mb-2 text-xs font-medium ${muted}`}>Saved context</h3><ul className="space-y-2">{state.contexts.map(context => <li key={context.node_id}>
              <a className="text-blue-700 underline underline-offset-4 dark:text-blue-300" href={context.url} target="_blank" rel="noreferrer">Issue branch context: {context.branch}</a><p className={`mt-1 text-xs ${muted}`}>{context.status === 'read' ? 'Checkpoint read' : 'Not checkpointed yet'}</p>
            </li>)}</ul></div>}
            {!activityCount && <p className={muted}>No supervisor activity recorded yet.</p>}
          </div>
        </details>
      </>}
      {mutation.isError && <p role="alert" className="text-sm text-amber-700 dark:text-amber-300">Supervisor setting was not saved. Refresh and try again.</p>}
    </div>
  </section>;
}
