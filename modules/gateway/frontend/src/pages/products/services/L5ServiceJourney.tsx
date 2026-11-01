import type { ReactNode } from 'react';
import './l5ServiceJourney.css';

export type L5Service = 'security' | 'devops' | 'finops' | 'transform' | 'well_architected';
export type ServiceStep = 'setup' | 'capabilities' | 'runs' | 'results';
const names: Record<L5Service, string> = { security: 'Security', devops: 'DevOps', finops: 'FinOps', transform: 'Transform', well_architected: 'Well-Architected' };
const steps: { id: ServiceStep; title: string; description: string }[] = [
  { id: 'setup', title: 'Setup', description: 'Review the Product information used by this service, then complete its connections and settings.' },
  { id: 'capabilities', title: 'Capabilities', description: 'Choose what the agent can do with this setup. Availability and run readiness are checked separately.' },
  { id: 'runs', title: 'Runs & schedules', description: 'Start work with the saved setup and follow its progress. Scheduled work uses the same setup and authorization checks.' },
  { id: 'results', title: 'Results', description: 'Review outputs and retained evidence from previous runs.' },
];

export function ServiceJourney({ service, children }: { service: L5Service; children: ReactNode }) {
  return <div className="l5-service-journey">
    <nav aria-label={`${names[service]} service sections`} className="l5-journey-nav">
      {steps.map((step, index) => <a key={step.id} href={`#l5-${service}-${step.id}`}><span aria-hidden="true">{index + 1}</span>{step.title}</a>)}
    </nav>
    {children}
  </div>;
}

export function ServiceSection({ service, step, description, children }: { service: L5Service; step: ServiceStep; description?: string; children: ReactNode }) {
  const definition = steps.find(item => item.id === step)!;
  const id = `l5-${service}-${step}`;
  return <section id={id} aria-labelledby={`${id}-title`} className="l5-service-section blueprint-card product-card">
    <header><h2 id={`${id}-title`}>{definition.title}</h2><p className="product-muted">{description ?? definition.description}</p></header>
    {children}
  </section>;
}

type Reference = { record_id?: string; record_revision?: string; record_type?: string };
interface SetupConfiguration {
  revision?: number;
  inherited_fields?: string[];
  settings: {
    purpose?: unknown; classification?: unknown; profile_ref?: unknown; source_refs?: unknown;
    region?: unknown; connection_ref?: unknown; overrides?: unknown;
    [key: string]: unknown;
  } | object;
}
const object = (value: unknown): Record<string, unknown> => value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const textValue = (value: unknown) => typeof value === 'string' && value.trim() ? value : 'Not provided';
const referenceLabel = (value: unknown) => {
  const ref = object(value) as Reference;
  return ref.record_id ? `${ref.record_id}${ref.record_revision ? ` · revision ${ref.record_revision}` : ''}` : 'Not selected';
};

/** Render only the saved, scope-checked service configuration. Never fetch a broader profile here. */
export function ProfileSetupSummary({ configuration, productId, projectId }: { configuration?: SetupConfiguration | null; productId: string; projectId: string }) {
  if (!configuration) return <p>Save a service setup to see the Product information and source revisions it uses.</p>;
  const settings = object(configuration.settings);
  const profile = object(settings.profile_ref);
  const inherited = configuration.inherited_fields ?? [];
  const overrides = Array.isArray(settings.overrides) ? settings.overrides.map(object) : [];
  const sources = Array.isArray(settings.source_refs) ? settings.source_refs : [];
  const detail = object(settings.devops ?? settings.transform);
  const rows: { field: string; label: string; value: ReactNode }[] = [
    { field: 'purpose', label: 'Purpose', value: textValue(settings.purpose) },
    { field: 'classification', label: 'Data classification', value: textValue(settings.classification) },
    { field: 'source_refs', label: 'Sources', value: sources.length ? <ul>{sources.map((ref, index) => <li key={index}>{referenceLabel(ref)}</li>)}</ul> : 'No sources selected' },
    { field: 'connection_ref', label: 'Connection', value: referenceLabel(settings.connection_ref ?? detail.hosting_connection_ref ?? detail.connection_ref) },
    { field: 'region', label: 'Region', value: textValue(settings.region ?? detail.region) },
  ];
  return <div className="l5-profile-summary">
    <h3>Saved setup and Product information</h3>
    <p>Configuration revision {configuration.revision ?? 'not reported'} · Product profile revision {typeof profile.record_revision === 'string' ? profile.record_revision : 'not reported'}.</p>
    <a href={`/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}`}>View Product profile</a>
    <div className="l5-table-scroll"><table><caption className="sr-only">Values used by the saved service setup and where they came from</caption>
      <thead><tr><th scope="col">Setting</th><th scope="col">Saved value</th><th scope="col">Source</th></tr></thead>
      <tbody>{rows.map(row => {
        const override = overrides.find(item => item.field === row.field);
        return <tr key={row.field}><th scope="row">{row.label}</th><td>{row.value}</td><td>{override
          ? <>Service override{typeof override.reason === 'string' && override.reason ? `: ${override.reason}` : ''}</>
          : inherited.includes(row.field) ? 'Product profile' : 'Service setup'}</td></tr>;
      })}</tbody>
    </table></div>
    <p className="product-muted">This is the saved configuration, including pinned source revisions. Edits to the Product profile are not automatically applied here.</p>
  </div>;
}

