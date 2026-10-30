import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import TransformRunsResults from './TransformRunsResults';
import {
  getTransformConfiguration, getTransformConfigurationVersion, getTransformOptions, saveTransformConfiguration,
  type TransformConfiguration, type TransformOptions, type TransformSettings, type Versioned,
} from '@/services/l5Services';

interface Props { productId: string; projectId: string; tenantId: string }

const initialSettings = JSON.stringify({ region: '', read_paths: [], write_paths: [], excluded_paths: [],
  goal_defaults: { kind: 'refactor', summary: '' } }, null, 2);
const statusOf = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error ? error.status : undefined;

export default function TransformServiceTab({ productId, projectId, tenantId }: Props) {
  const [options, setOptions] = useState<TransformOptions | null>(null);
  const [configuration, setConfiguration] = useState<Versioned<TransformConfiguration> | null>(null);
  const [history, setHistory] = useState<TransformConfiguration | null>(null);
  const [source, setSource] = useState('');
  const [connection, setConnection] = useState('');
  const [capability, setCapability] = useState<TransformOptions['capabilities'][number] | ''>('');
  const [settings, setSettings] = useState(initialSettings);
  const [enabled, setEnabled] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [conflicted, setConflicted] = useState(false);
  const [revoked, setRevoked] = useState(false);
  const previouslyRead = useRef(false);

  const onRunAccessDenied = useCallback(() => {
    setRevoked(true); setOptions(null); setConfiguration(null); setHistory(null);
    setError('Transform access is unavailable for this workspace. Previously shown details were removed.');
  }, []);

  const validScope = useCallback((value: TransformConfiguration) =>
    value.scope.tenant_id === tenantId && value.scope.product_id === productId && value.scope.project_id === projectId
    && value.settings.service_id === 'transform'
    && value.settings.profile_ref?.tenant_id === tenantId && value.settings.profile_ref?.project_id === projectId
    && value.settings.profile_ref?.record_type === 'product' && value.settings.profile_ref?.record_id === productId,
  [tenantId, productId, projectId]);

  const load = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      const choices = await getTransformOptions(productId, projectId);
      if (choices.service_id !== 'transform' || [...choices.connections, ...choices.sources].some(ref =>
        ref.tenant_id !== tenantId || ref.project_id !== projectId)) throw { status: 403 };
      let current: Versioned<TransformConfiguration> | null = null;
      try {
        current = await getTransformConfiguration(productId, projectId);
      } catch (readError) {
        if (statusOf(readError) !== 404 || previouslyRead.current) throw readError;
      }
      if (current && !validScope(current.value)) throw { status: 403 };
      if (current) previouslyRead.current = true;
      setOptions(choices);
      setConfiguration(current);
      setHistory(null);
      setSource(current ? String(choices.sources.findIndex(ref => JSON.stringify(ref) === JSON.stringify(current.value.settings.source_refs[0]))) : '');
      setConnection(current ? String(choices.connections.findIndex(ref => JSON.stringify(ref) === JSON.stringify(current.value.settings.transform.connection_ref))) : '');
      setCapability(current?.value.settings.capabilities[0] ?? choices.capabilities[0] ?? '');
      setSettings(current ? JSON.stringify(current.value.settings.transform, null, 2) : initialSettings);
      setEnabled(current?.value.settings.enabled ?? false);
      setReason('');
      setConflicted(false);
      setRevoked(false);
      setMessage('');
    } catch (loadError) {
      setOptions(null);
      setConfiguration(null);
      setHistory(null);
      if (statusOf(loadError) === 403 || statusOf(loadError) === 404) {
        setRevoked(true);
        setError('Transform access is unavailable for this workspace. Previously shown details were removed.');
      } else setError('Transform configuration could not be loaded. Try again.');
    } finally { setBusy(false); }
  }, [productId, projectId, tenantId, validScope]);

  useEffect(() => { void load(); }, [load]);

  async function showVersion(revision: number) {
    if (!configuration || busy) return;
    setBusy(true);
    setError('');
    try {
      const version = await getTransformConfigurationVersion(productId, projectId, revision);
      if (!validScope(version.value) || version.value.configuration_id !== configuration.value.configuration_id) throw { status: 403 };
      setHistory(version.value);
    } catch (readError) {
      if (statusOf(readError) === 403 || statusOf(readError) === 404) {
        setConfiguration(null); setOptions(null); setHistory(null); setRevoked(true);
        setError('Transform access is unavailable for this workspace. Previously shown details were removed.');
      } else setError('Configuration history could not be loaded.');
    } finally { setBusy(false); }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!options || busy || conflicted || !capability || source === '' || connection === '') return;
    const chosenSource = options.sources[Number(source)];
    const chosenConnection = options.connections[Number(connection)];
    if (!chosenSource || !chosenConnection) return;
    const previous = configuration?.value.settings;
    const sourceChanged = JSON.stringify([chosenSource]) !== JSON.stringify(previous?.source_refs ?? []);
    if (sourceChanged && !reason.trim()) {
      setError('Explain why this repository revision differs from the inherited Product source.');
      return;
    }
    let transform: TransformSettings;
    try {
      const parsed: unknown = JSON.parse(settings);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('invalid settings');
      transform = { ...(parsed as TransformSettings), connection_ref: chosenConnection };
    } catch {
      setError('Transform settings must be a JSON object with a valid region, paths and goal.');
      return;
    }
    setBusy(true);
    setError('');
    try {
      const existingSourceOverride = previous?.overrides.find(item => item.field === 'source_refs');
      const overrides = (previous?.overrides ?? []).filter(item => item.field !== 'source_refs');
      if (sourceChanged) overrides.push({ field: 'source_refs', reason: reason.trim(), value: [chosenSource] });
      else if (existingSourceOverride) overrides.push(existingSourceOverride);
      const saved = await saveTransformConfiguration(productId, projectId, {
        service_id: 'transform', capabilities: [capability], enabled,
        ...(sourceChanged || existingSourceOverride ? { source_refs: [chosenSource] } : {}), transform, overrides,
      }, configuration?.etag);
      if (!validScope(saved.value)) throw { status: 403 };
      previouslyRead.current = true;
      setConfiguration(saved);
      setHistory(null);
      setConflicted(false);
      setMessage('Configuration saved. Readiness is reported by the service; no run or publication was started.');
    } catch (saveError) {
      if (statusOf(saveError) === 412) {
        setConflicted(true); setConfiguration(null); setHistory(null);
        setError('Configuration changed elsewhere. Refresh before editing; stale changes will not be replayed.');
      } else if (statusOf(saveError) === 403 || statusOf(saveError) === 404) {
        setRevoked(true); setOptions(null); setConfiguration(null); setHistory(null);
        setError('Transform access is unavailable for this workspace. Previously shown details were removed.');
      } else setError(`Configuration was not saved${typeof statusOf(saveError) === 'number' ? ` (HTTP ${statusOf(saveError)})` : ''}.`);
    } finally { setBusy(false); }
  }

  return <section className="space-y-4" aria-label="Transform service">
    <h2>Transform configuration</h2>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {(revoked || conflicted || !options) && <button type="button" onClick={() => void load()} disabled={busy}>Refresh Transform access and configuration</button>}
    {options && !revoked && <>
      {options.unavailable_reasons.length > 0 && <p>Unavailable inputs: {options.unavailable_reasons.join(', ')}</p>}
      {options.readiness?.map(item => <p key={item.capability}>{item.capability}: {item.status} — {item.gaps.map(gap => gap.code).join(', ') || 'no reported gaps'}</p>)}
      {configuration && <div><p>Revision {configuration.value.revision}: {configuration.value.state}; gaps: {configuration.value.gaps.join(', ') || 'none'}; handoff: {configuration.value.handoff_state}</p>
        <label>Configuration history <select aria-label="Configuration history" value={history?.revision ?? ''} onChange={event => event.target.value ? void showVersion(Number(event.target.value)) : setHistory(null)}>
          <option value="">Current revision</option>
          {Array.from({ length: configuration.value.revision }, (_, index) => index + 1).map(revision =>
            <option key={revision} value={revision}>Revision {revision}</option>)}
        </select></label>
        {history && <p role="status">Historical revision {history.revision}: {history.state}; gaps: {history.gaps.join(', ') || 'none'}. Read-only.</p>}
      </div>}
      <form onSubmit={event => void save(event)} className="space-y-3">
        <label>Repository commit <select value={source} onChange={event => setSource(event.target.value)}>
          <option value="">Choose an authorized source revision</option>
          {options.sources.filter(ref => ref.record_type === 'repository_commit').map(ref => {
            const index = options.sources.indexOf(ref);
            return <option key={index} value={index}>{ref.record_id} ({ref.record_revision})</option>;
          })}
        </select></label>
        <label>Connection <select value={connection} onChange={event => setConnection(event.target.value)}>
          <option value="">Choose an authorized connection</option>
          {options.connections.map((ref, index) => <option key={index} value={index}>{ref.record_id} ({ref.record_revision})</option>)}
        </select></label>
        <label>Capability <select value={capability} onChange={event => setCapability(event.target.value as typeof capability)}>
          <option value="">Choose a selected Product capability</option>
          {options.capabilities.map(item => <option key={item} value={item}>{item.replace('_', ' ')}</option>)}
        </select></label>
        <label>Transform settings (JSON) <textarea value={settings} onChange={event => setSettings(event.target.value)} rows={12} className="block w-full rounded border p-2" /></label>
        <p>Specify scoped executor and test-policy references, region, read/write/excluded paths, and a goal. Missing inputs and unqualified executors remain visible rather than starting a run.</p>
        <label>Reason for explicit repository choice <input value={reason} onChange={event => setReason(event.target.value)} /></label>
        <label><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} /> Enable configuration</label>
        <button className="product-primary" type="submit" disabled={busy || conflicted || !capability || source === '' || connection === ''}>Save Transform configuration</button>
      </form>
      {configuration && <TransformRunsResults productId={productId} projectId={projectId} tenantId={tenantId} configuration={configuration} onAccessDenied={onRunAccessDenied} />}
    </>}
  </section>;
}
