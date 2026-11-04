import type { DevOpsConfiguration } from '@/services/l5Services';
import { DevOpsBadge, workloadName } from './DevOpsPresentation';
import { ServiceDisclosure } from './L5ServiceJourney';

export default function DevOpsSavedSetup({ configuration, productId, projectId }: {
  configuration: DevOpsConfiguration; productId: string; projectId: string;
}) {
  const { settings, inherited_fields: inherited, gaps } = configuration;
  const origin = (field: string) => settings.overrides.some(item => item.field === field) ? 'Service override'
    : inherited.includes(field) ? 'From Product profile' : 'Added for DevOps';
  const environmentResources = settings.devops.accounts.flatMap(account => {
    const environments = (account as { environments?: { resource_refs?: { record_id: string }[] }[] }).environments ?? [];
    return environments.flatMap(environment => environment.resource_refs ?? []);
  });
  const triggerResources = (settings.devops.trigger_policies as { kind?: string; enabled?: boolean; capability?: string; resource_refs?: { record_id: string }[] }[])
    .filter(trigger => trigger.kind === 'manual' && trigger.enabled && trigger.capability === 'investigation')
    .flatMap(trigger => trigger.resource_refs ?? []);
  const resources = [...new Map([...triggerResources, ...environmentResources].map(ref => [ref.record_id, ref])).values()];
  const rows = [
    { label: 'Environment', value: settings.source_refs.map(ref => ref.record_id).join(', ') || 'Choose an environment', source: origin('source_refs') },
    { label: 'Region', value: settings.devops.region || 'Choose a region', source: origin('region') },
    { label: 'Workload', value: resources.map(ref => workloadName(ref.record_id)).join(', ') || 'Select a workload and its logs', source: resources.length ? 'Added for DevOps' : 'Needs your input' },
  ];
  return <section className="devops-panel" aria-label="DevOps setup overview">
    <div className="devops-panel-heading"><div><h3>Saved setup</h3><p>The environment and workload this agent will investigate.</p></div>
      <DevOpsBadge value={settings.enabled ? 'configured' : 'setup required'} /></div>
    <dl className="devops-saved-settings">{rows.map(row => <div key={row.label}>
      <dt>{row.label}</dt><dd>{row.value}<small>{row.source}</small></dd>
    </div>)}</dl>
    <p className="devops-next-step">{settings.enabled
      ? <>Next: open <a href="#l5-devops-runs">Runs &amp; schedules</a> to check access and start an investigation. Saved setup does not confirm current run permission.</>
      : <>Next: {gaps.includes('investigation.needs_space') ? 'connect a DevOps space in Provider connection below.' : 'review access and verify the workload below to enable investigations.'}</>}</p>
    <ServiceDisclosure title="Saved references and profile details" hint="Sources, overrides and configuration status">
      <p>Configuration revision {configuration.revision} · Product profile revision {settings.profile_ref.record_revision}.</p>
      <a href={`/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}`}>View Product profile</a>
      <p>Inherited from Profile: {inherited.join(', ') || 'none'}</p>
      <p>{'purpose' in settings && typeof settings.purpose === 'string' ? settings.purpose : 'No purpose saved.'}</p>
      <p>Data classification: {settings.classification || 'Not provided'}</p>
      <p>Configuration: {configuration.state}; handoff: {configuration.handoff_state}.</p>
      <p>Missing inputs: {gaps.join(', ') || 'none reported; check current run readiness before starting.'}</p>
      {settings.overrides.length > 0 && <ul>{settings.overrides.map((override, index) => <li key={index}>
        {override.field.replace(/_/g, ' ')} override: {override.reason}
      </li>)}</ul>}
      <dl className="devops-technical"><dt>Connection</dt><dd>{settings.devops.hosting_connection_ref.record_id}</dd>
        <dt>Saved source revisions</dt><dd>{settings.source_refs.map(ref => <p key={`${ref.record_type}:${ref.record_id}`}>
          {ref.record_id} · revision {ref.record_revision}</p>)}</dd></dl>
      <p className="product-muted">Product profile changes need review before they are applied to this saved setup.</p>
    </ServiceDisclosure>
  </section>;
}
