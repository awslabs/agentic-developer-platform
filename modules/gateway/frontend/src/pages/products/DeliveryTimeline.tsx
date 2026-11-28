import type { ReactNode } from 'react';
import type { StoryTrace } from '@/services/engineeringInsights';
import './deliveryTimeline.css';

type Node = StoryTrace['nodes'][number];
type DeliveryIconName = 'issue' | 'agent' | 'review' | 'tests' | 'merge' | 'deploy' | 'record';
function DeliveryIcon({ name }: { name: DeliveryIconName }) {
  const paths: Record<DeliveryIconName, ReactNode> = {
    issue: <><rect x="5" y="4" width="14" height="17" rx="2" /><path d="M9 3h6v4H9zM9 12h6M9 16h4" /></>,
    agent: <><rect x="4" y="7" width="16" height="13" rx="3" /><path d="M12 3v4M1 12v4M23 12v4M9 16h6" /><circle cx="8" cy="12" r="1" /><circle cx="16" cy="12" r="1" /></>,
    review: <><circle cx="6" cy="5" r="2" /><circle cx="6" cy="19" r="2" /><circle cx="18" cy="19" r="2" /><path d="M6 7v10M18 17V9a4 4 0 0 0-4-4h-1m2-2-2 2 2 2" /></>,
    tests: <><rect x="3" y="4" width="18" height="16" rx="2" /><path d="m7 9 2 2 4-4M7 16h3M14 12h3M14 16h3" /></>,
    merge: <><circle cx="6" cy="5" r="2" /><circle cx="6" cy="19" r="2" /><circle cx="18" cy="5" r="2" /><path d="M6 7v10M18 7v1a5 5 0 0 1-5 5H6m3-3-3 3 3 3" /></>,
    deploy: <><path d="M12 15V3m-4 4 4-4 4 4M5 13v7h14v-7M9 20v-2h6v2" /></>,
    record: <><path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6M9 16h4" /></>,
  };
  return <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">{paths[name]}</svg>;
}
const stages = [
  { name: 'Issue', icon: 'issue', kinds: ['story_issue'] },
  { name: 'Agent / supervisor', icon: 'agent', kinds: ['native_run_report', 'agent_invocation', 'native_action', 'native_decision'] },
  { name: 'PR / MR', icon: 'review', kinds: ['native_pr_binding', 'pull_request', 'story_review', 'story_merge'] },
  { name: 'CI / tests', icon: 'tests', kinds: ['test_result', 'test_run', 'ci_job', 'pipeline_run'] },
  { name: 'Merge', icon: 'merge', kinds: ['story_merge'] },
  { name: 'Deployment', icon: 'deploy', kinds: ['deployment_attempt'] },
] satisfies { name: string; icon: DeliveryIconName; kinds: string[] }[];
const labels: Record<string, string> = {
  story_issue: 'Issue', story_event: 'Issue update', story_note: 'Comment', story_review: 'Review',
  story_merge: 'Merge', native_run_report: 'Agent run', native_pr_binding: 'Pull / merge request',
  test_result: 'Test result', test_run: 'Test run', source_evidence: 'Test report',
  deployment_attempt: 'Deployment', native_node: 'Delivery task', native_action: 'Agent action',
  agent_invocation: 'Agent run', pull_request: 'Pull / merge request', ci_job: 'CI job', pipeline_run: 'CI pipeline',
};
const gaps: Record<string, string> = {
  commit_identity_unavailable: 'The CI provider did not supply a commit identity.',
  earlier_body_unavailable: 'Earlier issue descriptions were not captured.',
  reviewed_commit_unavailable: 'The reviewed commit is not recorded.',
  merge_commit_unavailable: 'The merge commit is not recorded.',
  approval_history_unavailable: 'Review history is incomplete.',
  event_time_unavailable: 'A source did not supply an event time.',
  native_parent_unavailable: 'A related source record is missing.',
  linked_evidence_unavailable: 'Some linked evidence is unavailable.',
  edge_endpoint_outside_page: 'Some linked records are on another page.',
  deployment_unverified: 'At least one deployment attempt was unsuccessful or unverified.',
  report_missing: 'A report is missing.',
  cost_unattributed: 'Costs have not been attributed to this issue.',
  ci_evidence_unavailable: 'Detailed test reports are not attached to this timeline.',
  artifact_digest_missing: 'The deployment provider did not supply an artifact checksum.',
  classification_missing: 'This environment has not been classified as production.',
  start_time_missing: 'The deployment provider did not supply a start time.',
  finish_time_missing: 'The deployment provider did not supply a finish time.',
  historical_membership_unknown: 'Earlier project membership of this repository is not recorded.',
  target_verification_missing: 'Independent live-site verification is not attached to this deployment record.',
  build_ref_missing: 'The deployment has no direct link to a build record.',
};
export const deliveryIdentity = (node: Pick<Node, 'tenant_id' | 'project_id' | 'source_connection_id' | 'record_type' | 'record_id' | 'record_revision'>) =>
  JSON.stringify([node.tenant_id, node.project_id, node.source_connection_id, node.record_type, node.record_id, node.record_revision]);
