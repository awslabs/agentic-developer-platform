import './releaseSetup.css';
import DevOpsCapabilityCard from './DevOpsCapabilityCard';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { productServicePath } from './productServiceNavigation';
import { readTaskEvents, type TaskEvent } from '@/services/taskActivity';
import {
  cancelSetupTask, continueSetupTask, isSecuritySetup, downloadSetupDocument, mergeSetupAutofill, prepareSetupTask, readSetupContinuation, readSetupDraft, readSetupTask,
  saveSetupDraft, sendSetupInstruction, submitSetupTask, terminalSetupTask,
  type ReleaseCapability, type SetupCapability, type SetupDocument, type SetupTask, type SetupDraft, type SetupSelection, type SetupTaskSnapshot, type SetupValues, type SetupOption,
} from '@/services/l5SetupAgent';

const labels: Record<string, string> = {
  branch: 'Branch', base_revision: 'Base commit', head_revision: 'Candidate commit', pipeline: 'Release pipeline',
  deployment_target: 'Deployment target', target_url: 'Test endpoint', test_profile_id: 'Native test profile',
  test_profile_version: 'Test profile version', credential_reference: 'Test credential reference', scenario_paths: 'Test scenario files',
};
const explain = (error: unknown) => {
  if (error instanceof Error) return error.message;
  const e = error as { detail?: { message?: string; code?: string } | string; message?: string; error?: string };
  return typeof e?.detail === 'string' ? e.detail : e?.detail?.message || e?.detail?.code?.replace(/_/g, ' ') || e?.message || e?.error || 'Setup request could not be confirmed. Retry the same operation.';
};
interface Props { productId: string; projectId: string; tenantId: string }

export default function DevOpsReleaseSetup({ capabilities = ['release_readiness', 'release_verification'], ...props }: Props & { capabilities?: ReleaseCapability[] }) {
  return <>{capabilities.map(capability =>
    <DevOpsCapabilityCard key={capability} capability={capability} status="Setup only">
      <ReleaseForm key={`${props.tenantId}:${props.productId}:${props.projectId}:${capability}`} {...props} capability={capability} compact />
    </DevOpsCapabilityCard>)}</>;
}

