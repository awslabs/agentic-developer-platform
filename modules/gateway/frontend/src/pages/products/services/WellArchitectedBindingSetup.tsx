import { useEffect, useRef, useState } from 'react';
import { productReceipt } from '@/services/products';
import { getWellArchitectedBindingOperation, type SecurityBindingOperation, type Versioned, type WellArchitectedConfiguration } from '@/services/l5Services';
import { selectWellArchitectedProfile, setupWellArchitectedBinding, type WellArchitectedProfileSelection, type WellArchitectedSetupRequest } from '@/services/wellArchitectedBindings';
import { scopedReference } from './wellArchitectedProvider';

interface Props {
  productId: string; projectId: string; configuration: Versioned<WellArchitectedConfiguration>;
  disabled: boolean; allowSetup: boolean; onInvalidate: () => void; onBusyChange: (busy: boolean) => void;
  onRefresh: () => Promise<void>; onAccessDenied: () => void;
}
interface Receipt {
  scope: string; key: string; body: WellArchitectedSetupRequest;
  state: 'pending' | 'confirmed' | 'rejected'; operation?: SecurityBindingOperation;
}
const terminal = (operation?: SecurityBindingOperation) => operation && ['succeeded', 'blocked', 'failed', 'cancelled', 'abandoned'].includes(operation.state);
const actions: Record<string, string> = {
  delegation_denied: 'Review and grant current Owner consent before setup.',
  delegation_scope_changed: 'Review the changed configuration in Owner consent before setup.',
  provider_unqualified: 'Verify the selected AWS account eligibility and source-only execution role before setup.',
  provider_subscription_required: 'This AWS account needs an eligible AWS Support subscription before native review generation can run.',
  native_profile_unqualified: 'Verify the selected profile ARN, execution role, pillars, source-only configuration and eligibility.',
  native_generation_active: 'Inspect the active original review before changing its binding.',
  precondition_failed: 'Refresh the saved configuration, then validate the profile again.',
};

export default function WellArchitectedBindingSetup(props: Props) {
  const value = props.configuration.value;
  const owner = (value.scope as typeof value.scope & { owner_id?: string }).owner_id;
  const scope = JSON.stringify([value.scope.tenant_id, props.productId, props.projectId, 'well_architected', value.configuration_id,
    owner, value.scope.relationship_revision]);
  return <SetupPanel {...props} owner={owner} scope={scope} key={`${scope}:${value.revision}:${value.hash}`} />;
}

