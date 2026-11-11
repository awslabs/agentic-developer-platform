import { useCallback, useEffect, useRef, useState } from 'react';
import { productReceipt } from '@/services/products';
import {
  getTransformBinding, getTransformBindingOperation, listTransformBindings, saveTransformConfiguration,
  startTransformBindingOperation, type BindingAction, type SecurityBinding, type SecurityBindingOperation,
  type TransformConfiguration, type TransformTrigger, type Versioned,
} from '@/services/l5Services';

interface Props {
  productId: string; projectId: string; tenantId: string; configuration: Versioned<TransformConfiguration>;
  onSaved: () => void; onAccessDenied: () => void;
}

export default function TransformBindingSetup({ productId, projectId, tenantId, configuration, onSaved, onAccessDenied }: Props) {
  const [bindings, setBindings] = useState<SecurityBinding[]>([]);
  const [bindingId, setBindingId] = useState('');
  const [operation, setOperation] = useState<SecurityBindingOperation | null>(null);
  const [schedule, setSchedule] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const requestKey = useRef<{ request: string; receipt: string } | null>(null);
  const settings = configuration.value.settings;
  const inScope = useCallback((binding: SecurityBinding) => binding.scope.tenant_id === tenantId
    && binding.scope.product_id === productId && binding.scope.project_id === projectId
    && binding.configuration_id === configuration.value.configuration_id,
  [tenantId, productId, projectId, configuration.value.configuration_id]);
  const load = useCallback(async () => {
    try {
      const response = await listTransformBindings(productId, projectId);
      if (!response.items.every(inScope)) { onAccessDenied(); return; }
      setBindings(response.items);
    } catch { setError('Binding status is unavailable. Refresh after checking owner consent.'); }
  }, [productId, projectId, inScope, onAccessDenied]);
  useEffect(() => { void load(); }, [load, configuration.etag]);
  useEffect(() => {
    setSchedule((settings.triggers ?? []).find(trigger => trigger.kind === 'schedule' && trigger.enabled)?.schedule ?? '');
  }, [configuration.etag, settings.triggers]);

  async function refreshOperation() {
    if (!operation || busy) return;
    setBusy(true); setError('');
    try {
      const current = await getTransformBindingOperation(productId, projectId, operation.operation_id);
      if (current.operation_id !== operation.operation_id) { onAccessDenied(); return; }
      setOperation(current);
      if (current.binding_id) setBindingId(current.binding_id);
      await load();
    } catch { setError('The original setup operation could not be read. Retain its operation ID.'); }
    finally { setBusy(false); }
  }

  async function bindingAction(action: BindingAction) {
    if (busy) return;
    const reference = settings.transform.definition_ref;
    if (action === 'link' && !reference || action !== 'link' && !bindingId) return;
    setBusy(true); setError(''); setMessage('');
    try {
      const current = action === 'link' ? null : await getTransformBinding(productId, projectId, bindingId);
      if (current && !inScope(current.value)) { onAccessDenied(); return; }
      const request = { action, configuration_revision: configuration.value.revision,
        ...(action === 'link' ? { native_resource_ref: reference } : { binding_id: bindingId }) };
      const identity = JSON.stringify([productId, projectId, request, current?.etag]);
      if (requestKey.current?.request !== identity) requestKey.current = { request: identity, receipt: productReceipt() };
      const accepted = await startTransformBindingOperation(productId, projectId, request, current?.etag, requestKey.current.receipt);
      setOperation(accepted.value);
      setMessage('Setup accepted. Refresh the original operation to observe its result.');
    } catch { setError('Setup was not confirmed. Refresh the original operation if available; repeating this selection retains its request key.'); }
    finally { setBusy(false); }
  }

  async function saveTriggers() {
    const binding = bindings.find(item => item.binding_id === bindingId && item.state === 'ready');
    const source = settings.source_refs[0];
    const goal = settings.transform.goal_defaults;
    if (busy || !binding || settings.source_refs.length !== 1 || source.record_type !== 'repository_commit') return;
    const triggers: TransformTrigger[] = (settings.triggers ?? []).filter(item => !['manual', 'schedule'].includes(item.kind));
    triggers.push({ trigger_id: 'transform-manual', kind: 'manual', enabled: true, capability: goal.kind,
      binding_id: bindingId, source_refs: [source], debounce_seconds: 0 });
    if (schedule.trim()) triggers.push({ trigger_id: 'transform-schedule', kind: 'schedule', enabled: true,
      capability: goal.kind, binding_id: bindingId, source_refs: [source], debounce_seconds: 0,
      source_policy: 'pinned', schedule: schedule.trim(), goal });
    setBusy(true); setError('');
    try {
      await saveTransformConfiguration(productId, projectId, { service_id: 'transform', enabled: settings.enabled,
        capabilities: settings.capabilities, transform: settings.transform, overrides: settings.overrides, triggers }, configuration.etag);
      setMessage('Triggers saved. Review owner consent for the new revision before starting work.');
      onSaved();
    } catch { setError('Triggers were not saved. Refresh the configuration and review its current revision.'); }
    finally { setBusy(false); }
  }

  return <section aria-label="Transform binding setup" className="space-y-3">
    <h3>Link the qualified Transform definition</h3>
    <p>Link uses the operator’s current, Product-scoped executor and test-policy qualification. Saving references alone does not qualify them.</p>
    {error && <p role="alert">{error}</p>}{message && <p role="status">{message}</p>}
    <button type="button" disabled={busy || !settings.enabled || !settings.transform.definition_ref
      || !settings.transform.executor_binding_ref || !settings.transform.test_policy_ref} onClick={() => void bindingAction('link')}>Link Transform definition</button>
    {operation && <p>Setup {operation.operation_id}: {operation.state}; gaps: {operation.gaps.join(', ') || 'none'}.</p>}
    {operation && <button type="button" disabled={busy} onClick={() => void refreshOperation()}>Refresh Transform setup</button>}
    <label>Transform binding <select value={bindingId} onChange={event => setBindingId(event.target.value)}>
      <option value="">Choose a binding</option>
      {bindings.map(binding => <option key={binding.binding_id} value={binding.binding_id}>{binding.binding_id}: {binding.state}</option>)}
    </select></label>
    {(['check', 'resume', 'suspend', 'unlink'] as const).map(action => <button key={action} type="button"
      disabled={busy || !bindingId} onClick={() => void bindingAction(action)}>{action[0].toUpperCase() + action.slice(1)} Transform binding</button>)}
    <label>Recurring Transform schedule (UTC cron; leave empty for manual only)
      <input value={schedule} onChange={event => setSchedule(event.target.value)} placeholder="0 9 * * 1" />
    </label>
    <p>Recurring runs use the saved repository commit and goal. A new configuration revision requires renewed execution consent.</p>
    <button type="button" disabled={busy || !bindings.some(item => item.binding_id === bindingId && item.state === 'ready')}
      onClick={() => void saveTriggers()}>Save Transform triggers</button>
  </section>;
}
