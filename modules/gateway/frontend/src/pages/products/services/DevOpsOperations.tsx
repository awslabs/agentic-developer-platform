import { useCallback, useEffect, useRef, useState } from 'react';
import { configureDevOpsPrevention, getDevOpsBinding, getDevOpsBindingOperation, getDevOpsPrevention, getDevOpsPublication, getDevOpsRun, launchDevOpsBrowser, listDevOpsBindings, listDevOpsEvents, listDevOpsFindings, listDevOpsResults, listDevOpsRuns, retryDevOpsPublication, startDevOpsBindingOperation, submitDevOpsRun, matchesSecurityScope, type BindingRequest, type DevOpsBinding, type DevOpsConfiguration, type DevOpsEvent, type DevOpsPrevention, type DevOpsResult, type DevOpsRun, type DevOpsRunInput, type SecurityBindingOperation, type SecurityFinding, type SecurityPublication, type Versioned } from '@/services/l5Services';
import { productReceipt, type RecordReference } from '@/services/products';
import DevOpsReleaseEvidence, { type DevOpsObservation } from './DevOpsReleaseEvidence';
import DevOpsKnowledgeEvidence from './DevOpsKnowledgeEvidence';
import type { NativeArrival } from '@/services/devopsKnowledgeEvidence';

interface Props { productId: string; projectId: string; configuration: Versioned<DevOpsConfiguration>; onAccessDenied: () => void }
const denied = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error && (error.status === 403 || error.status === 404);
const stale = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error && error.status === 412;