const outcome = (node: Node) => node.outcome ?? node.payload?.terminal_receipt?.outcome ?? node.state ?? node.payload?.state ?? node.payload?.status;
const failed = (node: Node) => ['failed', 'failure', 'error', 'blocked'].includes(outcome(node) ?? '');
const passed = (node: Node) => ['succeeded', 'success', 'passed', 'merged', 'complete'].includes(outcome(node) ?? '');
const date = (value: string | null | undefined) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString() : 'Time not recorded';
const words = (value: string) => value.replace(/_/g, ' ');
function decisionLabel(node: Node) {
  if (node.payload?.actor_role !== 'flow_supervisor') return `Flow decision · ${words(node.payload?.decision_kind || 'recorded')}`;
  // Show only the operation name, never the embedded diagnostic/configuration payload.
  try {
    const operation = JSON.parse(node.payload.reason || '{}').operation;
    if (operation === 'inspect') return 'Supervisor inspected the flow';
    if (operation === 'preview') return 'Supervisor previewed a recovery';
  } catch { /* Older decisions can have a plain-text reason. */ }
  return 'Supervisor action';
}
const belongsToStage = (node: Node, stage: typeof stages[number]) => stage.kinds.includes(node.record_type)
  && (node.record_type !== 'native_decision' || node.payload?.actor_role === 'flow_supervisor')
  && (stage.name !== 'Merge' || Boolean(node.merged_at) || outcome(node) === 'merged');
const label = (node: Node) => node.record_type === 'native_decision' ? decisionLabel(node)
  : node.record_type === 'native_action' ? `Agent action · ${words(node.payload?.action_kind || 'recorded')}`
  : node.record_type === 'pipeline_run' && node.native_id ? `CI pipeline #${node.native_id}`
  : node.record_type === 'story_merge' && node.native_number
    ? `${node.source_system === 'gitlab' ? 'Merge request !' : 'Pull request #'}${node.native_number}${node.title ? ` · ${node.title}` : ''}`
  : node.title || node.payload?.title || (node.record_type === 'native_pr_binding' && node.payload?.pr_number
  ? `${node.payload.provider === 'gitlab' ? 'Merge request !' : 'Pull request #'}${node.payload.pr_number}`
  : node.record_type === 'native_run_report' && node.payload?.persona ? `Agent run · ${node.payload.persona}`
    : labels[node.record_type] || node.record_type.replace(/_/g, ' '));
const commit = (node: Node) => node.merge_sha || node.head_sha || node.source_commit || node.payload?.head_sha;
function sourceLink(value?: string) {
  try { const url = new URL(value ?? ''); return url.protocol === 'https:' && !url.username && !url.password ? url.href : null; }
  catch { return null; }
}

