import { useEffect, useRef, useState } from 'react';
import { apiClient } from '@/services/api';
import { devOpsPath, saveDevOpsConfiguration, type DevOpsConfiguration, type Versioned } from '@/services/l5Services';
import type { SetupValues } from '@/services/l5SetupAgent';
import type { RecordReference } from '@/services/products';
import { ReleaseForm } from './DevOpsReleaseSetup';
import { listOwnerGrants, type OwnerGrant } from '@/services/l5OwnerConsent';
import DevOpsCapabilityCard from './DevOpsCapabilityCard';

interface Alarm { alarm_arn: string; name: string; state: string; alarm_revision: string; metric: string }
interface Discovery { configuration_revision: number; binding_id: string; alarms: Alarm[]; receiver: { state: string; code?: string } }
interface Budget { budget_amount_usd: string | null; exposure_usd: string; policy_ref: RecordReference | null }
interface Source { kind: 'cloudwatch_alarm'; source_id: string; trigger_id: string; alarm_arn: string; alarm_revision: string;
  enabled_at: string; investigation_guidance: string; source_ref: unknown; environment_ref: unknown }
interface Trigger { kind: string; capability: string; trigger_id?: string; binding_id: string; resource_refs: { record_id: string }[]; telemetry_refs: unknown[];
  environment_ref?: unknown; paused?: boolean; [key: string]: unknown }
const explain = (e: unknown) => {
  const value = e as { message?: string; detail?: { message?: string; code?: string } };
  return value.detail?.message || value.detail?.code?.replace(/_/g, ' ') || value.message || 'The operation could not be confirmed. Retry the same request.';
};

