import { LineIcon } from '@/components/ui/LineIcon';
import type { InsightEvent } from '@/services/insightsEvents';

const labels: Record<string, string> = {
  pipeline_run: 'CI pipeline', cicd_pipelines: 'CI pipeline history', ci_job: 'CI job',
  story_issue: 'Issue', story_merge: 'Pull request / merge request', pull_request: 'Pull request',
  commit: 'Commit', deployment_attempt: 'Deployment', deployment: 'Deployment',
  agent_invocation: 'Agent started', native_node: 'Delivery task', native_decision: 'Agent decision',
  native_action: 'Agent action', native_pr_binding: 'Pull request linked', native_run_report: 'Agent report',
  story_note: 'Comment', story_event: 'Issue update', delivery_coverage: 'Collection checkpoint',
  quality_gate: 'Quality check', incident: 'Incident', usage_line: 'Usage',
};
export const eventTypeLabel = (value: string) => labels[value] ?? value.replace(/_/g, ' ');
export const providerLabel = (value: string) => ({ github: 'GitHub', gitlab: 'GitLab', 'adp-engine': 'ADP' }[value] ?? value);
export function eventTitle(row: InsightEvent) {
  const id = row.deployment_id ?? row.native_number ?? row.native_id;
  const fallback = eventTypeLabel(row.event_type) + (id && /^\d+$/.test(id) ? ` #${id}` : '');
  return row.title && row.title !== row.record_id ? row.title : fallback;
}
export function sourceLink(value?: string) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : null;
  } catch { return null; }
}
export function repositoryLabel(name?: string, link?: string, provider?: string) {
  if (name && !/^\d+$/.test(name)) return name.replace(/^tenant-[^/]+\/product-[^/]+\//, '');
  const safe = sourceLink(link);
  if (!safe) return null;
  const url = new URL(safe);
  if (provider === 'github' && url.hostname === 'github.com') return url.pathname.split('/').filter(Boolean).slice(0, 2).join('/');
  if (provider === 'gitlab' && url.pathname.includes('/-/')) return url.pathname.split('/-/')[0].split('/').filter(Boolean).pop() ?? null;
  return null;
}
export function EventIcon({ type }: { type: string }) {
  const path = type.includes('pipeline') || type === 'ci_job'
    ? <><circle cx="12" cy="12" r="9" /><path d="m10 8 6 4-6 4Z" /></>
    : type.includes('deployment') ? <><path d="m12 3 7 7-7 7-7-7Z" /><path d="m5 15 7 6 7-6M12 7v6m-3-3 3-3 3 3" /></>
      : type.includes('merge') || type.includes('pull_request') || type === 'native_pr_binding'
        ? <><circle cx="6" cy="5" r="2" /><circle cx="6" cy="19" r="2" /><circle cx="18" cy="5" r="2" /><path d="M6 7v10M18 7c0 7-12 3-12 10" /></>
        : type.startsWith('native_') || type === 'agent_invocation'
          ? <><rect x="4" y="7" width="16" height="13" rx="3" /><path d="M12 3v4M8 12h.01M16 12h.01M8 16h8" /></>
          : <><rect x="5" y="3" width="14" height="18" rx="2" /><path d="M9 8h6M9 12h6M9 16h4" /></>;
  return <LineIcon className="insights-event-icon">{path}</LineIcon>;
}
export function eventStatus(value: string | null) {
  const status = value?.toLowerCase();
  if (['success', 'succeeded', 'passed', 'pass'].includes(status ?? '')) return { label: 'Passed', tone: 'success', mark: '✓' };
  if (['failure', 'failed', 'error', 'blocked'].includes(status ?? '')) return { label: status === 'blocked' ? 'Blocked' : 'Failed', tone: 'failure', mark: '!' };
  if (['running', 'in_progress'].includes(status ?? '')) return { label: 'Running', tone: 'running', mark: '▶' };
  if (['pending', 'queued', 'created', 'waiting', 'scheduled'].includes(status ?? '')) return { label: 'Waiting', tone: 'neutral', mark: '◷' };
  if (['canceled', 'cancelled', 'skipped'].includes(status ?? '')) return { label: status === 'skipped' ? 'Skipped' : 'Cancelled', tone: 'neutral', mark: '−' };
  return { label: value?.replace(/_/g, ' ') ?? 'Recorded', tone: 'neutral', mark: '•' };
}
