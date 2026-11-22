import './releaseSetup.css';
import { useEffect, useRef, useState } from 'react';
import { readTaskEvents, type TaskEvent } from '@/services/taskActivity';
import {
  cancelSetupTask, downloadSetupDocument, mergeSetupAutofill, prepareSetupTask, readSetupDraft, readSetupTask,
  saveSetupDraft, sendSetupInstruction, submitSetupTask, terminalSetupTask,
  type ReleaseCapability, type SetupCapability, type SetupDocument, type SetupTask, type SetupDraft, type SetupSelection, type SetupTaskSnapshot, type SetupValues,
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

export default function DevOpsReleaseSetup(props: Props) {
  const [capability, setCapability] = useState<ReleaseCapability>('release_readiness');
  return <section className="devops-panel devops-release-setup" aria-label="Release setup">
    <h3>Release setup</h3>
    <label>Capability <select value={capability} onChange={event => setCapability(event.target.value as ReleaseCapability)}>
      <option value="release_readiness">Release readiness</option><option value="release_verification">Release verification</option>
    </select></label>
    <ReleaseForm key={`${props.tenantId}:${props.productId}:${props.projectId}:${capability}`} {...props} capability={capability} />
  </section>;
}

export function ReleaseForm({ productId, projectId, capability, incident }: Props & { capability: SetupCapability;
  incident?: { values: SetupValues; onAutofill: (document: SetupDocument, task: SetupTask) => boolean | void | Promise<boolean | void> } }) {
  const isIncident = capability === 'investigation';
  const incidentRef = useRef(incident); incidentRef.current = incident;
  const [draft, setDraft] = useState<SetupDraft | null>(null);
  const [selection, setSelection] = useState<SetupSelection>({ repository_binding_id: isIncident ? null : '', environment_binding_id: '' });
  const selectionRef = useRef(selection); selectionRef.current = selection;
  const [values, setValues] = useState<SetupValues>({});
  const valuesRef = useRef(values); valuesRef.current = values;
  const [sources, setSources] = useState<Record<string, string>>({});
  const edited = useRef(new Set<string>());
  const [instructions, setInstructions] = useState('');
  const [updateText, setUpdateText] = useState('');
  const [snapshot, setSnapshot] = useState<SetupTaskSnapshot | null>(null);
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [notes, setNotes] = useState<string[]>([]);
  const [reload, setReload] = useState(0);
  const mounted = useRef(true);
  const prepared = useRef<{ key: string; body: unknown } | null>(null);
  const pendingCommand = useRef<{ kind: 'message' | 'cancel'; id: string; text: string } | null>(null);
  const applied = useRef<string | null>(null);
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    readSetupDraft(productId, projectId, capability, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setDraft(result); setValues(result.values); edited.current = new Set();
      setSnapshot(null); setNotes([]); setSources({});
      const repos = result.options.filter(o => o.kind === 'repository'), envs = result.options.filter(o => o.kind === 'environment');
      setSelection(result.selection || { repository_binding_id: repos.length === 1 ? repos[0].binding_id : isIncident ? null : '',
        environment_binding_id: envs.length === 1 ? envs[0].binding_id : '' });
      setError('');
    }).catch(err => { if (!controller.signal.aborted) setError(explain(err)); });
    return () => { mounted.current = false; controller.abort(); };
  }, [productId, projectId, capability, isIncident, reload]);

  const task = draft?.task;
  const taskId = task?.task_id;
  const status = (snapshot?.task_id === taskId ? snapshot?.status : null) || task?.status || '';
  const running = Boolean(taskId && !terminalSetupTask(status));

  useEffect(() => {
    if (!taskId || !task || !draft) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const current = await readSetupTask(taskId!, controller.signal);
        if (controller.signal.aborted) return;
        if (current.task_id !== taskId) throw new Error('Setup Task identity changed.');
        setSnapshot(current);
        if (current.status === 'completed' && applied.current !== taskId) {
          let resultTask = task!;
          if (task!.request.inputs.l5_setup.discovery?.version === 1) {
            const refreshed = await readSetupDraft(productId, projectId, capability, controller.signal);
            if (refreshed.task?.task_id !== taskId) throw new Error('The current setup Task changed. Reload its latest result.');
            resultTask = refreshed.task;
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
            const used = incidentRef.current ? await incidentRef.current.onAutofill(document, task!) : true;
            if (controller.signal.aborted) return;
            setValues(previous => mergeSetupAutofill(previous, edited.current, document));
            setSources(document.sources); setNotes(document.notes);
            setMessage(used === false ? 'ADP Agent finished. Your current workload settings were kept.' : Object.keys(document.values).length ? isIncident ? 'Workload fields populated below. Edit them if needed, then verify access.' : 'Fields populated. Edit any value, then save your release setup.'
              : 'ADP Agent finished without additional confirmed values. See the missing evidence below.');
          }
          applied.current = taskId!;
        } else if (current.status === 'failed') setError(current.error?.message || current.error?.code || 'The setup Task failed.');
        if (!terminalSetupTask(current.status)) timer = setTimeout(() => void poll(), 5000);
      } catch (err) {
        if (!controller.signal.aborted) { setError(explain(err)); timer = setTimeout(() => void poll(), 10000); }
      }
    }
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [taskId, task, draft, isIncident]);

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
    if (!draft || busy || running || status === 'unavailable' || (!isIncident && !selection.repository_binding_id) || !selection.environment_binding_id) return;
    setBusy(true); setError(''); setMessage(prepared.current || task?.status === 'prepared' ? 'Retrying the original prepared request; recent edits remain in your form.' : 'Reading the selected Product configuration…');
    try {
      let current = draft;
      if (!current.task || terminalSetupTask(status)) {
        prepared.current ??= { key: crypto.randomUUID(), body: { expected_revision: draft.revision, selection, values: incidentRef.current?.values ?? values, instructions } };
        current = await prepareSetupTask(productId, projectId, capability, prepared.current.body, prepared.current.key);
        if (!mounted.current) return;
        setDraft(current); prepared.current = null;
      }
      if (!current.task) throw new Error('Setup preparation returned no Task request.');
      const accepted = await submitSetupTask(current.task);
      if (!mounted.current) return;
      setSnapshot(null); applied.current = null; setNotes([]);
      setDraft({ ...current, task: { ...current.task, task_id: accepted.task_id, status: accepted.status } });
      setOpen(true); setMessage('ADP Agent is populating your setup. You can continue editing.');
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
  const header = status === 'unavailable' ? 'Task status unavailable' : running ? String(stage || `Task ${status}`) : status === 'completed' ? applied.current === taskId ? 'Completed' : 'Reading result…'
    : status === 'failed' ? 'Needs attention' : status === 'cancelled' ? 'Cancelled' : busy ? 'Reading setup evidence…' : 'Fill missing setup values';
  return <>
    {error && <p role="alert">{error}</p>}
    {!draft ? <button type="button" onClick={() => setReload(n => n + 1)}>{isIncident ? 'Load incident setup' : 'Load release setup'}</button> : <>
      <p className="product-muted">{isIncident ? 'ADP Agent inspects the selected repository and AWS workload to prepare your setup. You can edit the resulting fields.' : 'Select a repository and AWS environment, then populate the fields or enter them yourself.'}</p>
      <div className="l5-setup-fields">
        {(!isIncident || draft.options.some(o => o.kind === 'repository')) && <label>Repository{isIncident ? ' (optional)' : ''} <select value={selection.repository_binding_id || ''} onChange={e => setSelection(s => ({ ...s, repository_binding_id: e.target.value || (isIncident ? null : '') }))}>
          <option value="">{isIncident ? 'Inspect AWS resources only' : 'Select a Product repository'}</option>{draft.options.filter(o => o.kind === 'repository').map(o => <option key={o.binding_id} value={o.binding_id}>{o.label} · {o.provider}</option>)}
        </select><small>From Product profile</small></label>}
        {isIncident && selection.repository_binding_id && <label>Branch <input value={selection.repository_branch || ''}
          placeholder="Repository default branch" onChange={e => setSelection(s => ({ ...s, repository_branch: e.target.value || null }))} />
          <small>Leave blank to inspect the repository's default branch.</small></label>}
        <label>AWS environment <select value={selection.environment_binding_id} onChange={e => setSelection(s => ({ ...s, environment_binding_id: e.target.value }))}>
          <option value="">Select a Product environment</option>{draft.options.filter(o => o.kind === 'environment').map(o => <option key={o.binding_id} value={o.binding_id}>{o.label} · {o.account_id} · {o.region}</option>)}
        </select><small>From Product profile</small></label>
      </div>
      <details className="l5-disclosure l5-setup-agent" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
        <summary><strong>Set up with ADP Agent</strong><span role="status">{header}</span></summary>
        <div className="l5-disclosure-content">
          <label>Instructions for ADP Agent (optional)<textarea value={instructions} onChange={e => setInstructions(e.target.value)} maxLength={4000}
            placeholder={isIncident ? "For example: investigate the API service in the staging environment." : "For example: use the staging deployment and its release pipeline."} disabled={running || busy} /></label>
          <button type="button" onClick={() => void start()} disabled={busy || running || status === 'unavailable' || (!isIncident && !selection.repository_binding_id) || !selection.environment_binding_id}>
            {task && !taskId && status === 'prepared' ? 'Retry Task submission' : 'Populate setup'}</button>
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
          {taskId && <small>Task {taskId}</small>}
          {status === 'unavailable' && <p>Task progress is temporarily unavailable. Your saved fields are still editable.</p>}
          {notes.length > 0 && <ul>{notes.map((note, i) => <li key={i}>{note}</li>)}</ul>}
        </div>
      </details>
      {!isIncident && <div className="l5-setup-fields">{draft.fields.map(field => <label key={field}>{labels[field] || field}
        {field === 'scenario_paths' ? <textarea value={Array.isArray(values[field]) ? (values[field] as string[]).join('\n') : ''}
          onChange={e => { edited.current.add(field); setValues(v => ({ ...v, [field]: e.target.value.split('\n').filter(Boolean) })); }} />
          : <input value={String(values[field] || '')} onChange={e => { edited.current.add(field); setValues(v => {
            const result = { ...v }; if (e.target.value) result[field] = e.target.value; else delete result[field]; return result;
          }); }} />}
        <small>{edited.current.has(field) ? 'Your value' : sources[field] && values[field]?.length ? `Filled by ADP Agent · ${sources[field].replace(/^file:/, '')}` : values[field]?.length ? 'Saved value' : 'Leave blank until known'}</small>
      </label>)}</div>}
      {!isIncident && <button type="button" onClick={() => void save()} disabled={busy || (!isIncident && !selection.repository_binding_id) || !selection.environment_binding_id}>Save release setup</button>}
      {message && <p role="status">{message}</p>}
      {!isIncident && <p className="product-muted">{capability === 'release_readiness'
        ? 'Release readiness execution is not available yet: the native release comparison contract still needs qualification.'
        : 'Release verification execution is not available yet: the native executor, test profile and deployment evidence need qualification.'}</p>}
    </>}
  </>;
}
