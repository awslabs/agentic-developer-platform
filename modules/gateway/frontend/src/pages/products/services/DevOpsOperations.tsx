import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { devOpsSetupDraft } from '@/services/l5OwnerConsent';
import { securityReadinessSummary } from '@/services/l5Services';
import { configureDevOpsPrevention, getDevOpsBinding, getDevOpsBindingOperation, getDevOpsPrevention, getDevOpsPublication, getDevOpsRun, launchDevOpsBrowser, listDevOpsBindings, listDevOpsEvents, listDevOpsFindings, listDevOpsResults, listDevOpsRuns, retryDevOpsPublication, startDevOpsBindingOperation, submitDevOpsRun, matchesSecurityScope, type BindingRequest, type DevOpsBinding, type DevOpsConfiguration, type DevOpsEvent, type DevOpsPrevention, type DevOpsResult, type DevOpsRun, type DevOpsRunInput, type SecurityBindingOperation, type SecurityFinding, type SecurityPublication, type Versioned } from '@/services/l5Services';
import { productReceipt, type RecordReference } from '@/services/products';
import DevOpsReleaseEvidence, { type DevOpsObservation } from './DevOpsReleaseEvidence';
import DevOpsKnowledgeEvidence from './DevOpsKnowledgeEvidence';
import DevOpsInvestigationInput from './DevOpsInvestigationInput';
import type { NativeArrival } from '@/services/devopsKnowledgeEvidence';
import { checkInvestigationReadiness, investigationGapAction, investigationReadbackMatches, type InvestigationReadiness } from '@/services/devOpsReadiness';

export interface DevOpsOperationSections {
  status: ReactNode;
  setup: ReactNode;
  capabilities: ReactNode;
  runs: ReactNode;
  results: ReactNode;
}
interface Props {
  productId: string;
  projectId: string;
  configuration: Versioned<DevOpsConfiguration>;
  onAccessDenied: () => void;
  children?: (sections: DevOpsOperationSections) => ReactNode;
}
const denied = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error && (error.status === 403 || error.status === 404);
const stale = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error && error.status === 412;

