import { useEffect, useRef, useState } from 'react';
import { listDevOpsBindings, saveDevOpsConfiguration, submitDevOpsRun, type DevOpsConfiguration, type DevOpsOptions, type Versioned } from '@/services/l5Services';
import { productReceipt } from '@/services/products';
import { sameConsentScope as same } from '@/services/l5OwnerConsent';
import { connectReviewRepository, inspectReviewChange, prepareReviewCredential, readReviewCredentials, readReviewOperations,
  type CodeReviewOperation, type CodeReviewSelection, type CodeReviewSetupRequest, type InspectedChange, type ReviewCredential } from '@/services/devopsCodeReview';
interface Props {
  productId: string; projectId: string; tenantId: string; configuration: Versioned<DevOpsConfiguration>; options: DevOpsOptions;
  onSaved: () => Promise<void>; onRun: (runId: string) => void;
}
const explain = (value: unknown) => {
  const e = value as { detail?: { message?: string; code?: string } | string; message?: string };
  return typeof e?.detail === 'string' ? e.detail : e?.detail?.message || e?.detail?.code?.replace(/_/g, ' ') || e?.message || 'The operation could not be confirmed.';
};
export default function DevOpsCodeReviewSetup({ productId, projectId, tenantId, configuration, options, onSaved, onRun }: Props) {
  const sources = options.sources.filter(ref => ref.record_type === 'repository_commit' && ref.source_connection_id === productId
    && ref.tenant_id === tenantId && ref.project_id === projectId && /^\d+$/.test(ref.record_id));
  const saved = configuration.value.settings.devops.code_review as CodeReviewSelection | undefined;
  const [repositoryId, setRepositoryId] = useState(saved?.repository_ref.record_id || (sources.length === 1 ? sources[0].record_id : ''));
  const repository = sources.find(source => source.record_id === repositoryId);
  const [number, setNumber] = useState(''), [bindingId, setBindingId] = useState('');
  const [credential, setCredential] = useState<ReviewCredential | null>(null);
  const [operation, setOperation] = useState<CodeReviewOperation | null>(null);
  const [inspected, setInspected] = useState<InspectedChange | null>(null);
  const [approved, setApproved] = useState(false), [busy, setBusy] = useState(false);
  const [error, setError] = useState(''), [message, setMessage] = useState(''), [refresh, setRefresh] = useState(0);
  const prepared = useRef<{ request: CodeReviewSetupRequest; key: string } | null>(null);
  const runRequest = useRef<{ hash: string; key: string } | null>(null), epoch = useRef(0);
  useEffect(() => {
    epoch.current += 1; prepared.current = null; runRequest.current = null;
    setOperation(null); setInspected(null); setCredential(null); setError(''); setMessage(''); setApproved(false); setBusy(false);
    return () => { epoch.current += 1; };
  }, [tenantId, productId, projectId, repository?.record_id, repository?.record_revision]);
  useEffect(() => {
    const controller = new AbortController(); let timer: ReturnType<typeof setTimeout> | undefined;
    if (!repositoryId) { setBindingId(''); return; }
    async function read() {
      try {
        const [bindings, credentials] = await Promise.all([listDevOpsBindings(productId, projectId), readReviewCredentials(productId, controller.signal)]);
        if (controller.signal.aborted) return;
        const current = bindings.items.filter(item => item.state === 'ready' && item.configuration_id === configuration.value.configuration_id
          && item.scope.tenant_id === tenantId && item.scope.product_id === productId && item.scope.project_id === projectId);
        if (current.length !== 1) { setBindingId(''); return; }
        setBindingId(current[0].binding_id);
        const selectedCredential = credentials.repositories.find(item => String(item.native_project_id) === repositoryId) || null;
        setCredential(selectedCredential);
        const recorded = await readReviewOperations(productId, projectId, current[0].binding_id, controller.signal);
        if (controller.signal.aborted) return;
        const matches = recorded.items.filter(item => item.request?.repository_ref.record_id === repositoryId
          && item.request?.repository_ref.record_revision === repository?.record_revision);
        // A retained operation remains readable after its original credential
        // expires or AWS rotates it. Never replace its request with today's PAT.
        const retained = prepared.current && matches.find(item => item.idempotency_key === prepared.current?.key);
        const candidates = retained ? [retained] : matches;
        if (candidates.length === 1) {
          setOperation(candidates[0]);
          if (candidates[0].request && candidates[0].idempotency_key) prepared.current = { request: candidates[0].request, key: candidates[0].idempotency_key };
        } else if (candidates.length > 1) {
          setError('More than one repository connection operation exists. Review the original setup receipt before reconnecting.');
        }
        if (selectedCredential && ['preparing', 'disabling'].includes(selectedCredential.status)
          || matches.some(item => ['registering', 'associating', 'associated'].includes(item.state))) timer = setTimeout(() => void read(), 5000);
      } catch (failure) { if (!controller.signal.aborted) setError(explain(failure)); }
    }
    void read(); return () => { controller.abort(); if (timer) clearTimeout(timer); };
  }, [productId, projectId, tenantId, configuration.value.configuration_id, repositoryId, repository?.record_revision, refresh]);
  const writable = configuration.value.settings.enabled && configuration.value.settings.devops.paused !== true;
  const selected = operation?.selection || (saved?.repository_ref.record_id === repositoryId ? saved : null);
  const checked = inspected && repository && same(inspected.repository_ref, repository) && inspected.change_number === Number(number) ? inspected : null;
  const savedForChange = Boolean(checked && saved && same(saved.repository_ref, checked.repository_ref)
    && configuration.value.settings.source_refs.some(ref => ref.record_id === repositoryId && ref.record_revision === checked.base_revision)
    && saved.change_number === checked.change_number && saved.review_depth === checked.review_depth
    && configuration.value.settings.capabilities.includes('release_readiness'));
  async function act(action: () => Promise<void>) {
    const generation = epoch.current; setBusy(true); setError(''); setMessage('');
    try { await action(); } catch (failure) { if (generation === epoch.current) setError(explain(failure)); }
    finally { if (generation === epoch.current) setBusy(false); }
  }
  async function prepare() {
    if (!repository) return;
    const generation = epoch.current, result = await prepareReviewCredential(productId, Number(repository.record_id), credential?.revision || 0);
    if (generation === epoch.current) { setCredential(result); setRefresh(value => value + 1); setMessage('Preparing dedicated repository access.'); }
  }
  async function inspect() {
    if (!repository || !bindingId) return;
    const generation = epoch.current;
    const result = await inspectReviewChange(productId, projectId, bindingId, configuration.value.revision, repository, Number(number));
    if (generation === epoch.current) setInspected(result);
  }
  async function connect(reconcile = false) {
    if (!bindingId || reconcile && !prepared.current) return;
    if (!reconcile && (!repository || !credential || !checked)) return;
    const generation = epoch.current;
    if (!prepared.current && repository && credential && checked) prepared.current = { key: productReceipt(), request: {
      configuration_revision: configuration.value.revision, credential_revision: credential.revision, repository_ref: repository,
      automatic_review: false, verification_testing: checked.review_depth === 'verification-testing', review_depth: checked.review_depth, acknowledge_credential_export: true,
    } };
    if (!prepared.current) return;
    const result = await connectReviewRepository(productId, projectId, bindingId, prepared.current.request, prepared.current.key, reconcile);
    if (generation === epoch.current) { setOperation(result); setRefresh(value => value + 1); }
  }
  async function save() {
    if (!selected || !checked || !repository || !bindingId) return;
    const generation = epoch.current;
    const settings = configuration.value.settings, codeReview = { ...selected, repository_ref: repository, review_depth: checked.review_depth,
      change_number: checked.change_number };
    if (checked.review_depth === 'verification-testing' && !codeReview.verification_testing) throw new Error('Enable verification testing on the repository connection first.');
    const trigger = { trigger_id: 'code-change-review', capability: 'release_readiness', kind: 'manual', enabled: true, binding_id: bindingId, source_refs: [repository] };
    const sources = [...settings.source_refs.filter(ref => !(ref.record_type === 'repository_commit' && ref.record_id === repository.record_id
      && ref.source_connection_id === repository.source_connection_id)), { ...repository, record_revision: checked.base_revision }, repository];
    await saveDevOpsConfiguration(productId, projectId, { capabilities: [...new Set([...settings.capabilities, 'release_readiness' as const])],
      source_refs: sources, overrides: [...(settings.overrides || []).filter(item => item.field !== 'source_refs'),
        { field: 'source_refs', value: sources, reason: 'Review the selected merge request with its verified base and candidate commits.' }],
      devops: { ...settings.devops, code_review: codeReview,
        trigger_policies: [...settings.devops.trigger_policies.filter(item => (item as { capability?: string }).capability !== 'release_readiness'), trigger] },
    }, configuration.etag);
    if (generation !== epoch.current) return;
    await onSaved(); setMessage('Change saved. Review access in the shared access section, then start its review.');
  }
  async function run() {
    if (!checked || !savedForChange) return;
    const generation = epoch.current;
    const request = { service_id: 'devops' as const, capability: 'release_readiness' as const, configuration_revision: configuration.value.revision,
      binding_id: bindingId, devops_input: { kind: 'release_readiness', repository_ref: checked.repository_ref, base_revision: checked.base_revision,
        head_revision: checked.head_revision, code_review: { change_number: checked.change_number, review_depth: checked.review_depth } } };
    const hash = JSON.stringify(request);
    if (runRequest.current?.hash !== hash) runRequest.current = { hash, key: productReceipt() };
    const result = await submitDevOpsRun(productId, projectId, request, runRequest.current.key);
    if (generation === epoch.current) onRun(result.value.run_id);
  }
  const progress = operation?.state === 'succeeded' ? 'Connected' : operation ? ({ pending: 'Ready to connect', registering: 'Confirming registration', registered: 'Registration complete', associating: 'Confirming repository access', associated: 'Checking repository access' } as Record<string, string>)[operation.state] || operation.state : credential?.status === 'preparing' ? 'Preparing access' : selected ? 'Configured' : 'Setup required';
  return <section className="blueprint-card devops-capability-card" aria-label="Code change risk analysis">
    <header className="devops-capability-header"><h3>Code change risk analysis</h3><span className="devops-capability-status">{progress}</span></header>
    <div className="devops-capability-description"><p>“Code Change Risk Analysis evaluates your code changes for cross-repository dependency risks, internal standards compliance, access-control correctness, and risks to your production environments.”</p>
      <a href="https://docs.aws.amazon.com/devopsagent/latest/userguide/code-change-risk-analysis-reviewing-code-changes.html" target="_blank" rel="noreferrer">AWS documentation ↗</a></div>
    <p className="devops-capability-scope">Review a merge request before deployment. Verification testing builds and tests changes in AWS when selected by the target branch’s review policy.</p>
    <fieldset className="devops-workload-fields" disabled={busy}><legend>Change to review</legend>
      <label>Repository<select value={repositoryId} onChange={event => setRepositoryId(event.target.value)}><option value="">Select a Product repository</option>
        {sources.map(source => <option key={source.record_id} value={source.record_id}>{source.record_id === String(credential?.native_project_id) && credential?.repository || `Repository ${source.record_id}`} — {source.record_revision.slice(0, 8)}</option>)}</select></label>
      <p>Repository and candidate commit come from the Product profile. Select the candidate branch there first.</p>
      <label>Merge request number<input type="number" min="1" max="2147483647" value={number} onChange={event => { setNumber(event.target.value); setInspected(null); }} /></label>
      <button type="button" disabled={!repository || !bindingId || !Number.isInteger(Number(number)) || Number(number) < 1} onClick={() => void act(inspect)}>Check merge request</button>
      {checked && <div><p><a href={checked.reference_url} target="_blank" rel="noreferrer">Merge request !{checked.change_number}</a>: {checked.source_branch} → {checked.target_branch}</p>
        <p>Base {checked.base_revision.slice(0, 8)} · Candidate {checked.head_revision.slice(0, 8)}</p>
        <p>Review depth: <strong>{checked.review_depth === 'verification-testing' ? 'Risk analysis with verification testing' : 'Static risk analysis'}</strong> — from the target branch’s .aws-code-review.yaml.</p></div>}
      {!selected && <><label><input type="checkbox" checked={approved} onChange={event => setApproved(event.target.checked)} />Allow AWS DevOps Agent to use a dedicated credential for this repository.</label>
        <p>ADP manages this separately from your sign-in. Automatic reviews remain off.</p>
        {credential?.status !== 'ready' ? <button type="button" disabled={!repository || !approved || credential?.status === 'preparing'} onClick={() => void act(prepare)}>Prepare repository access</button>
          : <button type="button" disabled={!writable || !checked || !approved || Boolean(operation && !['pending', 'registered'].includes(operation.state))} onClick={() => void act(() => connect())}>{operation?.state === 'registered' ? 'Complete repository connection' : 'Connect repository to AWS'}</button>}</>}
      {operation && operation.state !== 'succeeded' && <button type="button" disabled={!prepared.current} onClick={() => void act(() => connect(true))}>Check existing connection operation</button>}
      <button type="button" disabled={!selected || !checked || savedForChange} onClick={() => void act(save)}>Save selected change</button>
      <button type="button" disabled={!savedForChange || !writable} onClick={() => void act(run)}>Run code change review</button>
    </fieldset>
    {!bindingId && <p>Complete the shared AWS Agent Space setup above first.</p>}
    {credential?.error_code && <p role="alert">{credential.error_code === 'gitlab_container_registry_required'
      ? 'The GitLab container registry must be enabled by your platform administrator before AWS repository access can be prepared.'
      : `Repository access needs attention: ${credential.error_code.replace(/_/g, ' ')}`}</p>}
    {error && <p role="alert">{error}</p>}{message && <p role="status">{message}</p>}
    {operation && <ol aria-label="Repository connection progress"><li>Dedicated credential: {credential?.status || 'Unavailable'}</li>
      <li>Native registration: {operation.native.service_id ? 'Completed' : operation.native.registration_submitted_at ? 'Awaiting confirmation' : 'Pending'}</li>
      <li>Repository association: {operation.native.association_id ? 'Created' : operation.native.association_submitted_at ? 'Awaiting confirmation' : 'Pending'}</li>
      <li>Native readback: {operation.state === 'succeeded' ? 'Completed' : 'Pending'}</li></ol>}
  </section>;
}
