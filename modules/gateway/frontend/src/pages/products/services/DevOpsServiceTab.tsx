import { DevOpsBadge } from './DevOpsPresentation';
import L5OwnerConsent from './L5OwnerConsent';
import DevOpsActivationSetup from './DevOpsActivationSetup';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { getDevOpsConfiguration, getDevOpsOptions, matchesSecurityScope, saveDevOpsConfiguration, type DevOpsCapability, type DevOpsConfiguration, type DevOpsOptions, type DevOpsSettings, type Versioned } from '@/services/l5Services';
import type { RecordReference } from '@/services/products';
import DevOpsOperations, { type DevOpsOperationSections } from './DevOpsOperations';
import { CapabilitySummary, ProfileSetupSummary, ScheduleAvailability, ServiceJourney, ServiceSection, ServiceDisclosure } from './L5ServiceJourney';

interface Props { productId: string; projectId: string; tenantId: string }
const label = (reference: RecordReference) => `${reference.record_type} ${reference.record_id} (revision ${reference.record_revision})`;
const scoped = (reference: RecordReference, tenantId: string, projectId: string) => reference.tenant_id === tenantId && reference.project_id === projectId;
const denied = (error: unknown) => typeof error === 'object' && error !== null && 'status' in error && (error.status === 403 || error.status === 404);

export default function DevOpsServiceTab(props: Props) {
  return <DevOpsConfigurationView key={`${props.tenantId}:${props.productId}:${props.projectId}`} {...props} />;
}