export default function DevOpsOperations({ productId, projectId, configuration, onAccessDenied, children }: Props) {
  const [bindings, setBindings] = useState<DevOpsBinding[]>([]);
  const [bindingId, setBindingId] = useState('');
  const [detail, setDetail] = useState<Versioned<DevOpsBinding> | null>(null);
  const [operation, setOperation] = useState<SecurityBindingOperation | null>(null);
  const [runs, setRuns] = useState<DevOpsRun[]>([]);
  const [results, setResults] = useState<DevOpsResult[]>([]);
  const [events, setEvents] = useState<DevOpsEvent[]>([]);
  const [prevention, setPrevention] = useState<DevOpsPrevention | null>(null);
  const [preventionError, setPreventionError] = useState('');
  const [investigationCheck, setInvestigationCheck] = useState<{ value: InvestigationReadiness; configuration: Versioned<DevOpsConfiguration>; binding: Versioned<DevOpsBinding> } | null>(null);
  const [checkingInvestigation, setCheckingInvestigation] = useState(false);
  const checkGeneration = useRef(0);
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
  const settings = configuration.value.settings;
  // Eligibility to request setup only. The server independently checks the exact
  // owner grant, its expiry, saved scope and current connection evidence.
  const setupDraft = devOpsSetupDraft(settings);
  const preventionConfigured = settings.capabilities.includes('prevention');
  const invalidateInvestigation = useCallback(() => { checkGeneration.current += 1; setInvestigationCheck(null); setCheckingInvestigation(false); }, []);
  useEffect(() => { invalidateInvestigation(); }, [configuration, invalidateInvestigation]);
  useEffect(() => {
    if (!investigationCheck?.value.ready) return;
    const timer = window.setTimeout(() => setInvestigationCheck(current => current === investigationCheck
      ? { ...current, value: { ...current.value, ready: false, gaps: ['readiness_expired'] } } : current),
    Math.max(0, Date.parse(investigationCheck.value.valid_until ?? '') - Date.now()));
    return () => window.clearTimeout(timer);
  }, [investigationCheck]);

  const matches = useCallback((value: { scope: DevOpsConfiguration['scope'] }) =>
    matchesSecurityScope(value.scope, scope, productId, projectId), [scope, productId, projectId]);
  const fail = useCallback((readError: unknown) => {
    setReadbackFailed(true);
    invalidateInvestigation(); setPreventionError('');
    setDetail(null); setPrevention(null); setEvents([]); setFindings([]); setPublication(null); setSelectedResult(''); setOperation(null);
    if (denied(readError)) { setBindings([]); setDetail(null); setRuns([]); setResults([]); onAccessDenied(); }
    setError(denied(readError) ? 'DevOps access is unavailable for this project.' : 'DevOps readback is unavailable. Refresh before acting.');
  }, [onAccessDenied, invalidateInvestigation]);

  const refresh = useCallback(async () => {
    const request = ++generation.current;
    setLoading(true); setError('');
    invalidateInvestigation(); setPreventionError('');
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
  }, [productId, projectId, matches, fail, invalidateInvestigation]);

  useEffect(() => { void refresh(); return () => { generation.current += 1; }; }, [refresh]);

  async function inspectBinding(id: string) {
    selection.current = id;
    const request = ++generation.current;
    setReadbackFailed(true);
    invalidateInvestigation(); setPreventionError('');
    setBindingId(id); setDetail(null); setEvents([]); setPrevention(null); setError('');
    if (!id) { setReadbackFailed(false); return; }
    try {
      const current = await getDevOpsBinding(productId, projectId, id);
      if (request !== generation.current || id !== selection.current) return;
      if (!matches(current.value) || current.value.binding_id !== id || current.value.configuration_id !== configuration.value.configuration_id) throw { status: 403 };
      setDetail(current);
      const currentEvents = await listDevOpsEvents(productId, projectId, id);
      if (request !== generation.current || id !== selection.current) return;
      if (currentEvents.items.some(item => item.binding_id !== id || !matches(item))) throw { status: 403 };
      setEvents(currentEvents.items);
      setReadbackFailed(false);
      if (preventionConfigured) {
        try {
          const currentPrevention = await getDevOpsPrevention(productId, projectId, id);
          if (request !== generation.current || id !== selection.current) return;
          if (currentPrevention.binding_id !== id || currentPrevention.configuration_revision !== configuration.value.revision) throw new Error('Prevention scope changed');
          setPrevention(currentPrevention);
        } catch {
          if (request !== generation.current || id !== selection.current) return;
          setPrevention(null);
          setPreventionError('Prevention status is unavailable for this saved configuration and consent. Review its separate owner authorization and refresh the binding before using prevention controls. Investigation requires its own readiness check below.');
        }
      }
    } catch (readError) { if (request === generation.current) { setDetail(null); fail(readError); } }
  }

  const currentInvestigation = investigationCheck?.configuration === configuration && investigationCheck.binding === detail ? investigationCheck.value : null;
  const ready = (capabilityName: string) => Boolean(!readbackFailed && !loading && !uncertain && detail && detail.value.state === 'ready' && !detail.value.gaps.length
    && (capabilityName === 'investigation' ? !checkingInvestigation && currentInvestigation?.ready && Date.parse(currentInvestigation.valid_until ?? '') > Date.now()
      : detail.value.readiness.some(item =>
    item.capability === capabilityName && item.state === 'ready'
    && item.configuration_revision === configuration.value.revision && item.binding_generation === detail.value.generation
    && item.valid_until && Date.parse(item.valid_until) > Date.now())));

  async function checkInvestigation() {
    if (!detail || busy || checkingInvestigation || readbackFailed || !settings.enabled || !settings.capabilities.includes('investigation')) return;
    invalidateInvestigation(); const request = checkGeneration.current;
    setCheckingInvestigation(true); setError('');
    try {
      const value = await checkInvestigationReadiness(productId, projectId);
      if (request !== checkGeneration.current) return;
      if (!investigationReadbackMatches(value, configuration, detail)) throw new Error('Investigation scope changed');
      setInvestigationCheck({ value, configuration, binding: detail });
    } catch (checkError) {
      const code = (checkError as { detail?: { code?: unknown } })?.detail?.code;
      if (request === checkGeneration.current) setError(typeof code === 'string'
        ? investigationGapAction(code)
        : 'Investigation readiness could not be confirmed for this configuration and binding. Refresh their current revisions, review owner consent and resource verification in Setup, then check again.');
    } finally { if (request === checkGeneration.current) setCheckingInvestigation(false); }
  }

  async function startBinding(request: BindingRequest, receipt = productReceipt(), retry = false) {
    if (loading || busy || (readbackFailed && !retry) || (uncertain && !retry)) return;
    const generationAtStart = generation.current;
    invalidateInvestigation();
    setBusy(true); setError(''); setMessage('');
    try {
      const accepted = await startDevOpsBindingOperation(productId, projectId, request,
        request.binding_id ? detail?.etag : undefined, receipt);
      if (generationAtStart !== generation.current) return;
      setUncertain(null); setOperation(accepted.value); setReadbackFailed(true); setMessage(`Binding operation ${accepted.value.operation_id}: ${accepted.value.state}. Refresh to check readback.`);
    } catch (requestError) {
      if (generationAtStart !== generation.current) return;
      const code = (requestError as { detail?: { code?: string } })?.detail?.code;
      if (code && ['delegation_denied', 'setup_consent_required'].includes(code)) {
        setUncertain(null);
        setError('Provider setup needs current owner authorization for this exact saved configuration. Ask the Product owner to review and grant setup consent in Owner consent, then return to provider setup. No binding operation was admitted.');
      } else if (denied(requestError)) fail(requestError);
      else if (stale(requestError)) { setReadbackFailed(true); setDetail(null); setError('Binding revision changed. Refresh and review before acting.'); }
      else { setUncertain({ kind: 'binding', receipt, request }); setError('Binding operation not confirmed. Retry only with its original receipt.'); }
    } finally { if (generationAtStart === generation.current) setBusy(false); }
  }

  async function startRun(request: DevOpsRunInput, receipt = productReceipt(), retry = false) {
    if (loading || busy || (readbackFailed && !retry) || (uncertain && !retry)) return;
    const generationAtStart = generation.current;
    invalidateInvestigation();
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
      const code = (requestError as { detail?: { code?: string } })?.detail?.code;
      if (code && ['delegation_denied', 'delegation_scope_changed', 'binding_or_delegation_unavailable', 'execution_policy_unavailable', 'selected_connection_unavailable', 'configuration_disabled', 'work_queue_unavailable', 'integration_not_ready'].includes(code)) {
        setUncertain(null);
        setError(`${investigationGapAction(code)} Your question and resource selection remain in this draft. Check readiness again before submitting.`);
      } else if (denied(requestError)) fail(requestError);
      else if (stale(requestError)) { setReadbackFailed(true); setDetail(null); setError('Run admission changed. Refresh configuration and binding before acting.'); }
      else { setUncertain({ kind: 'run', receipt: observed ? observed.receipt : receipt, request, ...(observed ? { observationChallenge: observed.challenge_id } : {}) }); setError(observed ? 'Read the original observation effect receipts before further action. Do not repeat an uncertain UI submission.' : 'Run submission not confirmed. Retry only with its original receipt.'); }
    } finally { if (generationAtStart === generation.current) setBusy(false); }
  }

  async function submitRun() {
    if (!detail || !settings.enabled || !settings.capabilities.includes(capability) || capability !== 'investigation' || !ready(capability)) return;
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
    if (!detail || !prevention || busy || action !== 'pause') return;
    setBusy(true); setError('');
    invalidateInvestigation();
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

  const status = <>
    {loading && <p role="status">Loading DevOps bindings, runs and results…</p>}
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    <button type="button" onClick={() => void refresh()} disabled={loading || busy}>Refresh DevOps readback</button>
  </>;
  const retryReceipt = (kind: 'binding' | 'run') => uncertain?.kind === kind && !uncertain.observationChallenge && <button type="button" disabled={busy} onClick={() => {
    const pending = uncertain;
    setUncertain(null);
    void (pending.kind === 'binding' ? startBinding(pending.request as BindingRequest, pending.receipt, true) : startRun(pending.request as DevOpsRunInput, pending.receipt, true));
  }}>Retry original receipt</button>;
  const setup = <>
    <h3>Provider setup and readiness</h3>
    <p>Creating a space requires a saved setup draft and current owner setup consent. Provider setup can incur costs; a saved draft does not grant consent.</p>
    <p>For a new space, select only Investigation and Create a scoped space, with integrations, native actions, prevention and triggers disabled. The Product owner must review and grant setup consent in the Owner consent panel before requesting creation here.</p>
    {!setupDraft && <p role="status">New-space setup is unavailable for this saved selection. Prepare the disabled Investigation setup draft described above. Existing bindings remain available for inspection.</p>}
    <details><summary>Owner setup and activation steps</summary>
      <ol><li>Use Owner consent above to review the saved new-space setup scope and grant it with an explicit expiry.</li>
      <li>Request creation here, then inspect the retained operation until setup succeeds.</li>
      <li>Use Verify resources and activate Investigation in Setup to verify the selected Lambda and log group, then activate the space with bounded limits and a hard budget. Activation requires fresh native evidence that its goals are disabled.</li>
      <li>Grant execution consent for the new configuration revision, then refresh configuration and binding readback here.</li></ol>
      <p>Use Owner consent above for setup and execution grants, and Verify resources and activate Investigation below for resource consent and activation. Setup consent does not authorize investigations or native UI access.</p>
    </details>
    <p>{bindings.length ? `${bindings.length} bindings` : 'No DevOps bindings. Create one only after reviewing this configuration.'}</p>
    <button type="button" disabled={loading || readbackFailed || busy || Boolean(uncertain) || !setupDraft} onClick={() => void startBinding({ action: 'create', configuration_revision: configuration.value.revision })}>Create provider binding</button>
    {retryReceipt('binding')}
    {operation && <div>Binding operation {operation.operation_id}: {operation.state}. {operation.gaps.join(', ')}
      <button type="button" onClick={() => void getDevOpsBindingOperation(productId, projectId, operation.operation_id).then(setOperation).catch(fail)}>Check operation</button>
    </div>}
    <label>Existing DevOps bindings <select value={bindingId} onChange={event => void inspectBinding(event.target.value)}><option value="">Select a binding</option>{bindings.map(item => <option key={item.binding_id} value={item.binding_id}>{item.binding_id} ({item.state})</option>)}</select></label>
    {detail && <div>
      <p>Binding {detail.value.binding_id}: {detail.value.state}; ownership: {detail.value.ownership}; generation {detail.value.generation}.</p>
      <p>Binding gaps: {detail.value.gaps.join(', ') || 'none reported'}</p>
      <ul>{detail.value.assets?.map((item, index) => <li key={index}>Asset {item.kind}: {item.status}{item.reason ? ` (${item.reason})` : ''}</li>)}</ul>
      <button type="button" disabled={readbackFailed || busy || Boolean(uncertain)} onClick={() => void startBinding({ action: 'check', configuration_revision: configuration.value.revision, binding_id: detail.value.binding_id })}>Check binding</button>
    </div>}
  </>;
  const capabilities = <>
    <h3>Capability readiness</h3>
    {detail ? <ul>{detail.value.readiness.map((item, index) => <li key={`${item.capability ?? item.kind ?? 'observation'}:${index}`}>{securityReadinessSummary([item])}; {item.capability ? ready(item.capability) ? 'current' : 'stale or unverified' : 'observation only; capability readiness is not confirmed'}</li>)}</ul>
      : <p>Select a provider binding in Setup to check which capabilities are ready.</p>}
  </>;
  const runControls = <>
    <p>Run a selected capability with current binding readback. Native actions can incur provider costs.</p>
    <p>Manual runs require an active configuration and an enabled manual trigger for the selected binding and exact inputs. Complete Investigation activation and owner execution consent in Setup, then refresh here. Saving a draft does not activate a trigger.</p>
    {retryReceipt('run')}
    {detail ? <div className="space-y-4">
      <button type="button" disabled={!ready('native_ui') || busy} onClick={() => void launch()}>Open native DevOps UI</button>
      {!ready('native_ui') && <p>DevOps UI launch is unavailable for the current setup and authorization. The platform must provide current launch readiness before this action can be used.</p>}
      {issuedLaunchUrl && <button type="button" onClick={() => { if (evidence && Date.parse(evidence.expires_at) > Date.now() && Date.parse(issuedLaunchUrl.expiresAt) > Date.now()) window.open(issuedLaunchUrl.url, '_blank', 'noopener,noreferrer'); else setError('The issued SSO launch expired. Read its original receipt before further action.'); }}>Continue with issued SSO launch</button>}
      <label>Run capability <select value={capability} onChange={event => setCapability(event.target.value as DevOpsRunInput['capability'])}>{(['investigation', 'release_readiness', 'release_verification'] as const).map(item => <option key={item} value={item} disabled={item !== 'investigation'}>{item}{item !== 'investigation' ? ' — Not available yet' : ''}</option>)}</select></label>
      {capability === 'investigation' && <DevOpsInvestigationInput configuration={configuration.value} bindingId={detail.value.binding_id}
        value={runInput} onChange={setRunInput} disabled={busy || readbackFailed || Boolean(uncertain)} />}
      <details>
        <summary>Advanced run settings</summary>
        <p>{capability === 'release_readiness'
          ? 'Release readiness requires a repository commit, distinct immutable base and head revisions, and current native eligibility for that change.'
          : 'Investigation requires a question and at least one authorized resource reference. Telemetry references must belong to this project.'}</p>
        <label>Typed run input (JSON) <textarea value={runInput} onChange={event => setRunInput(event.target.value)} /></label>
      </details>
      <button type="button" disabled={!detail || busy || checkingInvestigation || readbackFailed || !settings.enabled || !settings.capabilities.includes('investigation')} onClick={() => void checkInvestigation()}>Check Investigation readiness</button>
      {currentInvestigation && <div role="status"><p>Investigation: {ready('investigation') ? 'ready to request admission' : 'not ready; check again after resolving the reported gaps'}. Submission still rechecks consent, resources and budget.</p>
        {currentInvestigation.gaps.map(code => <p key={code}>{investigationGapAction(code)} <small>({code})</small></p>)}
      </div>}
      <button type="button" disabled={!settings.enabled || !settings.capabilities.includes(capability) || capability !== 'investigation' || !ready(capability) || busy || Boolean(uncertain)} onClick={() => void submitRun()}>Submit DevOps run</button>
      <h3>Prevention schedule</h3>
      <p>New prevention schedules: Not available yet. Native goal controls exist, but activation of a prevention configuration is not supported yet. Existing schedule status remains visible; an authorized owner can request a pause.</p>
      {preventionError && <p role="status">{preventionError}</p>}
      {prevention && <div><p>Prevention: {prevention.status}; desired: {prevention.desired.enabled ? 'enabled' : 'disabled'}; observed: {prevention.observed ? 'read back' : 'not observed'}. {prevention.reason ?? ''}</p>
        {(['enable', 'pause', 'resume'] as const).map(action => <button type="button" key={action} disabled={readbackFailed || busy || action !== 'pause'} onClick={() => void preventionAction(action)}>{action} prevention</button>)}
      </div>}
    </div> : <p>Select a ready provider binding in Setup before starting a run or changing prevention.</p>}
    <h3>Run history</h3>
    {!runs.length && <p>No DevOps runs are available in the current readback.</p>}
    <ul>{runs.map(item => <li key={item.run_id}>Run {item.run_id}: {item.state}; origin {item.origin ?? 'ADP submitted'}
      <button type="button" onClick={() => void getDevOpsRun(productId, projectId, item.run_id).then(current => {
        if (!matches(current.value)) throw { status: 403 };
        setRuns(existing => existing.map(run => run.run_id === item.run_id ? current.value : run));
      }).catch(fail)}>Refresh run</button></li>)}</ul>
  </>;
  const resultReadback = <>
    {!results.length && <p>No DevOps results are available in the current readback.</p>}
    <ul>{results.map(item => <li key={item.result_id}>Result {item.result_id}: {item.coverage} coverage; origin {item.origin ?? 'ADP submitted'}; outcome {item.provider_outcome ?? 'unknown'}; publication {item.publication_id ?? 'none'}
      <button type="button" onClick={() => void inspectResult(item)}>View findings and publication</button></li>)}</ul>
    {selectedResult && <div><p>Result {selectedResult}: {findings.length} findings read back.</p>
      <ul>{findings.map(item => <li key={item.finding_id}>{item.claim}: {item.validation}</li>)}</ul>
      {publication && <p>Context publication {publication.publication_id}: {publication.state}.
        {['retry_wait', 'unavailable'].includes(publication.state) && <button type="button" disabled={busy} onClick={() => void retryDevOpsPublication(productId, projectId, publication.publication_id, 'Retry scoped Context publication').then(setPublication).catch(fail)}>Retry publication</button>}
      </p>}
    </div>}
    {detail && <>
      <h3>Native events and evidence</h3>
      <p>Native-origin events: {events.length || 'none observed'}.</p>
      <ul>{events.map(item => <li key={item.event_id}>{item.event_id}: {item.state} (native event){item.result_ref ? `; result ${item.result_ref.record_id}` : ''}</li>)}</ul>
      <DevOpsReleaseEvidence productId={productId} projectId={projectId} bindingId={detail.value.binding_id} configurationId={configuration.value.configuration_id} revision={configuration.value.revision} runId={evidenceRun} launchReceipt={evidenceLaunch} onSelect={selectEvidence} onNativeArrival={setNativeArrival} />
      <DevOpsKnowledgeEvidence key={`${detail.value.binding_id}:${detail.value.generation}:${configuration.value.revision}`} selection={{ tenant_id: scope.tenant_id, product_id: productId, project_id: projectId, configuration_id: configuration.value.configuration_id, configuration_revision: configuration.value.revision, binding_id: detail.value.binding_id, binding_generation: detail.value.generation }} disabled={configuration.value.state === 'disabled'} nativeArrival={nativeArrival} onAccessDenied={onAccessDenied} />
    </>}
  </>;
  const sections = { status, setup, capabilities, runs: runControls, results: resultReadback };
  if (children) return children(sections);
  return <section aria-label="DevOps operations" className="blueprint-card product-card space-y-4">
    <h2>DevOps operations</h2>
    {status}
    <section aria-label="DevOps setup">{setup}</section>
    <section aria-label="DevOps capabilities">{capabilities}</section>
    <section aria-label="DevOps runs and schedules">{runControls}</section>
    <section aria-label="DevOps results">{resultReadback}</section>
  </section>;
}