export function ReleaseForm({ productId, projectId, capability, incident, security, children, compact = false }: Props & { capability: SetupCapability; compact?: boolean; children?: ReactNode;
  security?: { values: SetupValues; selection: (options: SetupOption[]) => SetupSelection; onAutofill: (document: SetupDocument, task: SetupTask) => boolean | void | Promise<boolean | void> };
  incident?: { values: SetupValues; environment?: { connectionId: string; accountId: string; region: string }; canExecute?: boolean; accessSelection?: { workload_kind: string; resource_arn: string; telemetry_arn: string; manage_role: true; diagnostic_access: boolean }; onSetupComplete?: (task: SetupTask) => Promise<void>; onAutofill: (document: SetupDocument, task: SetupTask) => boolean | void | Promise<boolean | void> } }) {
  const isIncident = capability === 'investigation';
  const isSecurity = isSecuritySetup(capability);
  const optionalRepository = isIncident || capability === 'threat_model';
  const securityRef = useRef(security); securityRef.current = security;
  const incidentRef = useRef(incident); incidentRef.current = incident;
  const [draft, setDraft] = useState<SetupDraft | null>(null);
  const [draftSelection, setSelection] = useState<SetupSelection>({ repository_binding_id: optionalRepository ? null : '', environment_binding_id: '' });
  // An incident must use the saved workload's environment. Never silently fall
  // back to another Product environment, including a stale setup Task's choice.
  const boundEnvironments = incident?.environment ? draft?.options.filter(option => option.kind === 'environment'
    && option.connection_id === incident.environment!.connectionId && option.namespace === incident.environment!.accountId
    && option.native_id === incident.environment!.region) ?? [] : [];
  // Security uses the visible capability form on every render. A saved setup
  // Task must not replace its current repository, branch or shared AWS target.
  const selection = security && draft ? security.selection(draft.options) : incident?.environment
    ? { ...draftSelection, environment_binding_id: boundEnvironments.length === 1 ? boundEnvironments[0].binding_id : '' } : draftSelection;
  const selectionRef = useRef(selection); selectionRef.current = selection;
  const [values, setValues] = useState<SetupValues>({});
  const valuesRef = useRef(values); valuesRef.current = values;
  const [sources, setSources] = useState<Record<string, string>>({});
  const edited = useRef(new Set<string>());
  const [instructions, setInstructions] = useState('');
  const [execute, setExecute] = useState(false);
  const [hours, setHours] = useState(8);
  const [createAlarm, setCreateAlarm] = useState(false);
  const [alarmMetric, setAlarmMetric] = useState('Errors');
  const [alarmThreshold, setAlarmThreshold] = useState('');
  const [alarmPeriod, setAlarmPeriod] = useState(60);
  const [alarmPeriods, setAlarmPeriods] = useState(1);
  const [updateText, setUpdateText] = useState('');
  const [snapshot, setSnapshot] = useState<SetupTaskSnapshot | null>(null);
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(!isSecurity && !compact);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [notes, setNotes] = useState<string[]>([]);
  const [reload, setReload] = useState(0);
  const mounted = useRef(true);
  const prepared = useRef<{ key: string; body: unknown; continuation?: boolean } | null>(null);
  const pendingCommand = useRef<{ kind: 'message' | 'cancel'; id: string; text: string } | null>(null);
  const applied = useRef<string | null>(null);
  const [resultErrorTaskId, setResultErrorTaskId] = useState<string | null>(null);
  const [appliedTaskId, setAppliedTaskId] = useState<string | null>(null);
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    readSetupDraft(productId, projectId, capability, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setDraft(result); setValues(result.values); edited.current = new Set();
      setSnapshot(null); setNotes([]); setSources({});
      const repos = result.options.filter(o => o.kind === 'repository'), envs = result.options.filter(o => o.kind === 'environment');
      setSelection(result.selection || { repository_binding_id: repos.length === 1 ? repos[0].binding_id : optionalRepository ? null : '',
        environment_binding_id: envs.length === 1 ? envs[0].binding_id : '' });
      setError('');
    }).catch(err => { if (!controller.signal.aborted) setError(explain(err)); });
    return () => { mounted.current = false; controller.abort(); };
  }, [productId, projectId, capability, isIncident, optionalRepository, reload]);

  const task = draft?.task;
  const taskId = task?.task_id;
  const status = (snapshot?.task_id === taskId ? snapshot?.status : null) || task?.status || '';
  const running = Boolean(taskId && !terminalSetupTask(status));
  const reportOnly = isIncident && status === 'failed' && task?.execution?.phase === 'ready' && !task.execution.error;
  const refreshReader = isIncident && status === 'completed' && task?.execution?.phase === 'discovering'
    && task.execution.error?.code === 'setup_reader_verification_required';
  const continuing = refreshReader || isIncident && status === 'failed' && (task?.execution?.phase === 'configuring' || reportOnly);
  const pollContext = useRef({ task, draft }); pollContext.current = { task, draft };

  useEffect(() => {
    const { task, draft } = pollContext.current;
    if (!taskId || !task || !draft) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const current = await readSetupTask(taskId!, controller.signal);
        if (controller.signal.aborted) return;
        if (current.task_id !== taskId) throw new Error('Setup Task identity changed.');
        setSnapshot(current);
        if (task!.request.inputs.l5_setup.execution && current.status !== 'completed') {
          const refreshed = await readSetupDraft(productId, projectId, capability, controller.signal);
          if (controller.signal.aborted) return;
          if (refreshed.task?.task_id === taskId) setDraft(previous => previous ? { ...previous, task: { ...previous.task!, execution: refreshed.task!.execution } } : previous);
        }
        if (current.status === 'completed' && applied.current !== taskId) {
          let resultTask = task!;
          if ([1, 2, 3].includes(task!.request.inputs.l5_setup.discovery?.version ?? 0)) {
            const refreshed = await readSetupDraft(productId, projectId, capability, controller.signal);
            if (refreshed.task?.task_id !== taskId) throw new Error('The current setup Task changed. Reload its latest result.');
            resultTask = refreshed.task;
            setDraft(previous => previous ? { ...previous, task: { ...previous.task!, execution: refreshed.task!.execution } } : previous);
          }
          const document = await downloadSetupDocument(resultTask, current, draft!.fields, controller.signal);
          if (controller.signal.aborted) return;
          const expected = task!.request.inputs.l5_setup.selection;
          if (expected.repository_binding_id !== selectionRef.current.repository_binding_id
            || (expected.repository_branch || '') !== (selectionRef.current.repository_branch || '')
            || expected.environment_binding_id !== selectionRef.current.environment_binding_id
            || (valuesRef.current.branch || '') !== (task!.request.inputs.l5_setup.current_values?.branch || '') && edited.current.has('branch')) {
            setMessage('The Task finished for the previous selection. Your current fields were kept.');
          } else {
            const used = securityRef.current ? await securityRef.current.onAutofill(document, resultTask) : incidentRef.current ? await incidentRef.current.onAutofill(document, resultTask) : true;
            if (controller.signal.aborted) return;
            setValues(previous => mergeSetupAutofill(previous, edited.current, document));
            setSources(document.sources); setNotes(document.notes);
            setMessage(used === false ? 'ADP Agent finished. Your current setup choices were kept.' : Object.keys(document.values).length ? isSecurity ? 'Security fields populated. Review them and save setup.' : isIncident ? 'Workload fields populated below. Edit them if needed, then verify access.' : 'Fields populated. Edit any value, then save your release setup.'
              : 'ADP Agent finished without additional confirmed values. See the missing evidence below.');
          }
          if (resultTask.execution) {
            setMessage(resultTask.execution.phase === 'ready' ? (resultTask.request.inputs.l5_setup.execution?.mode === 'configure_access'
              ? 'Workload reader and selected diagnostic access verified. No investigation was started.'
              : 'Automatic investigation setup verified. Open the linked run to see its report and findings.')
              : `Setup needs attention: ${resultTask.execution.error?.code || resultTask.execution.phase}. Completed steps are retained.`);
            await incidentRef.current?.onSetupComplete?.(resultTask);
          }
          applied.current = taskId!;
          setAppliedTaskId(taskId!);
          setResultErrorTaskId(null);
        } else if (current.status === 'failed') setError(current.error?.message || current.error?.code || 'The setup Task failed.');
        if (!terminalSetupTask(current.status)) timer = setTimeout(() => void poll(), 5000);
      } catch (err) {
        if (!controller.signal.aborted) { setError(explain(err)); setResultErrorTaskId(taskId!); timer = setTimeout(() => void poll(), 10000); }
      }
    }
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [taskId, isIncident, isSecurity, productId, projectId, capability]);

  useEffect(() => {
    if (!taskId) return;
    const controller = new AbortController();
    let cursor: string | undefined, timer: ReturnType<typeof setTimeout>;
    let ended = false;
    setEvents([]);
    const connect = () => readTaskEvents(taskId, cursor, controller.signal, update => {
      if (controller.signal.aborted) return;
      if (update.kind === 'snapshot' && update.status) ended = terminalSetupTask(update.status);
      if (update.kind === 'event' && update.event) {
        const event = update.event;
        cursor = update.cursor;
        setEvents(previous => previous.some(item => item.sequence === event.sequence) ? previous : [...previous, event].slice(-60));
        if (['task.completed', 'task.cancelled', 'task.failed'].includes(event.type)) ended = true;
      }
    }).then(() => { if (!controller.signal.aborted && !ended) timer = setTimeout(connect, 1500); })
      .catch(err => { if (!controller.signal.aborted) { setError(explain(err)); timer = setTimeout(connect, 5000); } });
    void connect();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [taskId]);

  async function start() {
    if (!draft || busy || running || status === 'unavailable' || (!optionalRepository && !selection.repository_binding_id) || !selection.environment_binding_id) return;
    setBusy(true); setError(''); setMessage(prepared.current || task?.status === 'prepared' ? 'Retrying the original prepared request; recent edits remain in your form.' : 'Reading the selected Product configuration…');
    try {
      let current = draft;
      if (!current.task || terminalSetupTask(status)) {
        if (!prepared.current && continuing) {
          const saved = task!.request.inputs.l5_setup.selection;
          if (saved.repository_binding_id !== selection.repository_binding_id
            || (saved.repository_branch || '') !== (selection.repository_branch || '')
            || saved.environment_binding_id !== selection.environment_binding_id) {
            throw new Error('Select the saved repository, branch and AWS environment before continuing this plan.');
          }
          const preview = await readSetupContinuation(productId, projectId);
          if (!mounted.current) return;
          if (preview.prior_task_id !== taskId || preview.expected_revision !== draft.revision) throw new Error('The saved setup changed. Reload its latest progress.');
          prepared.current = { key: crypto.randomUUID(), continuation: true, body: {
            prior_task_id: preview.prior_task_id, snapshot: preview.snapshot, expected_revision: preview.expected_revision,
            expires_at: new Date(Date.now() + hours * 3600000).toISOString(), reason: reportOnly ? 'Finish the report for the completed DevOps setup.' : 'Continue the saved configuration phase from the DevOps setup card.',
          } };
        }
        prepared.current ??= { key: crypto.randomUUID(), body: { expected_revision: draft.revision, selection, values: securityRef.current?.values ?? incidentRef.current?.values ?? values, instructions,
            ...(execute && incidentRef.current?.accessSelection ? { execution: { mode: 'configure_access', resource_access: incidentRef.current.accessSelection, expires_at: new Date(Date.now() + hours * 3600000).toISOString() } } : execute && incidentRef.current?.canExecute ? { execution: { mode: 'configure_and_test', expires_at: new Date(Date.now() + hours * 3600000).toISOString(),
              ...(createAlarm ? { alarm_definition: { metric: alarmMetric, threshold: Number(alarmThreshold), period_seconds: alarmPeriod, evaluation_periods: alarmPeriods } } : {}) } } : {}) } };
        current = prepared.current.continuation
          ? await continueSetupTask(productId, projectId, prepared.current.body, prepared.current.key)
          : await prepareSetupTask(productId, projectId, capability, prepared.current.body, prepared.current.key);
        if (!mounted.current) return;
        setDraft(current); prepared.current = null;
      }
      if (!current.task) throw new Error('Setup preparation returned no Task request.');
      const accepted = await submitSetupTask(current.task);
      if (!mounted.current) return;
      setSnapshot(null); applied.current = null; setNotes([]);
      setDraft({ ...current, task: { ...current.task, task_id: accepted.task_id, status: accepted.status } });
      setOpen(true); setMessage(reportOnly ? 'ADP Agent is finishing the report for the completed setup. The existing investigation is retained.'
        : continuing ? 'ADP Agent is continuing the saved setup. Completed discovery is retained.'
        : execute ? 'ADP Agent is discovering, configuring and testing the selected setup.' : 'ADP Agent is populating your setup. You can continue editing.');
    } catch (err) { if (mounted.current) setError(explain(err)); }
    finally { if (mounted.current) setBusy(false); }
  }

  async function command(kind: 'message' | 'cancel') {
    if (!taskId || busy) return;
    if (kind === 'message' && !updateText.trim()) return;
    pendingCommand.current ??= { kind, id: crypto.randomUUID(), text: updateText.trim() };
    const pending = pendingCommand.current;
    if (pending.kind !== kind) { setError('Retry the unconfirmed command first.'); return; }
    setBusy(true); setError('');
    try {
      if (kind === 'message') await sendSetupInstruction(taskId, pending.text, pending.id, snapshot?.input_request?.input_request_id);
      else await cancelSetupTask(taskId, pending.id);
      if (!mounted.current) return;
      pendingCommand.current = null;
      setMessage(kind === 'message' ? 'Your update was accepted for delivery to this Task.' : 'Cancellation requested. Waiting for the Task to stop.');
      if (kind === 'message') setUpdateText('');
    } catch (err) { if (mounted.current) setError(explain(err)); }
    finally { if (mounted.current) setBusy(false); }
  }

  async function save() {
    if (!draft || busy) return;
    setBusy(true); setError('');
    try {
      const result = await saveSetupDraft(productId, projectId, capability, { expected_revision: draft.revision, selection, values });
      if (!mounted.current) return;
      setDraft(result); setMessage('Release setup saved. Native execution is not available yet.');
    } catch (err) { if (mounted.current) setError(explain(err)); }
    finally { if (mounted.current) setBusy(false); }
  }

  const stage = [...events].reverse().find(event => typeof event.data.message === 'string')?.data.message;
  const header = status === 'unavailable' ? 'Task status unavailable' : running ? String(stage || `Task ${status}`) : status === 'completed' ? appliedTaskId === taskId ? task?.execution ? task.execution.phase === 'ready' ? 'Setup completed' : 'Needs attention' : 'Completed' : resultErrorTaskId === taskId ? 'Result needs attention' : 'Reading result…'
    : reportOnly ? 'Setup complete · summary needs attention' : status === 'failed' ? 'Needs attention' : status === 'cancelled' ? 'Cancelled' : busy ? 'Reading setup evidence…' : 'Fill missing setup values';
  const selectionFields = draft && <>
      <p className="product-muted">{isIncident ? 'ADP Agent inspects the selected repository and AWS workload to prepare your setup. You can edit the resulting fields.' : 'Select a repository and AWS environment, then populate the fields or enter them yourself.'}</p>
      <div className="l5-setup-fields">
        {(!optionalRepository || draft.options.some(o => o.kind === 'repository')) && <label>Repository{optionalRepository ? ' (optional)' : ''} <select value={selection.repository_binding_id || ''} onChange={e => setSelection(s => ({ ...s, repository_binding_id: e.target.value || (optionalRepository ? null : '') }))}>
          <option value="">{optionalRepository ? 'Inspect AWS resources only' : 'Select a Product repository'}</option>{draft.options.filter(o => o.kind === 'repository').map(o => <option key={o.binding_id} value={o.binding_id}>{o.label} · {o.provider}</option>)}
        </select><small>From Product profile</small></label>}
        {isIncident && selection.repository_binding_id && <label>Branch <input value={selection.repository_branch || ''}
          placeholder="Repository default branch" onChange={e => setSelection(s => ({ ...s, repository_branch: e.target.value || null }))} />
          <small>Leave blank to inspect the repository's default branch.</small></label>}
        {!incident?.environment && <label>AWS environment <select value={selection.environment_binding_id} onChange={e => setSelection(s => ({ ...s, environment_binding_id: e.target.value }))}>
          <option value="">Select a Product environment</option>{draft.options.filter(o => o.kind === 'environment').map(o => <option key={o.binding_id} value={o.binding_id}>{o.label} · {o.account_id} · {o.region}</option>)}
        </select><small>From Product profile</small></label>}
      </div>
      {incident?.environment && <p className="product-muted">{selection.environment_binding_id
        ? 'Uses the shared AWS setup and investigation workload above.'
        : 'The saved investigation environment is unavailable or ambiguous in the Product profile. Refresh shared AWS setup before using ADP Agent.'}</p>}
  </>;
  const releaseFields = draft && !isIncident && !isSecurity && <>
    {selectionFields}
      <div className="l5-setup-fields">{draft.fields.map(field => <label key={field}>{labels[field] || field}
        {field === 'scenario_paths' ? <textarea value={Array.isArray(values[field]) ? (values[field] as string[]).join('\n') : ''}
          onChange={e => { edited.current.add(field); setValues(v => ({ ...v, [field]: e.target.value.split('\n').filter(Boolean) })); }} />
          : <input value={String(values[field] || '')} onChange={e => { edited.current.add(field); setValues(v => {
            const result = { ...v }; if (e.target.value) result[field] = e.target.value; else delete result[field]; return result;
          }); }} />}
        <small>{edited.current.has(field) ? 'Your value' : sources[field] && values[field]?.length ? `Filled by ADP Agent · ${sources[field].replace(/^file:/, '')}` : values[field]?.length ? 'Saved value' : 'Leave blank until known'}</small>
      </label>)}</div>
      <button type="button" onClick={() => void save()} disabled={busy || (!optionalRepository && !selection.repository_binding_id) || !selection.environment_binding_id}>Save release setup</button>
  </>;
  return <>
    {error && <p role="alert">{error}</p>}
    {!draft ? <button type="button" onClick={() => setReload(n => n + 1)}>{isSecurity ? 'Load Security setup' : isIncident ? 'Load incident setup' : 'Load release setup'}</button> : <>
      {!isIncident && !isSecurity && <div className="devops-capability-fields">{releaseFields}</div>}
      {isIncident && selectionFields}
    </>}
    {children}
    {draft && <>
      <details className="l5-disclosure l5-setup-agent" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
        <summary><strong>Set up with ADP Agent</strong><span role="status">{header}</span></summary>
        <div className="l5-disclosure-content">
          {isSecurity && <>
            <p className="product-muted">ADP Agent uses the shared AWS setup and this capability’s source above to fill missing fields. You can keep editing while it runs.</p>
            {!selection.environment_binding_id && <p>Select an AWS account and region in shared setup that match one environment in the Product profile.</p>}
            {!optionalRepository && !selection.repository_binding_id && <p>Select a repository in this capability card that matches one repository in the Product profile.</p>}
          </>}
          <label>Instructions for ADP Agent (optional)<textarea value={instructions} onChange={e => setInstructions(e.target.value)} maxLength={4000}
            placeholder={isSecurity ? "For example: use the architecture document for the API service and check the scan prerequisites." : isIncident ? "For example: investigate the API service in the staging environment." : "For example: use the staging deployment and its release pipeline."} disabled={running || busy || continuing} /></label>
          {isIncident && (incident?.canExecute || incident?.accessSelection) && !reportOnly && <>
            <label><input type="checkbox" checked={execute || continuing} disabled={running || busy || continuing} onChange={e => setExecute(e.target.checked)} /> {incident?.accessSelection ? 'Apply and verify workload access' : 'Configure and test automatically'}</label>
            {(execute || continuing) && <>
              <p>{incident?.accessSelection ? 'Create the scoped reader and verify the selected diagnostic access. This authorizes only the fields above and starts no investigation.' : 'Apply routing for this workload and verify one controlled alarm investigation. Existing pause and budget settings apply.'}</p>
              <label>{incident?.accessSelection ? 'Authorize setup for' : 'Authorize investigations for'} <select value={hours} disabled={running || busy} onChange={e => setHours(Number(e.target.value))}>
                <option value={2}>2 hours</option><option value={8}>8 hours</option><option value={24}>24 hours</option>
              </select></label>
              {!continuing && !incident?.accessSelection && <details><summary>New alarm settings, if needed</summary>
                <label><input type="checkbox" checked={createAlarm} disabled={running || busy} onChange={e => setCreateAlarm(e.target.checked)} /> Create an alarm with these settings if none is selected</label>
                {createAlarm && <fieldset disabled={running || busy}>
                  <label>Metric <select value={alarmMetric} onChange={e => setAlarmMetric(e.target.value)}>{['Errors', 'Throttles', 'CPUUtilization', 'MemoryUtilization'].map(metric => <option key={metric}>{metric}</option>)}</select></label>
                  <label>Threshold <input type="number" min={0} value={alarmThreshold} onChange={e => setAlarmThreshold(e.target.value)} /></label>
                  <label>Period (seconds) <input type="number" min={60} max={3600} step={60} value={alarmPeriod} onChange={e => setAlarmPeriod(Number(e.target.value))} /></label>
                  <label>Evaluation periods <input type="number" min={1} max={10} value={alarmPeriods} onChange={e => setAlarmPeriods(Number(e.target.value))} /></label>
                </fieldset>}
              </details>}
            </>}
          </>}
          {reportOnly ? <p>Setup and its investigation completed. Finish the agent summary using the saved report and findings.</p>
            : refreshReader ? <p>Reader verification expired before configuration. Continue with the saved discovery; ADP verifies current access before configuring and testing.</p>
              : continuing && <p>Continue the saved plan from configuration using its original repository, AWS workload and instructions, then verify its alarm investigation. ADP checks the failed operation before proceeding.</p>}
          <button type="button" onClick={() => void start()} disabled={busy || running || !continuing && execute && createAlarm && !alarmThreshold.trim() || status === 'unavailable' || (!optionalRepository && !selection.repository_binding_id) || !selection.environment_binding_id}>
            {task && !taskId && status === 'prepared' ? 'Retry Task submission' : reportOnly ? 'Finish report' : continuing ? 'Continue setup' : execute ? (incident?.accessSelection ? 'Apply and verify access' : 'Set up and test') : 'Populate setup'}</button>
          {running && <>
            {snapshot?.input_request && <p>{snapshot.input_request.prompt}</p>}
            <label>Send an update<textarea value={updateText} onChange={e => setUpdateText(e.target.value)} maxLength={4000} /></label>
            <button type="button" disabled={busy || !updateText.trim()} onClick={() => void command('message')}>Send update</button>
            <button type="button" disabled={busy} onClick={() => void command('cancel')}>Cancel</button>
          </>}
          {events.length > 0 && <ol className="l5-setup-timeline" aria-label="Setup activity" aria-live="polite" aria-relevant="additions">
            {events.filter(e => typeof e.data.message === 'string' || e.type.startsWith('task.')).map(e => <li key={e.sequence}>
              <time dateTime={e.timestamp}>{new Date(e.timestamp).toLocaleTimeString()}</time>
              <span>{String(e.data.message || e.type.replace(/\./g, ' '))}</span>
            </li>)}
          </ol>}
          {task?.execution && <div aria-label="Setup stages" role="status">
            <ol>{(task.request.inputs.l5_setup.execution?.mode === 'configure_access'
              ? ['discovering', 'authorizing', 'configuring', 'verifying', 'cleaning_access', 'ready']
              : ['discovering', 'validating', 'configuring', 'authorizing', 'testing', 'verifying', 'ready']).map((stage, index, stages) => {
              const active = stages.indexOf(task.execution!.phase === 'access_failed' ? 'verifying' : task.execution!.phase);
              const ended = terminalSetupTask(status);
              const activeLabel = status === 'cancelled' ? 'Stopped' : ended || task.execution!.error ? 'Needs attention' : 'In progress';
              return <li key={stage} aria-current={active === index ? 'step' : undefined}>
                {stage === 'cleaning_access' ? 'Closing setup permission' : stage[0].toUpperCase() + stage.slice(1)} · {index < active || stage === 'ready' && active === index ? 'Completed' : index === active ? activeLabel : ended ? 'Not run' : 'Pending'}
              </li>;
            })}</ol>
            {task.execution.error && <p>Needs attention: {task.execution.error.code}</p>}
            {task.execution.run_id && <a href={`${productServicePath(productId, projectId, 'devops')}?run_id=${encodeURIComponent(task.execution.run_id)}#l5-devops-results`}>View investigation</a>}
          </div>}
          {taskId && <small>Task {taskId}</small>}
          {status === 'unavailable' && <p>Task progress is temporarily unavailable. Your saved fields are still editable.</p>}
          {notes.length > 0 && (compact
            ? <details className="devops-setup-notes"><summary>Discovery notes</summary><ul>{notes.map((note, i) => <li key={i}>{note}</li>)}</ul></details>
            : <ul>{notes.map((note, i) => <li key={i}>{note}</li>)}</ul>)}
        </div>
      </details>
      {message && <p role="status">{message}</p>}
      {!compact && !isIncident && !isSecurity && <p className="product-muted">{capability === 'release_readiness'
        ? 'Release readiness execution is not available yet: the native release comparison contract still needs qualification.'
        : 'Release verification execution is not available yet: the native executor, test profile and deployment evidence need qualification.'}</p>}
    </>}
  </>;
}
