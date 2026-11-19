import { useEffect, useRef, useState, type ComponentProps } from 'react';
import { getSecurityRun, listSecurityRuns, matchesSecurityScope, type SecurityRun } from '@/services/l5Services';
import SecurityResults from './SecurityResults';
import { SecurityBadge, securityCapabilityName, securityDate } from './SecurityPresentation';

type Props = ComponentProps<typeof SecurityResults>;
const denied = (error: unknown) => [403, 404].includes((error as { status?: number })?.status ?? 0);
const active = (run: SecurityRun) => ['admitted', 'materializing', 'queued', 'submitting', 'running', 'collecting', 'cancel_requested', 'outcome_unknown'].includes(run.state)
  || run.monitoring?.state === 'recovery_pending';

/** A read-only run picker inside Results; setup and run admission stay separate. */
export default function SecurityResultsBrowser(props: Props) {
  return <RunResults key={JSON.stringify([props.productId, props.projectId, props.configuration?.value.scope])} {...props} />;
}

function RunResults(props: Props) {
  const { productId, projectId, configuration, selectedRunId, onAccessDenied } = props;
  const [choice, setChoice] = useState({ from: selectedRunId, id: selectedRunId ?? '' });
  useEffect(() => { setChoice({ from: selectedRunId, id: selectedRunId ?? '' }); }, [selectedRunId]);
  // Follow a different selection from Runs immediately, including on the first
  // render, without showing a previous run's findings for one effect cycle.
  const runId = choice.from === selectedRunId ? choice.id : selectedRunId ?? '';
  const [runs, setRuns] = useState<SecurityRun[]>([]);
  const [run, setRun] = useState<SecurityRun | null>(null);
  const [cursor, setCursor] = useState<string>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [revoked, setRevoked] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const generation = useRef(0);
  const paging = useRef(false);
  const onDenied = useRef(onAccessDenied); onDenied.current = onAccessDenied;
  const scope = configuration?.value.scope;
  const currentRun = run?.run_id === runId ? run : null;

  useEffect(() => {
    const request = ++generation.current;
    if (!scope || revoked) return;
    setLoading(true);
    void listSecurityRuns(productId, projectId).then(page => {
      if (generation.current !== request) return;
      if (page.items.some(item => !matchesSecurityScope(item.scope, scope, productId, projectId))) throw { status: 403 };
      setRuns(page.items); setCursor(page.next_cursor); setError('');
    }).catch(cause => {
      if (generation.current !== request) return;
      if (denied(cause)) { setRevoked(true); onDenied.current?.(); }
      setError('Run history is unavailable. Refresh to try again.');
    }).finally(() => { if (generation.current === request) setLoading(false); });
    return () => { generation.current = request + 1; };
  }, [productId, projectId, scope, refresh, revoked]);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    setRun(null);
    if (!scope || !runId || revoked) return;
    async function read() {
      try {
        const current = (await getSecurityRun(productId, projectId, runId)).value;
        if (cancelled) return;
        if (current.run_id !== runId || !matchesSecurityScope(current.scope, scope, productId, projectId)) throw { status: 403 };
        setRun(previous => previous?.run_id === current.run_id && previous.revision > current.revision ? previous : current);
        setError('');
        if (active(current)) timer = window.setTimeout(() => void read(), 15_000);
      } catch (cause) {
        if (cancelled) return;
        if (denied(cause)) { setRevoked(true); onDenied.current?.(); }
        else timer = window.setTimeout(() => void read(), 15_000);
        setError('Run status could not be refreshed. Showing the last confirmed status.');
      }
    }
    void read();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [productId, projectId, scope, runId, refresh, revoked]);

  async function more() {
    if (!cursor || !scope || paging.current || revoked) return;
    const request = generation.current;
    paging.current = true; setLoading(true);
    try {
      const page = await listSecurityRuns(productId, projectId, cursor);
      if (generation.current !== request) return;
      if (page.items.some(item => !matchesSecurityScope(item.scope, scope, productId, projectId))) throw { status: 403 };
      setRuns(previous => [...previous.filter(item => !page.items.some(next => next.run_id === item.run_id)), ...page.items]);
      setCursor(page.next_cursor); setError('');
    } catch (cause) {
      if (generation.current !== request) return;
      if (denied(cause)) { setRevoked(true); onDenied.current?.(); }
      setError('Older runs could not be loaded. Try again.');
    } finally { paging.current = false; if (generation.current === request) setLoading(false); }
  }
  if (!configuration || revoked) return <p role="status">Security results are unavailable for this workspace.</p>;
  const choices = currentRun ? [currentRun, ...runs.filter(item => item.run_id !== currentRun.run_id)] : runs;
  return <div className="security-results-browser">
    <div className="security-results-toolbar">
      <label>Run<select value={runId} onChange={event => setChoice({ from: selectedRunId, id: event.target.value })}>
        <option value="">Select a run</option>
        {runId && !choices.some(item => item.run_id === runId) && <option value={runId}>Selected run · {runId.slice(0, 8)}</option>}
        {choices.map(item => <option key={item.run_id} value={item.run_id}>
          {securityCapabilityName(item.input?.capability)} · {securityDate(item.monitoring?.last_successful_poll_at)} · {item.state.replace(/_/g, ' ')} · {item.run_id.slice(0, 8)}
        </option>)}
      </select></label>
      <button type="button" disabled={loading} onClick={() => setRefresh(value => value + 1)}>Refresh runs</button>
      {cursor && <button type="button" disabled={loading} onClick={() => void more()}>Load older runs</button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {currentRun && <div className="security-result-run-status"><span>Scan</span><SecurityBadge value={currentRun.state} />
      {active(currentRun) && <span className="product-muted">Updating automatically</span>}
      {currentRun.continuum_target_detail && <span>Branch: <strong>{currentRun.continuum_target_detail.selector.record_revision}</strong></span>}
    </div>}
    {runId ? <SecurityResults {...props} selectedRunId={runId} selectedRunRevision={currentRun?.revision ?? (runId === selectedRunId ? props.selectedRunRevision : undefined)} />
      : <p className="security-empty">{loading ? 'Loading runs…' : runs.length ? 'Select a run to see its findings and remediation.' : 'No Security runs are available yet.'}</p>}
  </div>;
}
