import type { StoryTrace } from '@/services/engineeringInsights';
import './deliveryTimeline.css';

type Node = StoryTrace['nodes'][number];
const stages = [
  { name: 'Issue', kinds: ['story_issue'] },
  { name: 'Agent', kinds: ['native_run_report', 'agent_invocation'] },
  { name: 'PR / MR', kinds: ['native_pr_binding', 'pull_request', 'story_review'] },
  { name: 'CI / tests', kinds: ['test_result', 'test_run', 'ci_job'] },
  { name: 'Merge', kinds: ['story_merge'] },
  { name: 'Deployment', kinds: ['deployment_attempt'] },
];
const labels: Record<string, string> = {
  story_issue: 'Issue', story_event: 'Issue update', story_note: 'Comment', story_review: 'Review',
  story_merge: 'Merge', native_run_report: 'Agent run', native_pr_binding: 'Pull / merge request',
  test_result: 'Test result', test_run: 'Test run', source_evidence: 'Test report',
  deployment_attempt: 'Deployment', native_node: 'Delivery task', native_action: 'Agent action',
  agent_invocation: 'Agent run', pull_request: 'Pull / merge request', ci_job: 'CI job',
};
const gaps: Record<string, string> = {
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
const outcome = (node: Node) => node.outcome ?? node.payload?.terminal_receipt?.outcome ?? node.state;
const failed = (node: Node) => ['failed', 'failure', 'error', 'blocked'].includes(outcome(node) ?? '');
const passed = (node: Node) => ['succeeded', 'success', 'passed', 'merged', 'complete'].includes(outcome(node) ?? '');
const date = (value: string | null | undefined) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString() : 'Time not recorded';
const label = (node: Node) => node.title || labels[node.record_type] || node.record_type.replace(/_/g, ' ');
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
      {deployments.length > 0 && <p><strong>{deployments.length} successful deployment{deployments.length === 1 ? '' : 's'} recorded</strong></p>}
      <p className="product-muted">Source last observed: {date(trace.freshness.source_observed_at)}</p>
    </header>
    {trace.next_cursor && <p role="status">More evidence is available on the next page. Stage summaries cover this page only.</p>}
    <ol className="delivery-stages" aria-label="Delivery stages">{stages.map(stage => {
      const rows = nodes.filter(node => stage.kinds.includes(node.record_type));
      const hasFailure = rows.some(failed);
      const successCount = rows.filter(passed).length;
      const state = !rows.length ? 'No evidence on this page' : hasFailure ? 'Includes failed attempts'
        : successCount === rows.length ? 'Successful evidence' : 'Evidence recorded';
      return <li key={stage.name} data-state={!rows.length ? 'missing' : hasFailure ? 'failed' : 'recorded'}>
        <strong>{stage.name}</strong><span>{state}</span>
        {rows.length > 0 && <small>{rows.length} record{rows.length === 1 ? '' : 's'}{successCount > 0 ? ` · ${successCount} successful` : ''}</small>}
      </li>;
    })}</ol>
    {failures.length > 0 && <p className="delivery-attention">{failures.length} failed or blocked record{failures.length === 1 ? '' : 's'} in this history. Later successes do not erase earlier attempts.</p>}
    <ol className="delivery-history" aria-label="Recorded delivery events">{nodes.map((node, index) => {
      const connections = (trace.edges ?? []).filter(edge => deliveryIdentity(edge.to) === deliveryIdentity(node));
      return <li key={deliveryIdentity(node)} id={`delivery-event-${index}`}>
        <div><strong>{label(node)}</strong><span className="delivery-outcome">{outcome(node)?.replace(/_/g, ' ') || 'Recorded'}</span></div>
        <p><time dateTime={node.event_time}>{date(node.event_time)}</time>
          {(node.attempt ?? node.payload?.attempt) != null && ` · Attempt ${node.attempt ?? node.payload?.attempt}`}</p>
        {(node.merge_sha || node.head_sha || node.source_commit) && <p>Commit <code title={node.merge_sha || node.head_sha || node.source_commit || undefined}>{(node.merge_sha || node.head_sha || node.source_commit)!.slice(0, 12)}</code></p>}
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
