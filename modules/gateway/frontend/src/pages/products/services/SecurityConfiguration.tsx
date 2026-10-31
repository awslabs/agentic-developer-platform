import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import SecurityEvidencePanel from './SecurityEvidencePanel';
import { getSecurityConfiguration, getSecurityOptions, listSecurityBindings, saveSecurityConfiguration, matchesSecurityScope, type SecurityBinding, type SecurityConfiguration as Configuration, type SecurityOptions, type Versioned } from '@/services/l5Services';

interface Props { productId: string; projectId: string; tenantId?: string; onRead?: (configuration: Versioned<Configuration> | null, options: SecurityOptions | null) => void; onAccessDenied?: () => void }

type Capability = SecurityOptions['capabilities'][number];

const failure = (error: unknown) => {
  if (typeof error === 'object' && error !== null && 'status' in error) {
    if (error.status === 412) return 'This configuration changed elsewhere. Refresh it before making another edit.';
    if (error.status === 403 || error.status === 404) return 'Security information is unavailable for this workspace.';
  }
  return 'Security could not be loaded or saved. Try again.';
};

export default function SecurityConfiguration({ productId, projectId, tenantId, onRead, onAccessDenied }: Props) {
  const [options, setOptions] = useState<SecurityOptions | null>(null);
  const hadConfiguration = useRef(false);
  const [configuration, setConfiguration] = useState<Versioned<Configuration> | null>(null);
  const [capabilities, setCapabilities] = useState<Capability[]>([]);
  const [connection, setConnection] = useState('');
  const [region, setRegion] = useState('');
  const [sources, setSources] = useState<string[]>([]);
  const [sourceSelectionTouched, setSourceSelectionTouched] = useState(false);
  const [overrideReason, setOverrideReason] = useState('');
  const [bindings, setBindings] = useState<SecurityBinding[]>([]);
  const [manualEnabled, setManualEnabled] = useState(false);
  const [manualCapability, setManualCapability] = useState<Capability | ''>('');
  const [manualBinding, setManualBinding] = useState('');
  const [manualSources, setManualSources] = useState<string[]>([]);
  const [manualTriggerId, setManualTriggerId] = useState('');
  const [pollInterval, setPollInterval] = useState(600);
  const [pollGrace, setPollGrace] = useState(300);
  const [stallAfter, setStallAfter] = useState('');
  const [visibility, setVisibility] = useState<'only_me' | 'product_team'>('only_me');
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [conflicted, setConflicted] = useState(false);
  const [needFreshEdit, setNeedFreshEdit] = useState(false);
  const [editedSinceRefresh, setEditedSinceRefresh] = useState(false);
  const [evidenceChallenge, setEvidenceChallenge] = useState<string | undefined>();
  const [evidenceReceipt, setEvidenceReceipt] = useState<string | undefined>();
  const [evidenceUncertain, setEvidenceUncertain] = useState(false);

  const load = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      const choices = await getSecurityOptions(productId, projectId);
      let current: Versioned<Configuration> | null = null;
      try {
        current = await getSecurityConfiguration(productId, projectId);
      } catch (readError) {
        if (!(typeof readError === 'object' && readError !== null && 'status' in readError && readError.status === 404 && !hadConfiguration.current)) throw readError;
      }
      if (current && (!matchesSecurityScope(current.value.scope, current.value.scope, productId, projectId)
        || (tenantId && current.value.scope.tenant_id !== tenantId)
        || (current.value.settings.profile_ref && (current.value.settings.profile_ref.tenant_id !== current.value.scope.tenant_id
          || current.value.settings.profile_ref.project_id !== projectId || current.value.settings.profile_ref.record_type !== 'product'
          || current.value.settings.profile_ref.record_id !== productId)))) throw { status: 403 };
      if ([...choices.connections, ...choices.sources].some(source => (tenantId ?? current?.value.scope.tenant_id) && source.tenant_id !== (tenantId ?? current?.value.scope.tenant_id)
        || source.project_id !== projectId)) throw { status: 403 };
      const bindingPage = current ? await listSecurityBindings(productId, projectId) : { items: [] };
      if (bindingPage.items.some(binding => !matchesSecurityScope(binding.scope, current?.value.scope, productId, projectId))) throw { status: 403 };
      if (current) hadConfiguration.current = true;
      setOptions(choices);
      setConfiguration(current);
      onRead?.(current, choices);
      const manual = current?.value.settings.triggers.find(item => item.kind === 'manual');
      setManualEnabled(manual?.enabled ?? false);
      setManualCapability((manual?.capability as Capability | undefined) ?? '');
      setManualBinding(manual?.binding_id ?? '');
      setManualTriggerId(manual?.trigger_id ?? '');
      setManualSources(choices.sources.flatMap((source, index) => manual?.source_refs.some(item => JSON.stringify(item) === JSON.stringify(source)) ? [String(index)] : []));
      setPollInterval(current?.value.settings.monitoring?.poll_interval_seconds ?? 600);
      setPollGrace(current?.value.settings.monitoring?.poll_grace_seconds ?? 300);
      setStallAfter(String(current?.value.settings.monitoring?.stall_after_seconds ?? ''));
      setBindings(bindingPage.items);
      setSources(choices.sources.flatMap((source, index) => current?.value.settings.source_refs.some(item => JSON.stringify(item) === JSON.stringify(source)) ? [String(index)] : []));
      setOverrideReason('');
      setSourceSelectionTouched(false);
      setCapabilities(current?.value.settings.capabilities ?? []);
      const selectedConnection = current?.value.settings.connection_ref;
      setConnection(selectedConnection ? String(choices.connections.findIndex(item => JSON.stringify(item) === JSON.stringify(selectedConnection))) : '');
      setRegion(current?.value.settings.region ?? '');
      setVisibility(current?.value.settings.visibility ?? 'only_me');
      setEnabled(current?.value.settings.enabled ?? false);
      setMessage('');
      setConflicted(false);
      setEditedSinceRefresh(false);
    } catch (readError) {
      setOptions(null);
      setConfiguration(null);
      setBindings([]);
      onRead?.(null, null);
      setError(failure(readError));
      if (typeof readError === 'object' && readError !== null && 'status' in readError && (readError.status === 403 || readError.status === 404)) onAccessDenied?.();
    } finally {
      setBusy(false);
    }
  }, [productId, projectId, tenantId, onRead, onAccessDenied]);

  useEffect(() => {
    setEvidenceChallenge(undefined);
    setEvidenceReceipt(undefined);
    setEvidenceUncertain(false);
    void load();
  }, [load]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!options || busy || evidenceUncertain || !capabilities.length || conflicted || (needFreshEdit && !editedSinceRefresh)) return;
    const previous = configuration?.value.settings;
    const chosenConnection = connection !== '' ? options.connections[Number(connection)] : undefined;
    const chosenSources = sources.map(index => options.sources[Number(index)]).filter(item => item !== undefined);
    const changedFields = {
      ...(chosenConnection && JSON.stringify(chosenConnection) !== JSON.stringify(previous?.connection_ref) ? { connection_ref: chosenConnection } : {}),
      ...(region.trim() && region.trim() !== previous?.region ? { region: region.trim() } : {}),
      ...(sourceSelectionTouched && JSON.stringify(chosenSources) !== JSON.stringify(previous?.source_refs ?? []) ? { source_refs: chosenSources } : {}),
    };
    const selectedSources = manualSources.map(index => options.sources[Number(index)]).filter(item => item !== undefined);
    const configuredSources = 'source_refs' in changedFields ? chosenSources : previous?.source_refs ?? [];
    if (manualEnabled && (!enabled || !manualCapability || !manualBinding || !selectedSources.length
      || !selectedSources.every(item => configuredSources.some(source => JSON.stringify(source) === JSON.stringify(item))
        && item.record_type === (manualCapability === 'threat_model' ? 'document' : 'repository_commit'))
      || !bindings.some(binding => binding.binding_id === manualBinding && binding.state === 'ready'
        && binding.configuration_id === configuration?.value.configuration_id))) {
      setError('An enabled manual trigger needs an enabled configuration, ready binding, capability and matching pinned sources.');
      return;
    }
    if (Object.keys(changedFields).length && !overrideReason.trim()) {
      setError('Explain why Security uses these connection, region or source choices instead of inherited Product values.');
      return;
    }
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const overrides = (previous?.overrides ?? []).filter(item => !(item.field in changedFields));
      for (const [field, value] of Object.entries(changedFields)) overrides.push({ field, reason: overrideReason.trim(), value });
      const existingManual = previous?.triggers.find(item => item.kind === 'manual');
      const triggerId = existingManual?.trigger_id ?? (manualTriggerId || crypto.randomUUID());
      const triggers = (previous?.triggers ?? []).filter(item => item.trigger_id !== existingManual?.trigger_id);
      if (manualEnabled) triggers.push({ trigger_id: triggerId, kind: 'manual', enabled: true, capability: manualCapability,
        binding_id: manualBinding, source_refs: selectedSources, debounce_seconds: 0 });
      else if (existingManual) triggers.push({ ...existingManual, enabled: false });
      const saved = await saveSecurityConfiguration(productId, projectId, {
        capabilities, enabled, visibility,
        exclusions: previous?.exclusions ?? [],
        overrides,
        triggers,
        monitoring: { poll_interval_seconds: pollInterval, poll_grace_seconds: pollGrace,
          ...(stallAfter.trim() ? { stall_after_seconds: Number(stallAfter) } : {}) },
        ...('source_refs' in changedFields ? { source_refs: chosenSources } : {}),
        ...(chosenConnection ? { connection_ref: chosenConnection } : {}),
        ...(region.trim() ? { region: region.trim() } : {}),

      }, configuration?.etag, evidenceReceipt, evidenceChallenge);
      if (!matchesSecurityScope(saved.value.scope, configuration?.value.scope ?? saved.value.scope, productId, projectId)
        || (tenantId && saved.value.scope.tenant_id !== tenantId)) throw { status: 403 };
      hadConfiguration.current = true;
      setConfiguration(saved);
      setEvidenceChallenge(undefined);
      setEvidenceReceipt(undefined);
      setManualTriggerId(manualEnabled ? triggerId : '');
      onRead?.(saved, options);
      setOverrideReason('');
      setSourceSelectionTouched(false);
      setNeedFreshEdit(false);
      setEditedSinceRefresh(false);
      setMessage(`Security configuration saved at revision ${saved.value.revision}. No provider setup or assessment was started.`);
    } catch (saveError) {
      if (typeof saveError === 'object' && saveError !== null && 'status' in saveError && saveError.status === 412) {
        setConflicted(true);
        setNeedFreshEdit(true);
        setEditedSinceRefresh(false);
        onRead?.(null, null);
      }
      if (evidenceChallenge) {
        setEvidenceUncertain(true);
        setError('The acceptance save may have completed. Read request status and use Reconcile original save before continuing. Do not save again.');
      } else setError(failure(saveError));
      if (typeof saveError === 'object' && saveError !== null && 'status' in saveError && (saveError.status === 403 || saveError.status === 404)) onAccessDenied?.();
    } finally {
      setBusy(false);
    }
  }

  return <section aria-label="Security configuration" className="blueprint-card product-card space-y-4">
    <SecurityEvidencePanel productId={productId} projectId={projectId} tenantId={tenantId}
      onReconciled={() => { setEvidenceUncertain(false); void load(); }} onChallenge={challenge => {
      setEvidenceChallenge(challenge?.id); setEvidenceReceipt(challenge?.receipt);
      if (challenge?.id && challenge.id !== evidenceChallenge) setEvidenceUncertain(false);
      if (challenge) { setRegion(challenge.region); setOverrideReason(challenge.reason); setEditedSinceRefresh(true); }
    }} />
    <h3>Security configuration</h3>
    <p>Profile details and authorized sources are reused. Saving configuration does not set up a provider or start a scan.</p>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {needFreshEdit && !conflicted && !editedSinceRefresh && <p role="status">Latest configuration loaded. Review it and make a new edit before saving; the stale changes were not replayed.</p>}
    <button type="button" className="product-text-button" onClick={() => void load()} disabled={busy}>Refresh Security configuration</button>
    {busy && !options && <p role="status">Loading Security choices…</p>}
    {options && <>
      {options.unavailable_reasons.length > 0 && <p role="status">Unavailable choices: {options.unavailable_reasons.join(', ').replace(/_/g, ' ')}</p>}
      {configuration ? <dl>
        <div><dt>Configuration revision</dt><dd>{configuration.value.revision}</dd></div>
        <div><dt>Configured state</dt><dd>{configuration.value.state}</dd></div>
        <div><dt>Profile handoff</dt><dd>{configuration.value.handoff_state}</dd></div>
        <div><dt>Inherited from Product</dt><dd>{configuration.value.inherited_fields.join(', ') || 'None'}</dd></div>
        <div><dt>Source revisions</dt><dd>{configuration.value.settings.source_refs.map(ref => ref.record_revision).join(', ') || 'No authorized sources selected'}</dd></div>
        <div><dt>Missing requirements</dt><dd>{configuration.value.gaps.join(', ') || 'None'}</dd></div>
      </dl> : <p>No Security configuration is saved yet. Select a capability to begin.</p>}
      <form onSubmit={event => void save(event)} onChangeCapture={event => {
        if (!(event.target instanceof HTMLInputElement && event.target.name === 'override-reason')) setEditedSinceRefresh(true);
      }} className="space-y-4">
        <fieldset><legend>Security capabilities</legend>
          {options.capabilities.map(capability => <label className="block" key={capability}>
            <input type="checkbox" checked={capabilities.includes(capability)} onChange={event => setCapabilities(current => event.target.checked ? [...current, capability] : current.filter(item => item !== capability))} /> {capability.replace(/_/g, ' ')}
          </label>)}
          {!options.capabilities.length && <p>No Security capabilities are selected in this Product profile.</p>}
        </fieldset>
        <fieldset><legend>Source revisions for Security</legend>
          {options.sources.map((source, index) => <label className="block" key={`${source.source_connection_id}:${source.record_id}:${source.record_revision}`}>
            <input type="checkbox" checked={sources.includes(String(index))} onChange={event => { setSourceSelectionTouched(true); setSources(current => event.target.checked ? [...current, String(index)] : current.filter(item => item !== String(index))); }} /> {source.record_type} {source.record_id} (revision {source.record_revision})
          </label>)}
          {!options.sources.length && <p>No authorized source revisions are available.</p>}
        </fieldset>
        <label className="block">AWS connection
          <select className="mt-1 block rounded border p-2" value={connection} onChange={event => setConnection(event.target.value)}>
            <option value="">Select an authorized connection</option>
            {options.connections.map((item, index) => <option key={`${item.record_id}:${item.record_revision}`} value={index}>{item.record_id} (revision {item.record_revision})</option>)}
          </select>
        </label>
        <label className="block">AWS region
          {options.regions.length ? <select className="mt-1 block rounded border p-2" value={region} onChange={event => setRegion(event.target.value)}>
            <option value="">Select a region</option>{options.regions.map(item => <option key={item} value={item}>{item}</option>)}
          </select> : <input className="mt-1 block rounded border p-2" value={region} onChange={event => setRegion(event.target.value)} placeholder="Enter a region explicitly" />}
        </label>
        <label className="block">Visibility <select value={visibility} onChange={event => setVisibility(event.target.value as typeof visibility)}>
          <option value="only_me">Only me</option><option value="product_team">Product team</option>
        </select></label>
        <label className="block">Reason for explicit Security choices <input name="override-reason" className="mt-1 block rounded border p-2" value={overrideReason} onChange={event => setOverrideReason(event.target.value)} placeholder="Why these choices differ from the Product profile" /></label>
        <label className="block"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} /> Enable configuration</label>
        <fieldset className="space-y-2"><legend>Assessment monitoring policy</legend>
          <label className="block">Poll interval (seconds) <input type="number" min={60} max={900} value={pollInterval} onChange={event => setPollInterval(Number(event.target.value))} /></label>
          <label className="block">Poll grace (seconds) <input type="number" min={60} max={900} value={pollGrace} onChange={event => setPollGrace(Number(event.target.value))} /></label>
          <label className="block">Suspected stall after (seconds, optional) <input type="number" min={Math.max(600, 2 * pollInterval)} max={86400} value={stallAfter} onChange={event => setStallAfter(event.target.value)} /></label>
          <p>A suspected stall is advisory and never starts another assessment.</p>
        </fieldset>
        <fieldset className="space-y-2"><legend>Manual assessment trigger</legend>
          <label className="block"><input type="checkbox" checked={manualEnabled} onChange={event => setManualEnabled(event.target.checked)} /> Allow manual assessments</label>
          <label className="block">Trigger capability <select value={manualCapability} onChange={event => { setManualCapability(event.target.value as Capability); setManualSources([]); }}>
            <option value="">Select capability</option>{capabilities.map(item => <option key={item} value={item}>{item.replace(/_/g, ' ')}</option>)}
          </select></label>
          <label className="block">Trigger binding <select value={manualBinding} onChange={event => setManualBinding(event.target.value)}>
            <option value="">Select a ready binding</option>{bindings.filter(item => item.state === 'ready' && item.configuration_id === configuration?.value.configuration_id).map(item =>
              <option key={item.binding_id} value={item.binding_id}>{item.binding_id}</option>)}
          </select></label>
          <fieldset><legend>Trigger source revisions</legend>
            {options.sources.map((item, index) => ({ item, index })).filter(({ item }) =>
              item.record_type === (manualCapability === 'threat_model' ? 'document' : 'repository_commit')
              && (configuration?.value.settings.source_refs ?? []).some(source => JSON.stringify(source) === JSON.stringify(item)))
              .map(({ item, index }) => <label className="block" key={`${item.record_id}:${item.record_revision}`}>
                <input type="checkbox" checked={manualSources.includes(String(index))} onChange={event => setManualSources(current => event.target.checked ? [...current, String(index)] : current.filter(source => source !== String(index)))} /> {item.record_id} (revision {item.record_revision})
              </label>)}
          </fieldset>
        </fieldset>
        <button className="product-primary" type="submit" disabled={busy || evidenceUncertain || !capabilities.length || conflicted || (needFreshEdit && !editedSinceRefresh)}>Save Security configuration</button>
      </form>
    </>}
  </section>;
}
