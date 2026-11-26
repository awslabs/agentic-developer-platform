import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { usePermissions } from '@/hooks/usePermissions';
import { Permission } from '@/types';
import { apiClient } from '@/services/api';

type Activity = { id: string; node_id: string; run_id: string; status: string; reason: string; instruction: string; outcome: string | null; created_at: string };
export type SupervisorState = {
  enabled: boolean; revision: number; model_id: string; status: string;
  last_check_at: string | null; next_check_at: string | null; summary: string | null; error: string | null;
  checks: { id: string; trigger: string; status: string; created_at: string; completed_at: string | null }[];
  activities: Activity[];
  tool_activities?: { id: string; node_id: string | null; operation: string; status: string; detail: string | null; created_at: string }[];
  contexts?: { node_id: string; url: string; status: string; branch: string }[];
};

const labels: Record<string, string> = {
  off: 'Supervisor off', complete: 'Flow complete', paused: 'Checks paused',
  checking: 'Checking progress', monitoring: 'Monitoring', overdue: 'Check-in overdue',
  pending: 'Guidance pending', queued: 'Guidance queued', delivered: 'Guidance delivered',
  handoff_authorized: 'Handoff authorized — delivery not yet confirmed', uncertain: 'Delivery unconfirmed',
  superseded: 'Guidance no longer applicable',
  progress_observed: 'Progress observed after guidance',
};

function timestamp(value: string | null) {
  return value ? new Date(value).toLocaleString() : 'No check-in yet';
}

export function FlowSupervisorCard({ flowId, archived = false }: { flowId: string; archived?: boolean }) {
  const key = ['orchestration', 'supervisor', flowId];
  const queryClient = useQueryClient();
  const { hasPermission } = usePermissions();
  const [now, setNow] = useState(Date.now());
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
  const overdue = remaining !== null && remaining < 0 && state?.status !== 'checking';

  return <section aria-label="Delivery flow supervisor" className="rounded-lg border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-800">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h2 className="text-lg font-semibold">Supervisor</h2>
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" checked={state?.enabled ?? false} disabled={!state || query.isError || archived || mutation.isPending || !hasPermission(Permission.PLAN_APPROVE)}
          onChange={event => mutation.mutate(event.target.checked)} />
        Enable supervisor monitoring
      </label>
    </div>
    {!state && <p role="status">{query.isError ? 'Supervisor status unavailable.' : 'Loading supervisor status…'}</p>}
    {state && <>
      <p className="mt-2 font-medium" role="status">{labels[overdue ? 'overdue' : state.status] ?? state.status}</p>
      <p className="text-sm text-gray-600 dark:text-gray-300">One supervisor guides agents across this flow. Delivery runs normally when supervision is off.</p>
      <dl className="my-3 grid gap-3 text-sm sm:grid-cols-2">
        <div><dt className="font-medium">Last check-in</dt><dd>{timestamp(state.last_check_at)}</dd></div>
        <div><dt className="font-medium">Upcoming check-in</dt><dd>{state.next_check_at ? <>
          {timestamp(state.next_check_at)} · {state.status === 'checking' ? 'Check in progress' : overdue ? `${Math.abs(remaining!)} seconds overdue` : `in ${Math.floor(remaining! / 60)}m ${remaining! % 60}s`}
        </> : state.status === 'checking' ? 'Check in progress' : 'No check-in scheduled'}</dd></div>
      </dl>
      {state.summary && <p className="text-sm">{state.summary}</p>}
      {state.error && <p role="alert" className="mt-2 text-sm text-amber-700 dark:text-amber-300">{state.error}</p>}
      {query.isError && <p role="alert">Updates unavailable. Showing the last confirmed supervisor state.</p>}
      <p className="mt-3 text-xs">Model: {state.model_id} · <Link className="underline" to="/settings/agent-models">Persona and model mapping</Link></p>
      <details className="mt-3 text-sm"><summary className="cursor-pointer">Supervisor activity ({state.activities.length})</summary>
        {!!state.contexts?.length && <ul className="mt-2">{state.contexts.map(context => <li key={context.node_id}>
          <a className="underline" href={context.url} target="_blank" rel="noreferrer">Issue branch context: {context.branch}</a> · {context.status === 'read' ? 'Checkpoint read' : 'Not checkpointed yet'}
        </li>)}</ul>}
        {!state.activities.length && <p className="mt-2">No guidance recorded.</p>}
        <ol className="mt-2 space-y-3">{state.activities.map(activity => <li key={activity.id}>
          <p className="font-medium">{labels[activity.status] ?? activity.status} · {timestamp(activity.created_at)}</p>
          <p>{activity.reason}</p><p>{activity.instruction}</p>
          {activity.outcome && <p className="text-gray-600 dark:text-gray-300">{activity.outcome}</p>}
        </li>)}</ol>
        {!!state.tool_activities?.length && <ol className="mt-3 space-y-2" aria-label="Supervisor investigations and recovery">{state.tool_activities.map(activity => <li key={activity.id}>
          <p className="font-medium">{({ inspect: 'Evidence inspected', steer: 'Steering request', preview: 'Recovery preview', recover: 'Recovery request' } as Record<string, string>)[activity.operation] ?? activity.operation} · {activity.status} · {timestamp(activity.created_at)}</p>
          {activity.detail && <p>{activity.detail}</p>}
        </li>)}</ol>}
        <ul className="mt-3 space-y-1">{state.checks.map(check => <li key={check.id}>
          {timestamp(check.created_at)} · {check.trigger === 'stall' ? 'Engine stall triggered check' : 'Scheduled check'} · {check.status}
        </li>)}</ul>
      </details>
    </>}
    {mutation.isError && <p role="alert">Supervisor setting was not saved. Refresh and try again.</p>}
  </section>;
}