export default function DevOpsIncidentSetup({ productId, projectId, tenantId, configuration, onSaved, onSetupComplete, onManageAccess }: {
  productId: string; projectId: string; tenantId: string; configuration: Versioned<DevOpsConfiguration>; onSaved: () => void; onSetupComplete?: () => Promise<void>; onManageAccess: () => void;
}) {
  const config = configuration.value, settings = config.settings;
  const sources = (settings.devops.incident_sources || []) as Source[];
  const manualTriggers = (settings.devops.trigger_policies as Trigger[]).filter(t => t.kind === 'manual' && t.capability === 'investigation');
  const manual = manualTriggers.length === 1 ? manualTriggers[0] : undefined;
  const workload = manual?.resource_refs[0]?.record_id || '';
  const alarmPreset = workload.includes(':lambda:') ? { metric: 'Errors', threshold: 0, evaluation_periods: 1,
    label: 'Create error alarm', description: 'Raise an alarm if this Lambda records any errors in one minute.' }
    : workload.includes(':ecs:') ? { metric: 'CPUUtilization', threshold: 80, evaluation_periods: 3,
      label: 'Create CPU alarm', description: 'Raise an alarm if this ECS service averages more than 80% CPU for three consecutive minutes.' } : null;
  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [budget, setBudget] = useState<{ value: Budget; etag: string | null } | null>(null), [allowance, setAllowance] = useState('');
  const [selected, setSelected] = useState<string[]>(sources.map(s => s.alarm_arn));
  const [guidance, setGuidance] = useState(sources[0]?.investigation_guidance || '');
  const [enabled, setEnabled] = useState(sources.length > 0 && (settings.devops.trigger_policies as Trigger[]).some(t => t.kind === 'native_event' && t.capability === 'investigation' && !t.paused));
  const [error, setError] = useState(''), [message, setMessage] = useState(''), [busy, setBusy] = useState(false);
  const [permission, setPermission] = useState<OwnerGrant | null>(null);
  useEffect(() => {
    let active = true;
    const check = () => listOwnerGrants(productId, projectId, 'devops').then(({ items }) => {
      if (active) setPermission(items.find(g => g.active && !g.revoked_at && Date.parse(g.expires_at) > Date.now()
        && g.service_id === 'l5-devops-worker' && g.capabilities.includes('investigation')
        && g.execution_scope?.configuration_id === config.configuration_id
        && g.execution_scope.configuration_revision === config.revision && g.execution_scope.configuration_hash === config.hash
        && g.execution_scope.binding_id === manual?.binding_id && !g.execution_scope.purpose && !g.execution_scope.control_action) || null);
    }).catch(() => { if (active) setPermission(null); });
    void check();
    const timer = setInterval(() => void check(), 30_000);
    return () => { active = false; clearInterval(timer); };
  }, [productId, projectId, config.configuration_id, config.revision, config.hash, manual?.binding_id]);
  const edited = useRef(new Set<string>());
  useEffect(() => {
    const currentSources = (settings.devops.incident_sources || []) as Source[];
    if (!edited.current.has('alarms')) setSelected(currentSources.map(source => source.alarm_arn));
    if (!edited.current.has('guidance')) setGuidance(currentSources[0]?.investigation_guidance || '');
    if (!edited.current.has('enabled')) setEnabled(currentSources.length > 0
      && (settings.devops.trigger_policies as Trigger[]).some(trigger => trigger.kind === 'native_event' && trigger.capability === 'investigation' && !trigger.paused));
  }, [settings.devops]);
  const pending = useRef<{ key: string; etag: string; body: typeof settings } | null>(null);
  const createKey = useRef<string | null>(null), testKey = useRef<{ key: string; arn: string } | null>(null);
  useEffect(() => {
    if (!manual || !settings.enabled) return;
    const controller = new AbortController();
    apiClient.get<Discovery>(`${devOpsPath(productId, projectId)}/bindings/${manual.binding_id}/alarms`, controller.signal)
      .then(data => { if (!controller.signal.aborted) setDiscovery(data); })
      .catch(e => { if (!controller.signal.aborted) setError(explain(e)); });
    return () => controller.abort();
  }, [productId, projectId, manual, settings.enabled, config.revision]);
  useEffect(() => {
    let active = true;
    apiClient.requestWithOptionalEtag<Budget>(`${devOpsPath(productId, projectId)}/budget/daily`).then(value => {
      if ((value.value.policy_ref || value.value.budget_amount_usd !== null) && !value.etag) {
        throw new Error('The service did not return a revision token. Refresh before editing.');
      }
      if (active) { setBudget(value); setAllowance(value.value.budget_amount_usd || ''); }
    }).catch(e => { if (active) setError(explain(e)); });
    return () => { active = false; };
  }, [productId, projectId]);

  async function save() {
    if (!manual || !discovery || discovery.configuration_revision !== config.revision || busy) return;
    if (enabled && (!selected.length || discovery.receiver.state !== 'ready')) { setError('Select a suitable alarm and verify the alarm receiver first.'); return; }
    setBusy(true); setError('');
    try {
      if (!pending.current) {
        let selectedBudget = budget;
        if (enabled && (!selectedBudget?.value.policy_ref || Number(allowance) !== Number(selectedBudget.value.budget_amount_usd))) {
          if (!Number.isFinite(Number(allowance)) || Number(allowance) <= 0) throw new Error('Enter a daily allowance for automatic investigations.');
          selectedBudget = await apiClient.requestWithEtag<Budget>(`${devOpsPath(productId, projectId)}/budget/daily`, {
            method: 'PUT', body: { budget_amount_usd: allowance, reason: 'Daily allowance selected in automatic incident setup.' },
            headers: selectedBudget?.etag ? { 'If-Match': selectedBudget.etag } : { 'If-None-Match': '*' },
          });
          setBudget(selectedBudget);
        }
        const alarms = selected.map(arn => {
          const alarm = discovery.alarms.find(a => a.alarm_arn === arn);
          if (!alarm) throw new Error('A selected alarm is no longer in the verified workload. Refresh setup.');
          const prior = sources.find(s => s.alarm_arn === arn);
          const sourceId = prior?.source_id || crypto.randomUUID();
          const source: Source = { kind: 'cloudwatch_alarm', source_id: sourceId, trigger_id: prior?.trigger_id || `alarm-${sourceId}`,
            source_ref: manual.environment_ref, environment_ref: manual.environment_ref, alarm_arn: arn,
            alarm_revision: alarm.alarm_revision, investigation_guidance: guidance,
            enabled_at: prior?.investigation_guidance === guidance && prior?.alarm_revision === alarm.alarm_revision ? prior.enabled_at : new Date().toISOString() };
          return source;
        });
        const automatic = alarms.map(source => ({ ...manual, kind: 'native_event', trigger_id: source.trigger_id,
          enabled: true, paused: !enabled, severities: ['high'], environment_refs: [manual.environment_ref],
          maintenance_windows: (settings.devops.trigger_policies as Trigger[]).find(t => t.capability === 'investigation' && t.trigger_id === source.trigger_id)?.maintenance_windows || [] }));
        pending.current = { key: crypto.randomUUID(), etag: configuration.etag, body: { ...settings,
          ...(selectedBudget?.value.policy_ref ? { limits: { ...(settings as typeof settings & { limits: object }).limits, policy_ref: selectedBudget.value.policy_ref } } : {}), devops: { ...settings.devops,
          incident_sources: alarms, trigger_policies: [
            ...(settings.devops.trigger_policies as Trigger[]).filter(t => t.kind !== 'native_event' || t.capability !== 'investigation'),
            ...automatic,
          ] } } };
      }
      await saveDevOpsConfiguration(productId, projectId, pending.current.body, pending.current.etag, pending.current.key);
      pending.current = null; setMessage('Alarm routing saved. Review investigation access for this new revision before alarms can start investigations.'); onSaved();
    } catch (e) { setError(explain(e)); }
    finally { setBusy(false); }
  }
  async function alarmOperation(test: boolean) {
    if (!manual || busy) return;
    setBusy(true); setError('');
    try {
      if (test) {
        const source = sources.find(s => s.alarm_arn.includes(':alarm:adp-devops-'));
        if (!source) throw new Error('A controlled test requires an ADP-created alarm saved in this setup.');
        testKey.current ??= { key: crypto.randomUUID(), arn: source.alarm_arn };
        const result = await apiClient.request<{ operation_id: string }>(`${devOpsPath(productId, projectId)}/bindings/${manual.binding_id}/alarms/test`, {
          method: 'POST', headers: { 'Idempotency-Key': testKey.current.key },
          body: { configuration_revision: config.revision, alarm_arn: testKey.current.arn },
        });
        setMessage(`Controlled alarm test ${result.operation_id} sent. Open Results for the automatic investigation.`);
      } else {
        if (!alarmPreset) throw new Error('Select a supported workload before creating an alarm.');
        createKey.current ??= crypto.randomUUID();
        await apiClient.request(`${devOpsPath(productId, projectId)}/bindings/${manual.binding_id}/alarms`, {
          method: 'POST', headers: { 'Idempotency-Key': createKey.current }, body: { configuration_revision: config.revision,
            metric: alarmPreset.metric, threshold: alarmPreset.threshold, period_seconds: 60, evaluation_periods: alarmPreset.evaluation_periods },
        });
        setDiscovery(await apiClient.get<Discovery>(`${devOpsPath(productId, projectId)}/bindings/${manual.binding_id}/alarms`));
        setMessage('Workload alarm created. Select it below and save automatic routing.');
      }
    } catch (e) { setError(explain(e)); }
    finally { setBusy(false); }
  }
  const values: SetupValues = { ...(selected.length ? { alarm_arns: selected } : {}), ...(guidance ? { investigation_guidance: guidance } : {}) };
  const paused = settings.devops.paused || manual?.paused;
  const routingEnabled = (settings.devops.trigger_policies as Trigger[]).some(t => t.kind === 'native_event' && t.capability === 'investigation' && !t.paused);
  const status = !manual || !settings.enabled ? 'Needs workload setup' : paused ? 'Paused' : sources.length
    ? routingEnabled ? permission ? 'Routing saved' : 'Access approval needed' : 'Paused' : 'Not configured';
  return <DevOpsCapabilityCard capability="automatic_incident" status={status} attention={status === 'Access approval needed'}>
    {sources.length > 0 && <p className="devops-capability-summary">{sources.length} saved {sources.length === 1 ? 'alarm' : 'alarms'} · {routingEnabled ? 'Automatic routing selected' : 'Automatic routing paused'}. Current permission and allowance are checked before each investigation.</p>}
    {!manual || !settings.enabled ? <p>Complete workload setup above to connect alarms.</p> : <>
      <ReleaseForm productId={productId} projectId={projectId} tenantId={tenantId} capability="investigation" compact incident={{ values,
        environment: { connectionId: settings.devops.hosting_connection_ref.record_id, accountId: workload.split(':')[4], region: settings.devops.region },
        canExecute: !settings.devops.paused && !manual.paused, onSetupComplete: onSetupComplete || (async () => { await onSaved(); }), onAutofill: document => {
        if (document.values.resource_arn !== manual.resource_refs[0]?.record_id || document.values.binding_id !== manual.binding_id) {
          setMessage('ADP Agent found a different workload. Review and change the common workload setup before connecting its alarms.'); return false;
        }
        if (!edited.current.has('alarms') && Array.isArray(document.values.alarm_arns)) setSelected(document.values.alarm_arns);
        if (!edited.current.has('guidance') && typeof document.values.investigation_guidance === 'string') setGuidance(document.values.investigation_guidance);
        return true;
      } }}>
      <div className="devops-capability-fields">
      <fieldset><legend>Workload alarms</legend>{discovery?.alarms.map(alarm => <label key={alarm.alarm_arn}>
        <input type="checkbox" checked={selected.includes(alarm.alarm_arn)} disabled={busy} onChange={e => {
          edited.current.add('alarms'); setSelected(previous => e.target.checked ? [...previous, alarm.alarm_arn] : previous.filter(a => a !== alarm.alarm_arn));
        }} />{alarm.name} · {alarm.state}
      </label>)}{discovery && !discovery.alarms.length && <p>No suitable alarms were found for this workload. AWS-managed scaling alarms are excluded.</p>}</fieldset>
      {discovery && !discovery.alarms.length && alarmPreset && <details><summary>Create a workload alarm</summary>
        <p>{alarmPreset.description} Missing data is treated as healthy. Existing alarm actions stay unchanged.</p>
        <button type="button" disabled={busy} onClick={() => void alarmOperation(false)}>{alarmPreset.label}</button>
      </details>}
      <label>Investigation guidance <textarea aria-label="Investigation guidance" value={guidance} maxLength={2000} onChange={e => { edited.current.add('guidance'); setGuidance(e.target.value); }} /></label>
      <label><input type="checkbox" checked={enabled} disabled={busy} onChange={e => { edited.current.add('enabled'); setEnabled(e.target.checked); }} /> Automatically investigate selected alarms</label>
      <div>
        <label>Daily allowance (USD) <input type="number" min="0.01" step="0.01" value={allowance} onChange={e => setAllowance(e.target.value)} /></label>
        <p>This allowance covers automatic DevOps investigations for this Product and project. Existing exposure: ${budget?.value.exposure_usd ?? 'Checking…'}.</p>
      </div>
      {discovery?.receiver.state !== 'ready' && <p role="status">Alarm receiver: {discovery?.receiver.code?.replace(/_/g, ' ') || 'Checking installation…'}</p>}
      <button type="button" disabled={busy || !discovery} onClick={() => void save()}>{busy ? 'Saving…' : pending.current ? 'Retry save' : 'Save alarm routing'}</button>
      {sources.length > 0 && <div role="status">
        <p>{permission ? `Investigation permission expires ${new Date(permission.expires_at).toLocaleString()}.` : 'Grant investigation access for this saved revision before automatic alarms can run.'}</p>
        <button type="button" onClick={onManageAccess}>{permission ? 'Review investigation access' : 'Approve access'}</button>
      </div>}
      {sources.some(s => s.alarm_arn.includes(':alarm:adp-devops-')) && <details><summary>Test alarm delivery</summary>
        <p>Temporarily set the ADP-created alarm to ALARM without changing the workload. This starts a real AWS investigation under current run permission and allowance.</p>
        <button type="button" disabled={busy || !permission} onClick={() => void alarmOperation(true)}>Send controlled test alarm</button>
      </details>}
      </div>
      </ReleaseForm>
    </>}
    {error && <p role="alert">{error}</p>}{message && <p role="status">{message}</p>}
  </DevOpsCapabilityCard>;
}