function SetupPanel({ productId, projectId, configuration, disabled, allowSetup, onInvalidate, onBusyChange, onRefresh, onAccessDenied,
  owner, scope }: Props & { owner?: string; scope: string }) {
  const [mode, setMode] = useState<'create' | 'link'>('create');
  const [profileArn, setProfileArn] = useState('');
  const [selection, setSelection] = useState<WellArchitectedProfileSelection | null>(null);
  const [reviewed, setReviewed] = useState(false);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const [restored, setRestored] = useState(false);
  const [busy, setBusy] = useState(false);
  const [denied, setDenied] = useState(false);
  const [error, setError] = useState('');
  const epoch = useRef(0);
  const storageKey = owner?.trim() ? `adp:wa-binding-setup:${scope}` : null;
  const blocked = disabled || busy || denied;
  const unresolved = receipt?.state === 'pending' || (receipt?.state === 'confirmed' && !terminal(receipt.operation));
  const connection = configuration.value.settings.connection_ref;
  useEffect(() => () => { epoch.current += 1; onBusyChange(false); }, [onBusyChange]);

  function validReference(value: unknown) {
    return scopedReference(value, configuration.value.scope.tenant_id, projectId)
      && value.source_connection_id === connection?.source_connection_id
      && value.record_type === 'agent_profile' && /^[a-f0-9]{64}$/.test(value.record_revision)
      && /^arn:aws:wellarchitected:[a-z]{2}(?:-[a-z]+)+-[0-9]+:[0-9]{12}:agent-profile\/[A-Za-z0-9_-]+$/.test(value.record_id);
  }
  function validOperation(operation: SecurityBindingOperation, original: Receipt) {
    return operation.action === original.body.action && typeof operation.operation_id === 'string' && !!operation.operation_id
      && Number.isInteger(operation.revision) && operation.revision > 0
      && ['accepted', 'running', 'waiting', 'succeeded', 'blocked', 'failed', 'outcome_unknown', 'cancelled', 'abandoned'].includes(operation.state)
      && Array.isArray(operation.gaps) && operation.gaps.every(gap => typeof gap === 'string')
      && (!original.operation || operation.operation_id === original.operation.operation_id);
  }
  function retain(value: Receipt) {
    if (!storageKey) throw new Error('Missing owner identity.');
    sessionStorage.setItem(`${storageKey}:${value.key}`, JSON.stringify(value));
    sessionStorage.setItem(storageKey, JSON.stringify(value)); setReceipt(value);
  }
  function restore() {
    if (!storageKey) throw new Error('Missing owner identity.');
    const raw = sessionStorage.getItem(storageKey);
    if (raw) {
      const saved = JSON.parse(raw) as Receipt;
      if (saved.scope !== scope || !/^[A-Za-z0-9_-]{16,128}$/.test(saved.key) || !saved.body
        || !['create', 'link'].includes(saved.body.action)
        || Object.keys(saved.body).sort().join(',') !== (saved.body.action === 'create' ? 'action,configuration_revision' : 'action,configuration_revision,native_resource_ref')
        || !Number.isInteger(saved.body.configuration_revision) || saved.body.configuration_revision < 1
        || (saved.body.action === 'link' && !validReference(saved.body.native_resource_ref))
        || !['pending', 'confirmed', 'rejected'].includes(saved.state)
        || (saved.state === 'confirmed' && !saved.operation) || (saved.operation && !validOperation(saved.operation, saved))) throw new Error('Invalid retained setup receipt.');
      setReceipt(saved);
    }
    setRestored(true);
  }
  function fail(caught: unknown) {
    const failure = caught as { status?: number; detail?: { code?: string } } | null;
    const code = failure?.detail?.code;
    setSelection(null); setReviewed(false);
    if ([401, 403, 404].includes(failure?.status ?? 0) && !(code && actions[code])) {
      setDenied(true); setProfileArn(''); setReceipt(null); onAccessDenied();
      setError('Setup access is unavailable for the current owner and project.');
    } else setError(code && actions[code] ? actions[code] : 'Setup could not be confirmed. Inspect the retained original receipt before another request.');
  }
  function begin() { const request = ++epoch.current; setBusy(true); onBusyChange(true); setError(''); onInvalidate(); return request; }
  function end(request: number) { if (request === epoch.current) { setBusy(false); onBusyChange(false); } }

  async function validate() {
    if (blocked || unresolved) return;
    const request = begin(); setSelection(null); setReviewed(false);
    try {
      const result = await selectWellArchitectedProfile(productId, projectId, configuration.value.revision, profileArn.trim());
      if (request !== epoch.current) return;
      if (!validReference(result.native_resource_ref) || result.native_resource_ref.record_id !== profileArn.trim()
        || result.configuration_revision !== configuration.value.revision || result.provider_contacted !== true
        || !['ready', 'blocked'].includes(result.state) || !Array.isArray(result.gaps)
        || result.gaps.some(gap => typeof gap !== 'string')) throw { status: 403 };
      setSelection(result);
    } catch (caught) { if (request === epoch.current) fail(caught); }
    finally { end(request); }
  }
  async function submit(replay = false) {
    if (blocked || !storageKey || !restored || (!replay && (!allowSetup || unresolved || (mode === 'link' && (!selection || !reviewed))))
      || (replay && (!reviewed || receipt?.state !== 'pending' || receipt.body.configuration_revision !== configuration.value.revision))) return;
    const original: Receipt = replay ? receipt! : { scope, key: productReceipt(), state: 'pending', body: {
      action: mode, configuration_revision: configuration.value.revision,
      ...(mode === 'link' ? { native_resource_ref: selection!.native_resource_ref } : {}),
    } };
    const request = begin(); setReviewed(false);
    let sent = false;
    try {
      retain(original); sent = true;
      const response = await setupWellArchitectedBinding(productId, projectId, original.body, original.key);
      if (request !== epoch.current) return;
      if (!validOperation(response.value, original)) throw new Error('Unverified setup response.');
      retain({ ...original, state: 'confirmed', operation: response.value });
      await onRefresh();
    } catch (caught) {
      if (request !== epoch.current) return;
      const status = (caught as { status?: number } | null)?.status;
      if (sent && !replay && [400, 401, 403, 404, 409, 412, 422, 428].includes(status ?? 0)) {
        try { retain({ ...original, state: 'rejected' }); } catch { /* Preserve the original pending request. */ }
      }
      fail(caught);
    } finally { end(request); }
  }
  async function inspect() {
    if (blocked || !receipt?.operation) return;
    const original = receipt; const request = begin();
    try {
      const operation = await getWellArchitectedBindingOperation(productId, projectId, original.operation!.operation_id);
      if (request !== epoch.current) return;
      if (!validOperation(operation, original)) throw { status: 403 };
      retain({ ...original, state: 'confirmed', operation }); await onRefresh();
    } catch (caught) { if (request === epoch.current) fail(caught); }
    finally { end(request); }
  }

  return <section aria-label="Review binding setup" className="space-y-2">
    <p>Create a source-only profile or link an existing profile from the selected AWS connection. Setup requires current Owner consent.</p>
    <button type="button" disabled={blocked || !storageKey} onClick={() => { try { restore(); } catch (caught) { fail(caught); } }}>Read retained setup receipt</button>
    {!restored && <p>Read the retained setup receipt before starting so an earlier request can be recovered.</p>}
    <label>Review profile setup <select value={mode} disabled={blocked || Boolean(unresolved)} onChange={event => { setMode(event.target.value as 'create' | 'link'); setSelection(null); setReviewed(false); }}>
      <option value="create">Create source-only profile</option><option value="link">Link existing source-only profile</option>
    </select></label>
    {mode === 'link' && <>
      <label>Existing profile ARN <input value={profileArn} disabled={blocked || Boolean(unresolved)} onChange={event => { setProfileArn(event.target.value); setSelection(null); setReviewed(false); }} /></label>
      <button type="button" disabled={blocked || Boolean(unresolved) || !profileArn.trim()} onClick={() => void validate()}>Validate existing profile</button>
      {selection && <><p>Selected profile: {selection.native_resource_ref.record_id}; status: {selection.state}; gaps: {selection.gaps.join(', ') || 'none'}.</p>
        <label><input type="checkbox" checked={reviewed} disabled={blocked} onChange={event => setReviewed(event.target.checked)} />I reviewed this existing profile</label></>}
    </>}
    <button type="button" disabled={blocked || !allowSetup || !storageKey || !restored || Boolean(unresolved) || (mode === 'link' && (!selection || !reviewed))}
      onClick={() => void submit()}>{mode === 'create' ? 'Set up review binding' : 'Link review binding'}</button>
    {receipt && <div>
      <p>Original setup request {receipt.key}; action {receipt.body.action}; configuration revision {receipt.body.configuration_revision}; receipt: {receipt.state}.</p>
      {receipt.operation && <><p>Setup operation {receipt.operation.operation_id}: {receipt.operation.state}; gaps: {receipt.operation.gaps.join(', ') || 'none'}. An accepted operation does not establish native readiness.</p>
        <button type="button" disabled={blocked} onClick={() => void inspect()}>Read setup receipt</button></>}
      {receipt.state === 'pending' && <><p>The original request has an uncertain outcome. Replay retains its identity and does not request a replacement profile.</p>
        <label><input type="checkbox" checked={reviewed} disabled={blocked} onChange={event => setReviewed(event.target.checked)} />I reviewed the original setup request</label>
        <button type="button" disabled={blocked || !reviewed || receipt.body.configuration_revision !== configuration.value.revision} onClick={() => void submit(true)}>Replay original setup</button></>}
    </div>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