interface Capability { id: string; title: string; description: string; requirements: string; unavailable?: boolean }
// This catalog describes implemented contracts, not deployment readiness. Backend options
// decide Product eligibility; existing admission and binding checks still decide execution.
const catalog: Record<L5Service, Capability[]> = {
  security: [
    { id: 'threat_model', title: 'Threat modeling', description: 'Identify threats, assumptions and mitigations from architecture documents.', requirements: 'Pinned documents, registered source storage, a selected threat model and current execution authorization.' },
    { id: 'code_review', title: 'Code scanning', description: 'Review a repository revision and return findings with severity and code locations.', requirements: 'A pinned repository commit, registered source storage and current execution authorization.' },
    { id: 'pentesting', title: 'Pen testing', description: 'Active testing of a deployed application.', requirements: 'This capability has no supported execution path in ADP yet.', unavailable: true },
  ],
  devops: [
    { id: 'investigation', title: 'Investigation', description: 'Investigate a selected environment using its permitted resources and operational context.', requirements: 'A verified DevOps space, environment, bounded investigation goal and execution authorization.' },
    { id: 'release_readiness', title: 'Release readiness', description: 'Assess the operational readiness of a proposed release.', requirements: 'Release evaluation is implemented, but ADP cannot activate a release-readiness configuration yet.', unavailable: true },
    { id: 'release_verification', title: 'Release verification', description: 'Verify a release against a qualified test profile.', requirements: 'The native verification executor and test-profile reader are not installed in the runtime yet.', unavailable: true },
    { id: 'prevention', title: 'Prevention', description: 'Manage a native prevention goal for a verified DevOps space.', requirements: 'Native goal controls exist, but ADP cannot activate a new prevention configuration yet.', unavailable: true },
  ],
  finops: [
    { id: 'cost_inquiry', title: 'Cost inquiry', description: 'Ask a billing question and compare the answer with retained billing evidence.', requirements: 'Explicit account and billing scope, a qualified provider, a ready binding and execution authorization.' },
  ],
  transform: [
    { id: 'refactor', title: 'Refactor', description: 'Propose code changes for a specified refactoring goal and verify the result.', requirements: 'A pinned repository commit, permitted paths, an existing linked binding, a qualified executor and a test policy.' },
    { id: 'dependency_upgrade', title: 'Dependency upgrade', description: 'Update selected dependencies and report changes and verification results.', requirements: 'A pinned repository commit, a named dependency or runtime and target version, permitted paths, an existing linked binding, a qualified executor and a test policy.' },
  ],
  well_architected: [
    { id: 'architecture_review', title: 'Architecture review', description: 'Review selected documents and code against the chosen architecture pillars.', requirements: 'Pinned sources, selected pillars, source storage, an execution role and a qualified review provider.' },
    { id: 'resource_inspection', title: 'AWS resource inspection', description: 'Inspect deployed AWS resources as review inputs.', requirements: 'ADP currently supports source-only reviews.', unavailable: true },
  ],
};

export function CapabilitySummary({ service, capabilities, selected = [], unavailable = [] }: { service?: L5Service; capabilities: readonly string[]; selected?: readonly string[]; unavailable?: readonly string[] }) {
  const entries = service ? catalog[service] : capabilities.map(id => ({ id, title: id.replace(/_/g, ' '), description: '', requirements: '' }));
  return <div className="l5-capability-grid">{entries.map((capability: Capability) => <article key={capability.id} className="l5-capability" aria-label={capability.title}>
    <h3>{capability.title}</h3>
    <p>{capability.description}</p>
    <p className="l5-capability-state">{capability.unavailable || unavailable.includes(capability.id) ? 'Not available yet'
      : !capabilities.includes(capability.id) ? 'Not enabled for this Product'
        : selected.includes(capability.id) ? 'Selected · run readiness checked below' : 'Setup required'}</p>
    <p className="product-muted">{capability.requirements}</p>
  </article>)}</div>;
}

export function ScheduleAvailability({ service }: { service: L5Service }) {
  return <aside className="l5-schedule-availability" aria-label="Scheduling availability">
    <h3>Scheduling</h3>
    {service === 'finops' ? <p>Scheduled inquiries: Not available yet. FinOps currently supports manual inquiries only.</p>
      : service === 'security' ? <p>Daily UTC schedules use the selected source revisions. Each occurrence needs a current ready setup and execution authorization.</p>
      : service === 'transform' ? <p>Scheduled transformations: Not available yet. Use manual runs after completing setup.</p>
      : service === 'devops' ? <p>Scheduled investigations: Not available yet. Investigations currently use manual triggers. Existing prevention policies retain separate pause controls.</p>
      : <p>Daily UTC review schedules use the saved sources and a ready binding. Each occurrence requires current provider readiness and owner consent.</p>}
  </aside>;
}