export default function DevOpsOperations({ productId, projectId, configuration, onAccessDenied }: Props) {
  const [bindings, setBindings] = useState<DevOpsBinding[]>([]);
  const [bindingId, setBindingId] = useState('');
  const [detail, setDetail] = useState<Versioned<DevOpsBinding> | null>(null);
  const [operation, setOperation] = useState<SecurityBindingOperation | null>(null);
  const [runs, setRuns] = useState<DevOpsRun[]>([]);
  const [results, setResults] = useState<DevOpsResult[]>([]);
  const [events, setEvents] = useState<DevOpsEvent[]>([]);
  const [prevention, setPrevention] = useState<DevOpsPrevention | null>(null);
  const [findings, setFindings] = useState<SecurityFinding[]>([]);
  const [publication, setPublication] = useState<SecurityPublication | null>(null);
  const [selectedResult, setSelectedResult] = useState('');
  const [capability, setCapability] = useState<DevOpsRunInput['capability']>('investigation');
  const [evidence, setEvidence] = useState<DevOpsObservation | null>(null);
  const [nativeArrival, setNativeArrival] = useState<NativeArrival | null>(null);
  const [evidenceRun, setEvidenceRun] = useState<string | null>(null);
  const [evidenceLaunch, setEvidenceLaunch] = useState<string | null>(null);
  const [issuedLaunchUrl, setIssuedLaunchUrl] = useState<{ url: string; expiresAt: string } | null>(null);
  const evidenceAttempts = useRef(new Set<string>());
  const selectEvidence = useCallback((value: DevOpsObservation | null) => { setEvidence(value); setEvidenceRun(null); setEvidenceLaunch(null); setIssuedLaunchUrl(null); }, []);
  const [runInput, setRunInput] = useState('{"kind":"investigation","question":"","resource_refs":[],"telemetry_refs":[]}');
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [loading, setLoading] = useState(true);
  const [readbackFailed, setReadbackFailed] = useState(true);
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState<{ kind: 'binding' | 'run'; receipt: string; request: BindingRequest | DevOpsRunInput; observationChallenge?: string } | null>(null);
  const generation = useRef(0);
  const selection = useRef('');

  const scope = configuration.value.scope;
  const matches = useCallback((value: { scope: DevOpsConfiguration['scope'] }) =>
    matchesSecurityScope(value.scope, scope, productId, projectId), [scope, productId, projectId]);
  const fail = useCallback((readError: unknown) => {
    setReadbackFailed(true);
    setDetail(null); setPrevention(null); setEvents([]); setFindings([]); setPublication(null); setSelectedResult(''); setOperation(null);
    if (denied(readError)) { setBindings([]); setDetail(null); setRuns([]); setResults([]); onAccessDenied(); }
    setError(denied(readError) ? 'DevOps access is unavailable for this project.' : 'DevOps readback is unavailable. Refresh before acting.');
  }, [onAccessDenied]);

  const refresh = useCallback(async () => {
    const request = ++generation.current;
    setLoading(true); setError('');
    setReadbackFailed(true);
    setBindings([]); setRuns([]); setResults([]); setDetail(null); setPrevention(null); setEvents([]);
    setFindings([]); setPublication(null); setSelectedResult(''); setBindingId(''); selection.current = '';
    try {
      const [bindingPage, runPage, resultPage] = await Promise.all([
        listDevOpsBindings(productId, projectId), listDevOpsRuns(productId, projectId), listDevOpsResults(productId, projectId),
      ]);
      if (request !== generation.current) return;
      if ([...bindingPage.items, ...runPage.items, ...resultPage.items].some(item => !matches(item))) throw { status: 403 };
      setBindings(bindingPage.items); setRuns(runPage.items); setResults(resultPage.items);
      setReadbackFailed(false);
      setDetail(null); setPrevention(null); setEvents([]); setFindings([]); setPublication(null);
      setBindingId(''); selection.current = '';
    } catch (readError) {
      if (request === generation.current) fail(readError);
    } finally { if (request === generation.current) setLoading(false); }
  }, [productId, projectId, matches, fail]);

  useEffect(() => { void refresh(); return () => { generation.current += 1; }; }, [refresh]);

  async function inspectBinding(id: string) {
    selection.current = id;
    const request = ++generation.current;
    setReadbackFailed(true);
    setBindingId(id); setDetail(null); setEvents([]); setPrevention(null); setError('');
    if (!id) { setReadbackFailed(false); return; }
    try {
      const current = await getDevOpsBinding(productId, projectId, id);
      if (request !== generation.current || id !== selection.current) return;
      if (!matches(current.value) || current.value.binding_id !== id || current.value.configuration_id !== configuration.value.configuration_id) throw { status: 403 };
      setDetail(current);
      const [currentPrevention, currentEvents] = await Promise.all([
        getDevOpsPrevention(productId, projectId, id), listDevOpsEvents(productId, projectId, id),
      ]);
      if (request !== generation.current || id !== selection.current) return;
      if (currentPrevention.binding_id !== id || currentPrevention.configuration_revision !== configuration.value.revision
        || currentEvents.items.some(item => item.binding_id !== id || !matches(item))) throw { status: 403 };
      setPrevention(currentPrevention); setEvents(currentEvents.items);
      setReadbackFailed(false);
    } catch (readError) { if (request === generation.current) { setDetail(null); fail(readError); } }
  }

  const ready = (capabilityName: string) => Boolean(!readbackFailed && !loading && !uncertain && detail && detail.value.state === 'ready' && detail.value.readiness.some(item =>
    item.capability === capabilityName && item.state === 'ready'
    && item.configuration_revision === configuration.value.revision && item.binding_generation === detail.value.generation
    && item.valid_until && Date.parse(item.valid_until) > Date.now()));

  async function startBinding(request: BindingRequest, receipt = productReceipt(), retry = false) {
    if (loading || busy || (readbackFailed && !retry) || (uncertain && !retry)) return;
    const generationAtStart = generation.current;
    setBusy(true); setError(''); setMessage('');
    try {
      const accepted = await startDevOpsBindingOperation(productId, projectId, request,
        request.binding_id ? detail?.etag : undefined, receipt);
      if (generationAtStart !== generation.current) return;
      setUncertain(null); setOperation(accepted.value); setMessage(`Binding operation ${accepted.value.operation_id}: ${accepted.value.state}. Refresh to check readback.`);
    } catch (requestError) {
      if (generationAtStart !== generation.current) return;
      if (denied(requestError)) fail(requestError);
      else if (stale(requestError)) { setReadbackFailed(true); setDetail(null); setError('Binding revision changed. Refresh and review before acting.'); }
      else { setUncertain({ kind: 'binding', receipt, request }); setError('Binding operation not confirmed. Retry only with its original receipt.'); }
    } finally { if (generationAtStart === generation.current) setBusy(false); }
  }

  async function startRun(request: DevOpsRunInput, receipt = productReceipt(), retry = false) {
    if (loading || busy || (readbackFailed && !retry) || (uncertain && !retry)) return;
    const generationAtStart = generation.current;
    setBusy(true); setError(''); setMessage('');
    const observed = evidence?.subject === 'run_submission' ? evidence : null;
    try {
      if (observed && (retry || evidenceAttempts.current.has(observed.challenge_id) || evidenceRun || Date.parse(observed.expires_at) <= Date.now())) throw new Error('Read the original evidence before retrying');
      if (observed) evidenceAttempts.current.add(observed.challenge_id);
      const accepted = observed
        ? await submitDevOpsRun(productId, projectId, request, observed.receipt, observed.challenge_id)
        : await submitDevOpsRun(productId, projectId, request, receipt);
      if (generationAtStart !== generation.current) return;
      if (!matches(accepted.value)) throw { status: 403 };
      if (observed) setEvidenceRun(accepted.value.run_id);
      setUncertain(null); setMessage(`Run ${accepted.value.run_id}: ${accepted.value.state}. Refresh for provider readback.`);
      setRuns(current => [accepted.value, ...current]);
    } catch (requestError) {
      if (generationAtStart !== generation.current) return;
      if (denied(requestError)) fail(requestError);
      else if (stale(requestError)) { setReadbackFailed(true); setDetail(null); setError('Run admission changed. Refresh configuration and binding before acting.'); }
      else { setUncertain({ kind: 'run', receipt: observed ? observed.receipt : receipt, request, ...(observed ? { observationChallenge: observed.challenge_id } : {}) }); setError(observed ? 'Read the original observation effect receipts before further action. Do not repeat an uncertain UI submission.' : 'Run submission not confirmed. Retry only with its original receipt.'); }
    } finally { if (generationAtStart === generation.current) setBusy(false); }
  }

  async function submitRun() {
    if (!detail || !ready(capability)) return;
    try {
      const input = JSON.parse(runInput) as DevOpsRunInput['devops_input'];
      const refs: RecordReference[] = [
        ...((input.resource_refs as RecordReference[] | undefined) ?? []),
        ...((input.telemetry_refs as RecordReference[] | undefined) ?? []),
      ];
      if (input.kind !== capability || (capability === 'investigation' && (!String(input.question ?? '').trim() || !Array.isArray(input.resource_refs) || !input.resource_refs.length))
        || refs.some(ref => ref.tenant_id !== scope.tenant_id || ref.project_id !== projectId)) throw new Error();
      await startRun({ service_id: 'devops', configuration_revision: configuration.value.revision, binding_id: detail.value.binding_id,
        capability, devops_input: input });
    } catch { setError('Choose a typed run input and scoped resource references for this capability.'); }
  }

  async function launch() {
    if (!detail || !ready('native_ui') || busy) return;
    setBusy(true); setError('');
    const request = generation.current;
    const observed = evidence?.subject === 'native_ui' ? evidence : null;
    try {
      if (observed && (evidenceAttempts.current.has(observed.challenge_id) || evidenceLaunch || Date.parse(observed.expires_at) <= Date.now())) throw new Error('Read the original launch receipt');
      if (observed) evidenceAttempts.current.add(observed.challenge_id);
      const response = observed
        ? await launchDevOpsBrowser(productId, projectId, detail.value.binding_id, configuration.value.revision, observed.challenge_id)
        : await launchDevOpsBrowser(productId, projectId, detail.value.binding_id, configuration.value.revision);
      if (request !== generation.current || detail.value.binding_id !== selection.current) return;
      if (response.binding_id !== detail.value.binding_id || !response.launch_url.startsWith('https://signin.aws.amazon.com/federation?')
        || Date.parse(response.expires_at) <= Date.now()) throw new Error();
      if (observed) {
        if (!response.observation_receipt_id) throw new Error('Launch receipt unavailable');
        setEvidenceLaunch(response.observation_receipt_id);
        setIssuedLaunchUrl({ url: response.launch_url, expiresAt: response.expires_at });
        setMessage('Your SSO launch is ready. Continue to the native UI, then return here to record your arrival.');
      } else window.location.assign(response.launch_url);
    } catch (launchError) { if (request === generation.current) { if (denied(launchError)) fail(launchError); else setError(observed ? 'Read the original observation launch receipts before further action. Do not repeat an uncertain SSO launch.' : 'Native launch is unavailable. Check your session and binding, then retry.'); } }
    finally { if (request === generation.current) setBusy(false); }
  }

  async function preventionAction(action: 'enable' | 'pause' | 'resume') {
    if (!detail || !prevention || busy || (action === 'enable' && !ready('prevention'))) return;
    setBusy(true); setError('');
    const request = generation.current;
    try {
      const updated = await configureDevOpsPrevention(productId, projectId, detail.value.binding_id, configuration.value.revision, action, detail.etag);
      if (request === generation.current) { setPrevention(updated); setReadbackFailed(true); setMessage(`Prevention ${action} requested. Check observed schedule before treating it as active.`); }
    } catch (changeError) { if (request === generation.current) { if (denied(changeError)) fail(changeError); else { setReadbackFailed(true); setError(stale(changeError) ? 'Prevention revision changed. Refresh binding before another action.' : 'Prevention change unconfirmed. Refresh readback before another action.'); } } }
    finally { if (request === generation.current) setBusy(false); }
  }

  async function inspectResult(result: DevOpsResult) {
    const request = ++generation.current;
    setSelectedResult(result.result_id); setFindings([]); setPublication(null); setError('');
    try {
      const [found, published] = await Promise.all([
        listDevOpsFindings(productId, projectId, result.result_id),
        result.publication_id ? getDevOpsPublication(productId, projectId, result.publication_id) : Promise.resolve(null),
      ]);
      if (request !== generation.current) return;
      if (found.items.some(item => item.source_refs.some(ref => ref.tenant_id !== scope.tenant_id || ref.project_id !== projectId))) throw { status: 403 };
      setFindings(found.items); setPublication(published);
    } catch (readError) { if (request === generation.current) fail(readError); }
  }

  return <section aria-label="DevOps operations" className="blueprint-card product-card space-y-4">
    <h2>DevOps operations</h2>
    <p>Native actions can incur provider costs. A saved Profile or draft does not grant readiness; fresh binding readback is required.</p>
    {loading && <p role="status">Loading DevOps bindings, runs and results…</p>}
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    <button type="button" onClick={() => void refresh()} disabled={loading || busy}>Refresh DevOps readback</button>
    <p>{bindings.length ? `${bindings.length} bindings` : 'No DevOps bindings. Create one only after reviewing this configuration.'}</p>
    <button type="button" disabled={loading || readbackFailed || busy || Boolean(uncertain) || configuration.value.state === 'disabled'} onClick={() => void startBinding({ action: 'create', configuration_revision: configuration.value.revision })}>Create provider binding</button>
    {uncertain && !uncertain.observationChallenge && <button type="button" disabled={busy} onClick={() => {
      const pending = uncertain;
      setUncertain(null);
      void (pending.kind === 'binding' ? startBinding(pending.request as BindingRequest, pending.receipt, true) : startRun(pending.request as DevOpsRunInput, pending.receipt, true));
    }}>Retry original receipt</button>}
    {operation && <div>Binding operation {operation.operation_id}: {operation.state}. {operation.gaps.join(', ')}
      <button type="button" onClick={() => void getDevOpsBindingOperation(productId, projectId, operation.operation_id).then(setOperation).catch(fail)}>Check operation</button>
    </div>}
    <label>Existing DevOps bindings <select value={bindingId} onChange={event => void inspectBinding(event.target.value)}><option value="">Select a binding</option>{bindings.map(item => <option key={item.binding_id} value={item.binding_id}>{item.binding_id} ({item.state})</option>)}</select></label>
    {detail && <div>
      {issuedLaunchUrl && <button type="button" onClick={() => { if (evidence && Date.parse(evidence.expires_at) > Date.now() && Date.parse(issuedLaunchUrl.expiresAt) > Date.now()) window.open(issuedLaunchUrl.url, '_blank', 'noopener,noreferrer'); else setError('The issued SSO launch expired. Read its original receipt before further action.'); }}>Continue with issued SSO launch</button>}
      <DevOpsReleaseEvidence productId={productId} projectId={projectId} bindingId={detail.value.binding_id} configurationId={configuration.value.configuration_id} revision={configuration.value.revision} runId={evidenceRun} launchReceipt={evidenceLaunch} onSelect={selectEvidence} onNativeArrival={setNativeArrival} />
      <DevOpsKnowledgeEvidence key={`${detail.value.binding_id}:${detail.value.generation}:${configuration.value.revision}`} selection={{ tenant_id: scope.tenant_id, product_id: productId, project_id: projectId, configuration_id: configuration.value.configuration_id, configuration_revision: configuration.value.revision, binding_id: detail.value.binding_id, binding_generation: detail.value.generation }} disabled={configuration.value.state === 'disabled'} nativeArrival={nativeArrival} onAccessDenied={onAccessDenied} />
      <p>Binding {detail.value.binding_id}: {detail.value.state}; ownership: {detail.value.ownership}; generation {detail.value.generation}.</p>
      <p>Binding gaps: {detail.value.gaps.join(', ') || 'none reported'}</p>
      <ul>{detail.value.readiness.map(item => <li key={item.capability}>{item.capability}: {item.state} ({item.reason_codes.join(', ') || 'no reason'}); {ready(item.capability) ? 'current' : 'stale or unverified'}</li>)}</ul>
      <ul>{detail.value.assets?.map((item, index) => <li key={index}>Asset {item.kind}: {item.status}{item.reason ? ` (${item.reason})` : ''}</li>)}</ul>
      <button type="button" disabled={readbackFailed || busy || Boolean(uncertain)} onClick={() => void startBinding({ action: 'check', configuration_revision: configuration.value.revision, binding_id: detail.value.binding_id })}>Check binding</button>
      <button type="button" disabled={!ready('native_ui') || busy} onClick={() => void launch()}>Open native DevOps UI</button>
      {prevention && <div><p>Prevention: {prevention.status}; desired: {prevention.desired.enabled ? 'enabled' : 'disabled'}; observed: {prevention.observed ? 'read back' : 'not observed'}. {prevention.reason ?? ''}</p>
        {(['enable', 'pause', 'resume'] as const).map(action => <button type="button" key={action} disabled={readbackFailed || busy || (action === 'enable' && !ready('prevention'))} onClick={() => void preventionAction(action)}>{action} prevention</button>)}
      </div>}
      <p>Native-origin events: {events.length || 'none observed'}.</p>
      <ul>{events.map(item => <li key={item.event_id}>{item.event_id}: {item.state} (native event){item.result_ref ? `; result ${item.result_ref.record_id}` : ''}</li>)}</ul>
      <label>Run capability <select value={capability} onChange={event => setCapability(event.target.value as DevOpsRunInput['capability'])}>{(['investigation', 'release_readiness', 'release_verification'] as const).map(item => <option key={item} value={item}>{item}</option>)}</select></label>
      <label>Typed run input (JSON) <textarea value={runInput} onChange={event => setRunInput(event.target.value)} /></label>
      <button type="button" disabled={!ready(capability) || busy || Boolean(uncertain)} onClick={() => void submitRun()}>Submit DevOps run</button>
    </div>}
    <h3>Work and results</h3>
    <ul>{runs.map(item => <li key={item.run_id}>Run {item.run_id}: {item.state}; origin {item.origin ?? 'ADP submitted'}
      <button type="button" onClick={() => void getDevOpsRun(productId, projectId, item.run_id).then(current => {
        if (!matches(current.value)) throw { status: 403 };
        setRuns(existing => existing.map(run => run.run_id === item.run_id ? current.value : run));
      }).catch(fail)}>Refresh run</button></li>)}</ul>
    <ul>{results.map(item => <li key={item.result_id}>Result {item.result_id}: {item.coverage} coverage; origin {item.origin ?? 'ADP submitted'}; outcome {item.provider_outcome ?? 'unknown'}; publication {item.publication_id ?? 'none'}
      <button type="button" onClick={() => void inspectResult(item)}>View findings and publication</button></li>)}</ul>
    {selectedResult && <div><p>Result {selectedResult}: {findings.length} findings read back.</p>
      <ul>{findings.map(item => <li key={item.finding_id}>{item.claim}: {item.validation}</li>)}</ul>
      {publication && <p>Context publication {publication.publication_id}: {publication.state}.
        {['retry_wait', 'unavailable'].includes(publication.state) && <button type="button" disabled={busy} onClick={() => void retryDevOpsPublication(productId, projectId, publication.publication_id, 'Retry scoped Context publication').then(setPublication).catch(fail)}>Retry publication</button>}
      </p>}
    </div>}
  </section>;
}