/** Present only observed records. Stage order is navigation, never a causal join. */
export default function DeliveryTimeline({ trace }: { trace: StoryTrace }) {
  const nodes = [...trace.nodes].sort((a, b) => a.event_time.localeCompare(b.event_time));
  const failures = nodes.filter(failed);
  const deployments = nodes.filter(node => node.record_type === 'deployment_attempt' && passed(node));
  const known = new Map(nodes.map(node => [deliveryIdentity(node), node]));
  return <section className="delivery-timeline" aria-label="Delivery timeline">
    <header><h3>{nodes.find(node => node.record_type === 'story_issue')?.title || 'Issue delivery timeline'}</h3>
      <p>Follow the recorded work from issue to deployment. Each stage shows evidence on this page.</p>
      {deployments.length > 0 && <p className="delivery-success"><span aria-hidden="true">✓ </span><strong>{deployments.length} successful deployment{deployments.length === 1 ? '' : 's'} recorded</strong></p>}
      <p className="product-muted">Source last observed: {date(trace.freshness.source_observed_at)}</p>
    </header>
    {trace.next_cursor && <p role="status">More evidence is available on the next page. Stage summaries cover this page only.</p>}
    <ol className="delivery-stages" aria-label="Delivery stages">{stages.map((stage, index) => {
      const rows = nodes.filter(node => belongsToStage(node, stage));
      const hasFailure = rows.some(failed);
      const successCount = rows.filter(passed).length;
      const state = !rows.length ? 'No evidence on this page' : hasFailure ? 'Includes failed attempts'
        : successCount === rows.length ? 'Successful evidence' : 'Evidence recorded';
      return <li key={stage.name} data-state={!rows.length ? 'missing' : hasFailure ? 'failed' : 'recorded'}>
        <span className="delivery-stage-icon"><DeliveryIcon name={stage.icon} /><span className="delivery-step-number" aria-hidden="true">{index + 1}</span></span>
        <strong>{stage.name}</strong><span>{state}</span>
        {rows.length > 0 && <small>{rows.length} record{rows.length === 1 ? '' : 's'}{successCount > 0 ? ` · ${successCount} successful` : ''}</small>}
        {index < stages.length - 1 && <span className="delivery-stage-arrow" aria-hidden="true">→</span>}
      </li>;
    })}</ol>
    {failures.length > 0 && <p className="delivery-attention">{failures.length} failed or blocked record{failures.length === 1 ? '' : 's'} in this history. Later successes do not erase earlier attempts.</p>}
    <ol className="delivery-history" aria-label="Recorded delivery events">{nodes.map((node, index) => {
      const connections = (trace.edges ?? []).filter(edge => deliveryIdentity(edge.to) === deliveryIdentity(node));
      const icon = stages.find(stage => belongsToStage(node, stage))?.icon ?? 'record';
      return <li key={deliveryIdentity(node)} id={`delivery-event-${index}`} data-outcome={failed(node) ? 'failed' : passed(node) ? 'passed' : 'recorded'}>
        <span className="delivery-event-icon"><DeliveryIcon name={icon} /></span>
        <div className="delivery-event-heading"><strong>{label(node)}</strong><span className="delivery-outcome"><span aria-hidden="true">{failed(node) ? '× ' : passed(node) ? '✓ ' : '• '}</span>{outcome(node)?.replace(/_/g, ' ') || 'Recorded'}</span></div>
        <p><time dateTime={node.event_time}>{date(node.event_time)}</time>
          {(node.attempt ?? node.payload?.attempt) != null && ` · Attempt ${node.attempt ?? node.payload?.attempt}`}</p>
        {commit(node) && <p>Commit <code title={commit(node) || undefined}>{commit(node)!.slice(0, 12)}</code></p>}
        {node.environment && <p>Environment: {node.environment}</p>}
        {node.observation_basis === 'source_reported' && <p className="product-muted">Reported by the deployment provider.</p>}
        {sourceLink(node.url) && <p><a href={sourceLink(node.url)!} target="_blank" rel="noopener noreferrer">Open source record</a></p>}
        {connections.length > 0 && <ul aria-label="Evidence connections">{connections.map((edge, edgeIndex) => {
          const parent = known.get(deliveryIdentity(edge.from));
          return <li key={edgeIndex}>Linked from {parent
            ? <a href={`#delivery-event-${nodes.indexOf(parent)}`}>{label(parent)}</a>
            : 'a record on another page'} · {edge.kind.replace(/_/g, ' ')}</li>;
        })}</ul>}
      </li>;
    })}</ol>
    {!nodes.length && <p>No delivery evidence is published for this issue in the selected window.</p>}
    {trace.gaps.length > 0 && <aside aria-label="Evidence gaps"><h4>What is missing</h4><ul>{trace.gaps.map(gap =>
      <li key={gap}>{gaps[gap] ?? gap.replace(/_/g, ' ')}</li>)}</ul></aside>}
    <p className="product-muted">A missing stage does not mean the work failed. Agent use is optional. A successful CI run alone does not confirm deployment.</p>
  </section>;
}