function DevOpsConfigurationView({ productId, projectId, tenantId }: Props) {
  const [options, setOptions] = useState<DevOpsOptions | null>(null);
  const [configuration, setConfiguration] = useState<Versioned<DevOpsConfiguration> | null>(null);
  const [capabilities, setCapabilities] = useState<DevOpsCapability[]>([]);
  const [hosting, setHosting] = useState('');
  const [accessPolicy, setAccessPolicy] = useState('{}');
  const [region, setRegion] = useState('');
  const [spaceMode, setSpaceMode] = useState<'create' | 'adopt'>('create');
  const [existingSpace, setExistingSpace] = useState('');
  const [sources, setSources] = useState<string[]>([]);
  const [sourcesTouched, setSourcesTouched] = useState(false);
  const [accounts, setAccounts] = useState('[]');
  const [integrations, setIntegrations] = useState('[]');
  const [reason, setReason] = useState('');
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [stale, setStale] = useState(false);
  const [revoked, setRevoked] = useState(false);
  const generation = useRef(0);
  const hadConfiguration = useRef(false);
  const onAccessDenied = useCallback(() => { setRevoked(true); setConfiguration(null); setOptions(null); }, []);

  const load = useCallback(async () => {
    const request = ++generation.current;
    setLoading(true);
    setError('');
    try {
      const choices = await getDevOpsOptions(productId, projectId);
      let current: Versioned<DevOpsConfiguration> | null = null;
      try {
        current = await getDevOpsConfiguration(productId, projectId);
      } catch (readError) {
        if (!(denied(readError) && typeof readError === 'object' && readError !== null && 'status' in readError
          && readError.status === 404 && !hadConfiguration.current)) throw readError;
      }
      if (request !== generation.current) return;
      if ([...choices.connections, ...choices.sources].some(ref => !scoped(ref, tenantId, projectId))
        || (current && (!matchesSecurityScope(current.value.scope, current.value.scope, productId, projectId)
          || current.value.scope.tenant_id !== tenantId || current.value.settings.service_id !== 'devops'
          || !scoped(current.value.settings.profile_ref, tenantId, projectId)
          || current.value.settings.profile_ref.record_type !== 'product'
          || current.value.settings.profile_ref.record_id !== productId))) throw { status: 403 };
      hadConfiguration.current ||= Boolean(current);
      setOptions(choices);
      setConfiguration(current);
      setCapabilities(current?.value.settings.capabilities ?? []);
      const saved = current?.value.settings.devops;
      setHosting(String(choices.connections.findIndex(ref => JSON.stringify(ref) === JSON.stringify(saved?.hosting_connection_ref))));
      setAccessPolicy(JSON.stringify(saved?.access_policy_ref ?? {}, null, 2));
      setRegion(saved?.region ?? '');
      setSpaceMode(saved?.space_mode ?? 'create');
      setExistingSpace(saved?.existing_space_id ?? '');
      setSources(choices.sources.flatMap((ref, index) => current?.value.settings.source_refs.some(source => JSON.stringify(source) === JSON.stringify(ref)) ? [String(index)] : []));
      setSourcesTouched(false);
      setAccounts(JSON.stringify(saved?.accounts ?? [], null, 2));
      setIntegrations(JSON.stringify(saved?.integrations ?? [], null, 2));
      setReason('');
      setStale(false);
      setRevoked(false);
    } catch (readError) {
      if (request !== generation.current) return;
      setConfiguration(null);
      setOptions(null);
      if (denied(readError)) setRevoked(true);
      setError(denied(readError) ? 'DevOps access is unavailable for this project.' : 'DevOps configuration could not be loaded. Retry to recover.');
    } finally {
      if (request === generation.current) setLoading(false);
    }
  }, [productId, projectId, tenantId]);

  useEffect(() => {
    void load();
    return () => { generation.current += 1; };
  }, [load]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!options || saving || loading || revoked || stale) return;
    const host = options.connections[Number(hosting)];
    let policy: RecordReference | undefined;
    try {
      policy = accessPolicy.trim() && accessPolicy.trim() !== '{}' ? JSON.parse(accessPolicy) as RecordReference : undefined;
      if (policy && ( !scoped(policy, tenantId, projectId) || !['record_type', 'record_id', 'record_revision', 'source_connection_id'].every(field =>
        typeof policy![field as keyof RecordReference] === 'string' && policy![field as keyof RecordReference]))) throw new Error();
    } catch {
      setError('Choose a revisioned access policy reference from this project.'); return;
    }
    if (!host || configuration?.value.settings.enabled && !policy || !region.trim() || !capabilities.length || (spaceMode === 'adopt' && !existingSpace.trim())) {
      setError('Choose capabilities, hosting connection, access policy, Region and space before saving.'); return;
    }
    const selectedSources = options.sources.filter((_, index) => sources.includes(String(index)));
    const overrides: DevOpsSettings['overrides'] = configuration?.value.settings.overrides.filter(item =>
      (item.field !== 'source_refs' || !sourcesTouched) && (item.field !== 'region' || region === configuration.value.settings.region)
    ) ?? [];
    if (sourcesTouched) overrides.push({ field: 'source_refs', value: selectedSources, reason: reason.trim() });
    if (region !== configuration?.value.settings.region && region) overrides.push({ field: 'region', value: region.trim(), reason: reason.trim() });
    if (overrides.length && !reason.trim()) { setError('Explain the explicit Region or environment override before saving.'); return; }
    let selectedAccounts: unknown[];
    let selectedIntegrations: unknown[];
    try {
      selectedAccounts = JSON.parse(accounts) as unknown[];
      selectedIntegrations = JSON.parse(integrations) as unknown[];
      if (!Array.isArray(selectedAccounts) || !Array.isArray(selectedIntegrations)) throw new Error();
    } catch {
      setError('Accounts and integrations must each be JSON arrays of explicit, scoped selections.'); return;
    }
    const devops: DevOpsSettings['devops'] = {
      ...(configuration?.value.settings.devops ?? {}), hosting_connection_ref: host, ...(policy ? { access_policy_ref: policy } : {}),
      region: region.trim(), space_mode: spaceMode, ...(spaceMode === 'adopt' ? { existing_space_id: existingSpace.trim() } : { existing_space_id: undefined }),
      accounts: selectedAccounts, integrations: selectedIntegrations, authentication_mode: 'scoped_iam_federation',
      permitted_native_actions: configuration?.value.settings.devops.permitted_native_actions ?? [],
      knowledge_policy: configuration?.value.settings.devops.knowledge_policy ?? { source_refs: [], visibility: 'only_me', publish_results: false, refresh: 'manual' },
      trigger_policies: configuration?.value.settings.devops.trigger_policies ?? [], prevention_enabled: configuration?.value.settings.devops.prevention_enabled ?? false,
      retention_days: configuration?.value.settings.devops.retention_days ?? 30,
      browser_launch_policy: configuration?.value.settings.devops.browser_launch_policy ?? 'disabled',
    };
    if (spaceMode === 'create') delete devops.existing_space_id;
    const choices: Partial<DevOpsSettings> = {
      service_id: 'devops', capabilities, enabled: configuration?.value.settings.enabled ?? false, triggers: configuration?.value.settings.triggers ?? [], devops,
      ...(sourcesTouched ? { source_refs: selectedSources } : {}), ...(region ? { region: region.trim() } : {}), overrides,
    };
    const request = generation.current;
    setSaving(true); setError(''); setMessage('');
    try {
      const saved = await saveDevOpsConfiguration(productId, projectId, choices, configuration?.etag);
      if (request !== generation.current) return;
      if (!matchesSecurityScope(saved.value.scope, saved.value.scope, productId, projectId) || saved.value.scope.tenant_id !== tenantId) throw { status: 403 };
      setConfiguration(saved);
      hadConfiguration.current = true;
      setSourcesTouched(false);
      setMessage('DevOps configuration saved. No provider setup or paid work was started; check binding readiness separately.');
    } catch (saveError) {
      if (request !== generation.current) return;
      if (denied(saveError)) { setRevoked(true); setOptions(null); setConfiguration(null); setError('DevOps access is unavailable. Recheck access before continuing.'); }
      else if (typeof saveError === 'object' && saveError !== null && 'status' in saveError && saveError.status === 412) {
        setStale(true); setError('DevOps configuration changed elsewhere. Your edits remain visible; refresh and review before saving again.');
      } else { setStale(true); setError('DevOps save could not be confirmed. Your edits remain visible; refresh and review the current revision before making another request.'); }
    } finally { if (request === generation.current) setSaving(false); }
  }

  const journey = (operations?: DevOpsOperationSections) => <ServiceJourney service="devops">
    {loading && <p role="status">Loading DevOps configuration…</p>}
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {operations?.status}
    {stale && <p>Refresh to review the current revision; stale edits will not be submitted automatically.</p>}
    <form onSubmit={event => void save(event)} className="space-y-4">
      <ServiceSection service="devops" step="setup" description="Review what came from the Product profile, then add the service settings below.">

        <button type="button" onClick={() => { if (!stale || window.confirm("Refreshing discards local DevOps edits. Review the current revision before saving again.")) void load(); }} disabled={loading || saving}>Refresh DevOps configuration</button>
        {configuration && <>
          <section className="devops-panel" aria-label="DevOps setup overview">
            <div className="devops-panel-heading"><div><h3>Investigate your application</h3><p>Connect the saved environment, choose a workload, then ask the agent a question.</p></div><DevOpsBadge value={configuration.value.settings.enabled ? 'enabled' : 'setup required'} /></div>
            <dl className="devops-summary"><div><dt>Region</dt><dd>{configuration.value.settings.devops.region || 'Choose a region'}</dd></div>
              <div><dt>Environment</dt><dd>{configuration.value.settings.source_refs.length ? `${configuration.value.settings.source_refs.length} saved environment${configuration.value.settings.source_refs.length === 1 ? '' : 's'}` : 'Choose an environment'}</dd></div>
              <div><dt>Investigation</dt><dd>{configuration.value.settings.enabled ? 'Manual runs enabled' : 'Finish workload setup'}</dd></div></dl>
          </section>
          <ProfileSetupSummary configuration={configuration.value} productId={productId} projectId={projectId} />
          <ServiceDisclosure title="Configuration status" hint="Saved state, overrides and setup diagnostics">
          <p>Configuration: {configuration.value.state}; handoff: {configuration.value.handoff_state}. Binding checks determine actual readiness.</p>
          <p>Inherited from Profile: {configuration.value.inherited_fields.join(', ') || 'none'}</p>
          <p>Explicit overrides: {configuration.value.settings.overrides.map(item => `${item.field}: ${item.reason}`).join('; ') || 'none'}</p>
          <p>Missing inputs: {configuration.value.gaps.join(', ') || 'none reported; native readiness still requires binding readback'}</p>
          </ServiceDisclosure>
        </>}
        {options && !revoked && <>
          <ServiceDisclosure title="Edit DevOps setup" hint="Hosting, region, space and access policy" open={!configuration || Boolean(error)}>
          <h3>Connection and environment</h3>
          <p className="product-muted">Select the hosting and space for DevOps. The saved Product environments are reused unless you change them below.</p>
          <div className="devops-form-grid"><label className="block">Hosting AWS connection <select value={hosting} onChange={event => setHosting(event.target.value)}><option value="-1">Choose connection</option>{options.connections.map((ref, index) => <option key={index} value={index}>{label(ref)}</option>)}</select></label>
          <label className="block">AWS Region <input value={region} onChange={event => setRegion(event.target.value)} placeholder="Select a project Region" list="devops-regions" /></label>
          <datalist id="devops-regions">{options.regions.map(value => <option key={value} value={value} />)}</datalist></div>
          <label className="block">Space mode <select value={spaceMode} onChange={event => setSpaceMode(event.target.value as 'create' | 'adopt')}><option value="create">Create a scoped space later</option><option value="adopt">Adopt an existing scoped space</option></select></label>
          {spaceMode === 'adopt' && <label className="block">Existing space ID <input value={existingSpace} onChange={event => setExistingSpace(event.target.value)} /></label>}
          <ServiceDisclosure title="Change Product environments" hint="Overrides the saved environment selection">
          <fieldset><legend>Selected project environments</legend>{options.sources.map((ref, index) => <label key={index} className="block"><input type="checkbox" checked={sources.includes(String(index))} onChange={event => { setSourcesTouched(true); setSources(current => event.target.checked ? [...current, String(index)] : current.filter(item => item !== String(index))); }} /> {label(ref)}</label>)}</fieldset>
          </ServiceDisclosure>
          <label className="block">Reason for explicit Region or environment override <input value={reason} onChange={event => setReason(event.target.value)} /></label>
          <details>
            <summary>Advanced account and access settings</summary>
            <p>Workload verification provides the access policy before activation. You can save a disabled connection draft first. Inspect or edit exact references here when needed.</p>
            <label className="block">Project access policy reference (revisioned JSON) <textarea value={accessPolicy} onChange={event => setAccessPolicy(event.target.value)} /></label>
            <label className="block">Accounts and workload references (JSON array) <textarea value={accounts} onChange={event => setAccounts(event.target.value)} /></label>
          </details>
          <p>Save setup and the selections in Capabilities together before reviewing owner consent or requesting provider setup.</p>
          <button className="product-primary" type="submit" disabled={loading || saving || stale || !capabilities.length}>Save DevOps configuration</button>
          </ServiceDisclosure>
        </>}
        <L5OwnerConsent service="devops" productId={productId} projectId={projectId} configuration={configuration?.value ?? null} disabled={loading || saving || stale || revoked} />
        <ServiceDisclosure title="Provider connection" hint="Create or connect a DevOps space">{operations?.setup}</ServiceDisclosure>
        <ServiceDisclosure title="Investigation resources and limits" hint="Select a workload and its logs, then enable manual runs">
        {configuration && <DevOpsActivationSetup productId={productId} projectId={projectId} configuration={configuration}
          disabled={loading || saving || stale || revoked} onActivated={(current, confirmedRevision) => {
            setConfiguration(current); setStale(true);
            setMessage(confirmedRevision && confirmedRevision !== current.value.revision
              ? `The original activation is confirmed in revision ${confirmedRevision}. Current revision ${current.value.revision} contains later edits. Your local setup edits remain visible; refresh and review the current settings before running Investigation.`
              : 'Investigation activation is saved. Your local setup edits remain visible; refresh and review the saved resources before editing this new revision. Review owner execution consent before starting a run.');
          }} />}
        </ServiceDisclosure>
      </ServiceSection>
      <ServiceSection service="devops" step="capabilities" description="Choose the work this service should support, then review its current readiness.">
        {options && !revoked ? <>
          <CapabilitySummary service="devops" capabilities={options.capabilities} selected={capabilities} />
          <p>Available capabilities are scoped to this project; unsupported integrations remain visible in binding readiness.</p>
          <p>Unavailable choices: {options.unavailable_reasons.join(', ') || 'none reported'}</p>
          <fieldset><legend>DevOps capabilities</legend>{options.capabilities.map(capability => <label key={capability} className="block"><input type="checkbox" checked={capabilities.includes(capability)} disabled={capability !== 'investigation'} onChange={event => setCapabilities(current => event.target.checked ? [...current, capability] : current.filter(item => item !== capability))} /> {capability}{capability !== 'investigation' ? ' — Not available yet' : ''}</label>)}</fieldset>
          {capabilities.some(capability => capability !== 'investigation') && <button type="button" disabled={loading || saving} onClick={() => setCapabilities(current => current.filter(capability => capability === 'investigation'))}>Remove unavailable selections from draft</button>}
          <details>
            <summary>Advanced capability settings</summary>
            <p>Supported integrations are GitHub repositories and CloudWatch telemetry. Keep selections explicit and scoped to this project; each requires current provider readback.</p>
            <label className="block">Integration choices (JSON array) <textarea value={integrations} onChange={event => setIntegrations(event.target.value)} /></label>
          </details>
          <p>Save these selections with Save DevOps configuration in Setup.</p>
        </> : <p>Load an accessible project configuration to review available capabilities.</p>}
        {operations?.capabilities}
      </ServiceSection>
    </form>
    <ServiceSection service="devops" step="runs" description="Ask a question about the saved workload and follow the investigation.">
      {operations?.runs ?? <p>Save the DevOps configuration and check a provider binding before starting work.</p>}
      <ScheduleAvailability service="devops" />
    </ServiceSection>
    <ServiceSection service="devops" step="results" description="Read the investigation summary, evidence and recommended next steps.">
      {operations?.results ?? <p>Results and evidence will appear here when an accessible configuration has observed work.</p>}
    </ServiceSection>
  </ServiceJourney>;

  return <section aria-label="DevOps configuration" className="devops-workspace space-y-4">
    <span className="sr-only">Product {productId} · Project {projectId}.</span>
    {configuration && !revoked
      ? <DevOpsOperations productId={productId} projectId={projectId} configuration={configuration} onAccessDenied={onAccessDenied}>{journey}</DevOpsOperations>
      : journey()}
  </section>;
}
