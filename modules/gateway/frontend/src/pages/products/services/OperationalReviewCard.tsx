import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { productReceipt } from '../../../services/products';
import {
  createOperationalReview, listOperationalReviews, reconcileOperationalReview, scheduleOperationalReview,
  type OperationalReview, type OperationalReviewRun,
} from '../../../services/devopsOperationalReviews';

const terminal = new Set(['completed', 'failed', 'stopped', 'blocked', 'observation_expired']);
const status = (state: string) => ({
  scheduled: 'Scheduled', effect_started: 'Submitting to AWS', outcome_unknown: 'Checking AWS acceptance',
  running: 'Review in progress', collecting: 'Collecting report', completed: 'Completed', failed: 'Failed',
  stopped: 'Stopped', blocked: 'Access needs attention', observation_expired: 'Observation window ended',
}[state] || state);

export default function OperationalReviewCard({ productId, projectId, bindingId, revision, etag,
  resourceArns, enabled, authorized, onEnable, onAuthorize, onViewRun }: {
  productId: string; projectId: string; bindingId: string | null; revision: number; etag: string;
  resourceArns: string[]; enabled: boolean; authorized: boolean;
  onEnable?: () => void; onAuthorize?: () => void; onViewRun?: (run: OperationalReviewRun) => void;
}) {
  const title = useId();
  const [reviews, setReviews] = useState<OperationalReview[]>([]);
  const [selected, setSelected] = useState('');
  const [name, setName] = useState('');
  const [policy, setPolicy] = useState('');
  const [resources, setResources] = useState<string[]>([]);
  const [time, setTime] = useState('');
  const [allowance, setAllowance] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const generation = useRef(0);
  const receipts = useRef(new Map<string, string>());
  const review = reviews.find(item => item.review_id === selected);
  const permitted = Boolean(bindingId && enabled && authorized);
  const refresh = useCallback(async () => {
    if (!bindingId) return;
    const current = generation.current;
    const result = await listOperationalReviews(productId, projectId, bindingId);
    if (current === generation.current) setReviews(result.reviews);
  }, [productId, projectId, bindingId]);
  useEffect(() => {
    generation.current += 1;
    setReviews([]); setSelected(''); setResources([]); setError(''); receipts.current.clear();
    void refresh().catch(cause => setError(cause instanceof Error ? cause.message : 'Could not load operational reviews.'));
    return () => { generation.current += 1; };
  }, [refresh]);
  const running = reviews.some(item => item.runs.some(run => !terminal.has(run.state)));
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => { void refresh().catch(() => setError('Live updates are unavailable. Refresh to retry.')); }, 5000);
    return () => window.clearInterval(timer);
  }, [running, refresh]);
  const key = (value: unknown) => {
    const signature = JSON.stringify(value);
    if (!receipts.current.has(signature)) receipts.current.set(signature, productReceipt());
    return receipts.current.get(signature)!;
  };
  const act = async (action: () => Promise<void>) => {
    setPending(true); setError('');
    try { await action(); await refresh(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : 'The request could not be completed.'); }
    finally { setPending(false); }
  };
  const create = () => act(async () => {
    if (!bindingId) return;
    const body = { configuration_revision: revision, name, policy_markdown: policy,
      resource_arns: resources, tools: [...new Set(resources.map(arn => arn.startsWith('arn:aws:ecs:')
        ? 'ecs:DescribeServices' : 'lambda:GetFunctionConfiguration'))] };
    const created = await createOperationalReview(productId, projectId, bindingId, body, etag, key(body));
    setSelected(created.review_id);
  });
  const schedule = () => act(async () => {
    if (!bindingId || !review) return;
    const body = { configuration_revision: revision, scheduled_at: `${time}:00Z`, max_cost: allowance, mode: 'once' as const };
    await scheduleOperationalReview(productId, projectId, bindingId, review.review_id, body, etag, key([review.review_id, body]));
  });
  return <section className="blueprint-card devops-capability-card" aria-labelledby={title}>
    <header className="devops-capability-header"><h3 id={title}>Operational reviews</h3>
      <span className="devops-capability-status">{running ? 'Review in progress' : enabled ? 'Enabled' : 'Not enabled'}</span></header>
    <div className="devops-capability-description">
      <p>“Custom agents can create recommendations to surface findings, propose changes, or suggest operational enhancements based on their analysis.”</p>
      <a href="https://docs.aws.amazon.com/devopsagent/latest/userguide/custom-agents-custom-agent-outputs.html" target="_blank" rel="noreferrer">AWS documentation ↗</a>
    </div>
    <p className="devops-capability-scope">Uses the AWS account, region and verified workload above. Each schedule starts one AWS review; ADP collects its report automatically.</p>
    {!bindingId && <p>Connect and verify a workload above to set up an operational review.</p>}
    {bindingId && !enabled && <button type="button" disabled={!onEnable || pending} onClick={onEnable}>Enable operational reviews</button>}
    {bindingId && enabled && !authorized && <button type="button" disabled={!onAuthorize || pending} onClick={onAuthorize}>Authorize operational reviews</button>}
    {error && <p role="alert">{error}</p>}
    <label>Review<select value={selected} onChange={event => setSelected(event.target.value)}>
      <option value="">New operational review</option>
      {reviews.map(item => <option key={item.review_id} value={item.review_id}>{item.name}</option>)}
    </select></label>
    {!review ? <>
      <label>Review name<input value={name} onChange={event => setName(event.target.value)} placeholder="availability-review" /></label>
      <label>Operational policies<textarea value={policy} onChange={event => setPolicy(event.target.value)} rows={5}
        placeholder="Give each policy an ID and an expected value, for example: AV-1: The service must run at least two tasks." /></label>
      <fieldset><legend>Verified resources to review</legend>
        {resourceArns.filter(arn => arn.startsWith('arn:aws:ecs:') || arn.startsWith('arn:aws:lambda:')).map(arn =>
          <label key={arn}><input type="checkbox" checked={resources.includes(arn)} onChange={event =>
            setResources(current => event.target.checked ? [...current, arn] : current.filter(value => value !== arn))} />{arn}</label>)}
      </fieldset>
      <button type="button" disabled={!permitted || pending || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(name)
        || policy.length < 20 || !resources.length} onClick={() => void create()}>Create review</button>
    </> : <>
      <p>{review.definition.policy_markdown}</p>
      <p>Resources: {review.definition.resource_arns.join(', ')}</p>
      {review.last_error && <p role="status">{review.last_error.message}</p>}
      {review.state !== 'ready' && <button type="button" disabled={!permitted || pending} onClick={() => void act(async () => {
        if (bindingId) await reconcileOperationalReview(productId, projectId, bindingId, review.review_id);
      })}>Check AWS setup</button>}
      <label>Run once at (UTC)<input type="datetime-local" value={time} onChange={event => setTime(event.target.value)} /></label>
      <label>Maximum allowance (USD)<input type="number" min="0.01" step="0.01" value={allowance} onChange={event => setAllowance(event.target.value)} /></label>
      <p>The allowance uses this Product’s DevOps budget. AWS usage remains reserved until accounting is known.</p>
      <button type="button" disabled={!permitted || pending || review.state !== 'ready' || !time || Number(allowance) <= 0
        || review.runs.some(run => !terminal.has(run.state))} onClick={() => void schedule()}>Schedule one review</button>
      <div aria-live="polite"><h4>Review runs</h4>
        {!review.runs.length && <p>No runs yet.</p>}
        {review.runs.map(run => <article key={run.run_id}>
          <p><time dateTime={run.scheduled_at}>{new Date(run.scheduled_at).toLocaleString()}</time> — <strong>{status(run.state)}</strong></p>
          {run.last_error && <p>{run.last_error.message}</p>}
          {run.result_id ? <button type="button" disabled={!onViewRun} onClick={() => onViewRun?.(run)}>View findings and report</button>
            : !terminal.has(run.state) && <p>Updates arrive automatically; you can leave this page.</p>}
        </article>)}
      </div>
    </>}
  </section>;
}
