import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import {
  checkWellArchitectedConfiguration, getWellArchitectedConfiguration, getWellArchitectedOptions,
  saveWellArchitectedConfiguration, type WellArchitectedConfiguration, type WellArchitectedOptions,
  type WellArchitectedSettings, type Versioned,
} from '@/services/l5Services';
import type { RecordReference } from '@/services/products';
import WellArchitectedRunsResults from './WellArchitectedRunsResults';

interface Props { productId: string; projectId: string; tenantId: string }
const pillars: WellArchitectedSettings['pillars'] = [
  'COST_OPTIMIZATION', 'SECURITY', 'RESILIENCE', 'PERFORMANCE', 'OPERATIONAL_EXCELLENCE',
];
const statusOf = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error ? error.status : undefined;

export default function WellArchitectedServiceTab({ productId, projectId, tenantId }: Props) {
  const [options, setOptions] = useState<WellArchitectedOptions | null>(null);
  const [configuration, setConfiguration] = useState<Versioned<WellArchitectedConfiguration> | null>(null);
  const [selectedSources, setSelectedSources] = useState<RecordReference[]>([]);
  const [selectedPillars, setSelectedPillars] = useState<WellArchitectedSettings['pillars']>([]);
  const [connection, setConnection] = useState('');
  const [region, setRegion] = useState('');
  const [reason, setReason] = useState('');
  const [check, setCheck] = useState<{ ready: boolean; gaps: string[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [conflicted, setConflicted] = useState(false);
  const [revoked, setRevoked] = useState(false);
  const previouslyRead = useRef(false);

  const scoped = useCallback((ref: RecordReference) => ref.tenant_id === tenantId && ref.project_id === projectId,
    [tenantId, projectId]);
  const validConfiguration = useCallback((value: WellArchitectedConfiguration) =>
    value.scope.tenant_id === tenantId && value.scope.product_id === productId && value.scope.project_id === projectId
    && value.settings.service_id === 'well_architected'
    && value.settings.profile_ref.tenant_id === tenantId && value.settings.profile_ref.project_id === projectId
    && value.settings.profile_ref.record_type === 'product' && value.settings.profile_ref.record_id === productId
    && value.settings.source_refs.every(scoped)
    && (!value.settings.connection_ref || scoped(value.settings.connection_ref)),
  [tenantId, productId, projectId, scoped]);
  const deny = useCallback(() => {
    setOptions(null); setConfiguration(null); setCheck(null); setSelectedSources([]);
    setRevoked(true); setError('Well-Architected access is unavailable. Previously shown details were removed.');
  }, []);

  const load = useCallback(async () => {
    setBusy(true); setError(''); setMessage(''); setCheck(null);
    try {
      const available = await getWellArchitectedOptions(productId, projectId);
      if ([...available.sources, ...available.connections].some(ref => !scoped(ref))) throw { status: 403 };
      let current: Versioned<WellArchitectedConfiguration> | null = null;
      try { current = await getWellArchitectedConfiguration(productId, projectId); }
      catch (readError) { if (statusOf(readError) !== 404 || previouslyRead.current) throw readError; }
      if (current && !validConfiguration(current.value)) throw { status: 403 };
      if (current) previouslyRead.current = true;
      setOptions(available); setConfiguration(current);
      setSelectedSources(current?.value.settings.source_refs ?? []);
      setSelectedPillars(current?.value.settings.well_architected.pillars ?? []);
      setConnection(current?.value.settings.connection_ref
        ? String(available.connections.findIndex(ref => JSON.stringify(ref) === JSON.stringify(current.value.settings.connection_ref))) : '');
      setRegion(current?.value.settings.region ?? '');
      setRevoked(false); setConflicted(false); setReason('');
    } catch (loadError) {
      setOptions(null); setConfiguration(null); setSelectedSources([]);
      if (statusOf(loadError) === 403 || statusOf(loadError) === 404) deny();
      else setError('Well-Architected configuration could not be loaded. Try again.');
    } finally { setBusy(false); }
  }, [productId, projectId, scoped, validConfiguration, deny]);

  useEffect(() => { void load(); }, [load]);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!options || !options.capabilities.includes('architecture_review') || !selectedSources.length || !selectedPillars.length) return;
    if (!reason.trim()) { setError('Explain the explicit source, connection and region choices.'); return; }
    if (connection === '' || !region.trim()) {
      setError('Select an authorized connection and an explicit region.'); return;
    }
    const connectionIndex = Number(connection);
    const chosenConnection = Number.isInteger(connectionIndex) && connectionIndex >= 0 ? options.connections[connectionIndex] : undefined;
    if (!chosenConnection || !scoped(chosenConnection)) {
      setError('Select an authorized connection and an explicit region.'); return;
    }
    const sourceOverride = { field: 'source_refs', reason: reason.trim(), value: selectedSources };
    setBusy(true); setError(''); setCheck(null);
    try {
      const saved = await saveWellArchitectedConfiguration(productId, projectId, {
        service_id: 'well_architected', capabilities: ['architecture_review'], enabled: configuration?.value.settings.enabled ?? false,
        source_refs: selectedSources, connection_ref: chosenConnection, region: region.trim(),
        overrides: [sourceOverride, { field: 'connection_ref', reason: reason.trim(), value: chosenConnection },
          { field: 'region', reason: reason.trim(), value: region.trim() }],
        well_architected: { goal_refs: [], ...configuration?.value.settings.well_architected,
          review_mode: 'source_only', pillars: selectedPillars },
      }, configuration?.etag);
      if (!validConfiguration(saved.value)) throw { status: 403 };
      previouslyRead.current = true;
      setConfiguration(saved); setMessage(`Configuration revision ${saved.value.revision} saved; no review or AWS discovery was started.`);
    } catch (saveError) {
      if (statusOf(saveError) === 412) {
        setConfiguration(null); setConflicted(true);
        setError('Configuration changed elsewhere. Refresh before editing; stale choices were not replayed.');
      } else if (statusOf(saveError) === 403 || statusOf(saveError) === 404) deny();
      else setError(`Configuration was not saved${typeof statusOf(saveError) === 'number' ? ` (HTTP ${statusOf(saveError)})` : ''}.`);
    } finally { setBusy(false); }
  }

  async function checkReadiness() {
    setBusy(true); setError(''); setCheck(null);
    try { setCheck(await checkWellArchitectedConfiguration(productId, projectId)); }
    catch (checkError) {
      if (statusOf(checkError) === 403 || statusOf(checkError) === 404) deny();
      else setError(`Readiness could not be checked${typeof statusOf(checkError) === 'number' ? ` (HTTP ${statusOf(checkError)})` : ''}.`);
    } finally { setBusy(false); }
  }

  return <section aria-label="Well-Architected service" className="space-y-4">
    <h2>Well-Architected source-only review</h2>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {(revoked || conflicted || !options) && <button type="button" onClick={() => void load()} disabled={busy}>Refresh Well-Architected access</button>}
    {options && !revoked && <>
      {options.unavailable_reasons.length > 0 && <p>Unavailable: {options.unavailable_reasons.join(', ')}</p>}
      {configuration && <div>
        <p>Revision {configuration.value.revision}: {configuration.value.state}; gaps: {configuration.value.gaps.join(', ') || 'none'}; handoff: {configuration.value.handoff_state}</p>
        <p>Inherited: {configuration.value.inherited_fields.join(', ') || 'none'}; purpose: {configuration.value.settings.purpose || 'not provided'}; classification: {configuration.value.settings.classification || 'not provided'}</p>
      </div>}
      <form onSubmit={event => void save(event)} className="space-y-3">
        <fieldset><legend>Pinned review sources</legend>{options.sources.filter(ref => ['document', 'repository_commit'].includes(ref.record_type)).map(ref =>
          <label key={`${ref.source_connection_id}:${ref.record_type}:${ref.record_id}:${ref.record_revision}`} className="block">
            <input type="checkbox" checked={selectedSources.some(item => JSON.stringify(item) === JSON.stringify(ref))}
              onChange={event => setSelectedSources(current => event.target.checked ? [...current, ref] : current.filter(item => JSON.stringify(item) !== JSON.stringify(ref)))} />
            {ref.record_type}: {ref.record_id} ({ref.record_revision})
          </label>)}</fieldset>
        <fieldset><legend>Review pillars</legend>{pillars.map(pillar => <label key={pillar} className="block">
          <input type="checkbox" checked={selectedPillars.includes(pillar)} onChange={event => setSelectedPillars(current => event.target.checked ? [...current, pillar] : current.filter(item => item !== pillar))} />{pillar}
        </label>)}</fieldset>
        <label>Authorized connection <select value={connection} onChange={event => setConnection(event.target.value)}>
          <option value="">Select a connection</option>{options.connections.map((ref, index) => <option key={index} value={index}>{ref.record_id} ({ref.record_revision})</option>)}
        </select></label>
        <label>Provider region <input value={region} onChange={event => setRegion(event.target.value)} /></label>
        <label>Reason for explicit choices <input value={reason} onChange={event => setReason(event.target.value)} /></label>
        <button type="submit" disabled={busy || conflicted || !options.capabilities.includes('architecture_review') || !selectedSources.length || !selectedPillars.length}>Save review draft</button>
      </form>
      {configuration && <><button type="button" onClick={() => void checkReadiness()} disabled={busy}>Check review readiness</button>
        {check && <p role="status">Readiness: {check.ready ? 'ready' : 'not ready'}; gaps: {check.gaps.join(', ') || 'none'}</p>}
        <WellArchitectedRunsResults productId={productId} projectId={projectId} tenantId={tenantId} configuration={configuration} eligible={options.capabilities.includes('architecture_review')} onAccessDenied={deny} /></>}
    </>}
  </section>;
}
