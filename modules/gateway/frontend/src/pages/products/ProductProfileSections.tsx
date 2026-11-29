import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { Link, useLocation, useSearchParams } from 'react-router-dom';
import { Button, Modal } from '@/components/ui';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { getSharedProductProfile, productReceipt, updateSharedProductProfile, type ProfileLink, type ProfileEnvironment, type ProfileResource, type ProfileSection, type SharedProductProfile, type SharedProfilePatch, type ProductProfile } from '@/services/products';
import ProductSources from './ProductSources';
import ProductConnectionSetup from './ProductConnectionSetup';
import ProductGitlabHome from './ProductGitlabHome';
import ProductGitlabCi from './ProductGitlabCi';
import ProductAddResource from './ProductAddResource';
import ProductAwsAccess from './ProductAwsAccess';
import ProductInsightsPolicy from './ProductInsightsPolicy';
import ProductDeliveryProfile from './ProductDeliveryProfile';
import { workspacePath } from './productWorkspaceNavigation';

const sectionNames = { details: 'Product details', repositories: 'Code repositories', environments: 'Delivery & releases', backlog: 'Backlog', knowledge: 'Knowledge' };
const environmentClasses = [['development', 'Dev'], ['test', 'Test'], ['staging', 'Staging'], ['production', 'Production'], ['other', 'Other']] as const;
const linkProviders = { jira: 'Jira', github: 'GitHub', gitlab: 'GitLab' };
const linkSections = {
  backlog_links: {
    name: 'backlog', title: 'Backlog link', placeholder: 'e.g. Engineering backlog',
    providers: { ...linkProviders, github: 'GitHub Projects' },
    help: 'Paste a project, board or issue-list link. Access uses the person or agent’s existing sign-in.',
  },
  plan_links: {
    name: 'plan', title: 'Plan link', placeholder: 'e.g. Release 2.0 plan', providers: linkProviders,
    help: 'Paste a roadmap, project plan or release milestone link. Access uses the person or agent’s existing sign-in.',
  },
};
type LinkKind = keyof typeof linkSections;
const providerName = (provider: string) => ({ github: 'GitHub', aws: 'AWS', 'atlassian-mcp': 'Jira', gitlab: 'GitLab' })[provider] ?? provider;

type Props = { productId: string; projectId: string; revision: number; projects: Record<string, string>; isOwner: boolean; productProfile?: Pick<ProductProfile, 'delivery_home_repository' | 'delivery_home_implied'>; onSaved: () => void; children: ReactNode };

export default function ProductProfileSections({ productId, projectId, revision, projects, isOwner, productProfile, onSaved, children }: Props) {
  const [profile, setProfile] = useState<SharedProductProfile | null>(null);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);
  const [connections, setConnections] = useState(false);
  const [addResource, setAddResource] = useState<{ kind: 'repository' | 'aws'; initialProvider?: 'github' } | null>(null);
  const [connectionSetup, setConnectionSetup] = useState<{ projectId: string; service?: 'jira' } | null>(null);
  const setupTrigger = useRef<HTMLButtonElement | null>(null);
  const [connectionProject, setConnectionProject] = useState('');
  const [connectionSection, setConnectionSection] = useState<'advanced' | undefined>();
  const [environment, setEnvironment] = useState<ProfileEnvironment | null>(null);
  const [repository, setRepository] = useState<ProfileResource | null>(null);
  const [profileLink, setProfileLink] = useState<ProfileLink | null>(null);
  const [linkKind, setLinkKind] = useState<LinkKind>('backlog_links');
  const [linkError, setLinkError] = useState('');
  const linkSection = linkSections[linkKind];
  const [query, setQuery] = useState('');
  const [showAll, setShowAll] = useState(false);
  const [awsRevision, setAwsRevision] = useState(0);
  const [retryWrite, setRetryWrite] = useState(false);
  const pending = useRef<{ revision: number; patch: SharedProfilePatch; receipt: string } | null>(null);
  const request = useRef(0);
  const location = useLocation();
  const [, setSearchParams] = useSearchParams();

  const refresh = useCallback(async () => {
    const version = ++request.current;
    try {
      const latest = await getSharedProductProfile(productId);
      if (version !== request.current) return;
      setProfile(latest);
      setError('');
    } catch {
      if (version === request.current) setError('Could not load the product Profile. Try again.');
    }
  }, [productId]);
  useEffect(() => {
    const counter = request;
    void refresh(); return () => { counter.current++; };
  }, [refresh, revision]);
  useEffect(() => {
    if (profile?.base_project_id && new URLSearchParams(location.search).get('connection_setup') === 'github') {
      setAddResource({ kind: 'repository', initialProvider: 'github' });
    } else if (profile?.base_project_id && (location.hash === "#product-connections" || new URLSearchParams(location.search).has("connection_setup"))) {
      setConnectionProject(profile.base_project_id); setConnections(true);
    }
  }, [location.hash, location.search, profile?.base_project_id]);

  async function save(patch: SharedProfilePatch) {
    if (!profile || saving) return false;
    const write = pending.current ?? { revision: profile.revision, patch, receipt: productReceipt() };
    pending.current = write;
    setSaving(true); setMessage(''); setRetryWrite(false);
    try {
      await updateSharedProductProfile(productId, write.revision, write.patch, write.receipt);
      pending.current = null;
      setEnvironment(null); setRepository(null); setProfileLink(null);
      setMessage('Product Profile saved.');
      onSaved();
      await refresh();
      return true;
    } catch (failure) {
      const status = (failure as { status?: number }).status;
      if (status && status >= 400 && status < 500) {
        pending.current = null;
        const code = (failure as { error?: { code?: string }; detail?: { code?: string } }).error?.code ?? (failure as { detail?: { code?: string } }).detail?.code;
        setMessage(code === 'delivery_component_in_use' ? 'This component is used by pipelines. Update their component selection before removing it or its repositories.' : code === 'delivery_environment_source_in_use' ? 'This repository environment is used by pipelines. Update those mappings before moving or removing it.' : code === 'delivery_environment_source_duplicate' ? 'This repository environment is already connected. Edit its existing mapping.' : code === 'delivery_environment_in_use' ? 'This environment is used by delivery settings. Remove it from its pipelines and promotion order first.' : code === 'delivery_sources_unavailable' ? 'Some saved delivery sources are unavailable. Restore access before changing delivery settings.' : status === 412 ? 'The Profile changed. Your edits are kept; review them and save again.' : 'Could not save these changes. Check the names and selected resources, then try again.');
        await refresh();
      } else {
        setRetryWrite(true);
        setMessage('The save could not be confirmed. Check its status before making another change.');
      }
      return false;
    } finally { setSaving(false); }
  }

  useEffect(() => {
    if (connections) document.getElementById("product-connection-manager")?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [connections]);

  function openConnections(section?: 'advanced') {
    setConnectionProject(profile?.base_project_id ?? projectId);
    setConnectionSection(section);
    setConnections(true);
  }
  function openConnectionSetup(trigger: HTMLButtonElement, service?: 'jira') {
    if (!profile) return;
    setupTrigger.current = trigger;
    setConnections(false);
    setConnectionSetup({ projectId: profile.base_project_id ?? projectId, service });
  }
  const disabled = saving || retryWrite || !profile?.can_edit;
  function openResource(trigger: HTMLButtonElement, kind: 'repository' | 'aws') {
    setupTrigger.current = trigger;
    setAddResource({ kind });
  }
  const applicable = (section: ProfileSection) => !profile?.not_applicable.includes(section);
  const toggleApplicable = (section: ProfileSection) => void save({ not_applicable: applicable(section)
    ? [...(profile?.not_applicable ?? []), section] : (profile?.not_applicable ?? []).filter(item => item !== section) });
  const applicability = (section: ProfileSection) => <button type="button" className="product-text-button" disabled={disabled} onClick={() => toggleApplicable(section)}>
    {applicable(section) ? 'Mark not applicable' : 'Include in Profile'}
  </button>;
  const resourceLine = (resource: ProfileResource, action?: ReactNode) => <li key={resource.id} className="product-profile-resource">
    <ProviderIcon provider={resource.provider === 'atlassian-mcp' ? 'jira' : resource.provider} />
    <div className="min-w-0 flex-1"><strong className="break-words">{resource.label}</strong><p className="product-muted">{providerName(resource.provider)}
      {resource.purpose && ` · ${resource.purpose === 'reference' ? 'Reference' : 'Product code'}`}{resource.default && ' · Default'}
    </p><span className="product-muted">Connection: {resource.bindings.some(binding => binding.status === 'healthy') ? 'healthy' : 'needs verification'}</span></div>{action}
  </li>;
  const resources = (profile?.resources ?? []).map(resource => {
    const home = productProfile?.delivery_home_repository;
    return home && resource.provider === home.provider && resource.kind === 'repository'
      && Number(resource.native_id) === home.repository_id && resource.label === `${resource.namespace}/${resource.native_id}`
      ? { ...resource, label: home.repository } : resource;
  });
  const repositories = resources.filter(r => r.kind === 'repository');
  const filtered = repositories.filter(r => `${r.label} ${r.provider}`.toLowerCase().includes(query.toLowerCase()));
  const targets = resources.filter(r => r.kind === 'environment' || r.kind === 'deployment_application');
  const backlog = resources.filter(r => r.kind === 'tracker' || r.kind === 'tracker_team');
  const backlogLinks = profile?.backlog_links ?? [];
  const planLinks = profile?.plan_links ?? [];
  const documents = resources.filter(r => r.kind === 'document');

  function editLink(kind: LinkKind, link: ProfileLink) {
    setLinkError(''); setMessage(''); setLinkKind(kind); setProfileLink({ ...link });
  }
  function saveLink() {
    if (!profileLink) return;
    const { id, ...link } = profileLink;
    link.label = link.label.trim(); link.url = link.url.trim();
    try {
      const url = new URL(link.url);
      if (url.protocol !== 'https:' || url.username || url.password || /[\\\s\u0000-\u001f]/.test(link.url)) throw new Error('invalid');
    } catch { setLinkError('Enter an HTTPS link without embedded credentials.'); return; }
    if (!link.label || profile?.[linkKind]?.some(item => item.id !== id && item.label.toLowerCase() === link.label.toLowerCase())) {
      setLinkError(`Give this ${linkSection.name} a unique name.`); return;
    }
    setLinkError('');
    void save({ [linkKind]: { [id]: link } });
  }
  const linkRows = (kind: LinkKind) => (profile?.[kind] ?? []).map(link => <li key={link.id} className="product-profile-resource"><ProviderIcon provider={link.provider} />
    <div className="min-w-0 flex-1"><a className="product-text-button break-words" href={link.url} target="_blank" rel="noopener noreferrer"><strong>{link.label}</strong></a>
      <p className="product-muted">{linkSections[kind].providers[link.provider]}</p><p className="product-muted break-all text-sm">{link.url}</p></div>
    <Button variant="secondary" disabled={disabled} aria-label={`Edit ${link.label}`} onClick={() => editLink(kind, link)}>Edit</Button>
  </li>);

  return <>
    <section id="product-connections" className="blueprint-card product-card space-y-3" aria-label="Product Profile completion">
      <div className="product-section-heading"><div><h2>Profile</h2><p className="product-muted">Your product’s code, environments, backlog, plans and knowledge.</p></div></div>
      {error && <p role="alert">{error} <button type="button" className="product-text-button" onClick={() => void refresh()}>Retry</button></p>}
      {!profile && !error && <p role="status">Loading Profile…</p>}
      {profile && <><p>{profile.completion.completed} of {profile.completion.applicable} sections complete</p>
        <progress className="product-progress" aria-label="Profile completion" max={100} value={profile.completion.percentage}>{profile.completion.percentage}%</progress>
        <nav aria-label="Profile sections" className="product-profile-links">{profile.completion.sections.map(section => <a key={section.id} href={`#product-${section.id}`}>
          {sectionNames[section.id]}{section.status === 'complete' ? ' ✓' : section.status === 'not_applicable' ? ' · Not applicable' : section.status === 'unavailable' ? ' · Unavailable' : ' · Add details'}
        </a>)}<a href="#product-plans">Plans &amp; timelines</a></nav><p className="product-muted">Completion reflects saved information. Connection health is shown separately.</p></>}
      {message && <p role="status">{message}</p>}
      {retryWrite && <Button variant="secondary" disabled={saving} onClick={() => void save(pending.current!.patch)}>Check save status</Button>}
    </section>
    {addResource && profile?.can_edit && <ProductAddResource key={`${productId}:${addResource.kind}`} productId={productId} projectId={profile.base_project_id ?? projectId} {...addResource}
      onSaved={() => { if (addResource.kind === 'repository') { setQuery(''); setShowAll(true); } setAwsRevision(value => value + 1); void refresh(); onSaved(); }} onClose={() => {
        setAddResource(null);
        setSearchParams(current => { const next = new URLSearchParams(current); next.delete('connection_setup'); return next; }, { replace: true });
        window.setTimeout(() => setupTrigger.current?.focus(), 0);
      }} />}
    {connectionSetup && <ProductConnectionSetup productId={productId} projectId={connectionSetup.projectId} initialService={connectionSetup.service}
      onSaved={() => { setAwsRevision(value => value + 1); void refresh(); onSaved(); }}
      onClose={() => {
        setConnectionSetup(null); void refresh(); onSaved();
        window.setTimeout(() => setupTrigger.current?.focus(), 0);
      }} />}
    {connections && <section id="product-connection-manager" className="blueprint-card product-card" aria-label="Manage product connections">
      <div className="product-section-heading"><h2>Manage connections</h2><Button variant="secondary" onClick={() => { setConnections(false); void refresh(); onSaved(); }}>Close connections</Button></div>
      <div className="product-workspace space-y-4"><p className="product-muted">Resources linked by any project appear in the product Profile. New product defaults are linked through the Base project.</p>
        <label className="block">Project using these connections<select className="product-profile-input" value={connectionProject} onChange={event => setConnectionProject(event.target.value)}>
          {Object.entries(projects).map(([id, name]) => <option key={id} value={id}>{name}{id === profile?.base_project_id ? ' (Base)' : ''}</option>)}
        </select></label>
        {connections && connectionProject && <ProductSources key={connectionProject} productId={productId} projectId={connectionProject} section={connectionSection} profile={productProfile} onSaved={() => { setAwsRevision(value => value + 1); void refresh(); onSaved(); }}>
          <details className="product-profile-more"><summary>GitLab home</summary><ProductGitlabHome productId={productId} /></details>
        </ProductSources>}
      </div>
    </section>}
    {children}
    {profile && <ProductInsightsPolicy key={`${productId}:${projectId}:${isOwner}:${profile.can_edit}`} productId={productId} projectId={projectId} canEdit={profile.can_edit && isOwner} resources={profile.resources} />}
    <section id="product-repositories" className="blueprint-card product-card space-y-3" aria-label="Code repositories">
      <div className="product-section-heading"><div><h2>Code repositories</h2><p className="product-muted">Identify product code and reference repositories. Choose a default when useful.</p></div>
        <div className="flex flex-wrap gap-2"><ProductGitlabHome productId={productId} compact />
          <Button variant="secondary" disabled={disabled} onClick={event => openResource(event.currentTarget, 'repository')}>Add repository</Button></div></div>
      {repositories.length > 8 && <label className="block">Find a repository<input className="product-profile-input" value={query} onChange={event => { setQuery(event.target.value); setShowAll(false); }} placeholder="Search repositories" /></label>}
      <ul>{(showAll ? filtered : filtered.slice(0, 8)).map(resource => resourceLine(resource,
        <Button variant="secondary" disabled={disabled} onClick={() => setRepository({ ...resource })}>Edit</Button>))}</ul>
      {filtered.length > 8 && <button className="product-text-button" onClick={() => setShowAll(value => !value)}>{showAll ? 'Show fewer' : `Show all ${filtered.length} repositories`}</button>}
      {!repositories.length && <p className="product-muted">No accessible repositories linked yet.</p>}{applicability('repositories')}
    </section>
    <section id="product-environments" className="blueprint-card product-card space-y-3" aria-label="Delivery & releases">
      <div className="product-section-heading"><div><h2>Delivery &amp; releases</h2><p className="product-muted">Where your product runs, how it gets there and how releases move to production.</p></div>
        <Button variant="secondary" disabled={disabled} onClick={() => setEnvironment({ id: crypto.randomUUID(), name: '', environment_class: 'development', resource_id: null, deployment_target: '' })}>Add environment</Button></div>
      <p className="product-muted">Environments belong to the whole product. Connect repositories and components to the same environment.</p>
      {profile && <ProductDeliveryProfile productId={productId} profile={profile} disabled={disabled} onEditEnvironment={setEnvironment} onSave={save} message={message} retryWrite={retryWrite} saving={saving} onRetry={() => save(pending.current!.patch)} />}
      <details className="product-profile-more"><summary>AWS accounts &amp; access</summary>
        <div className="product-section-heading"><p className="product-muted">Manage connected accounts and access. Multiple environments can share an account.</p>
          <Button variant="secondary" disabled={disabled} onClick={event => openResource(event.currentTarget, 'aws')}>Add AWS account</Button></div>
        <ProductAwsAccess key={productId} productId={productId} projectId={projectId} revision={revision + awsRevision} />
      </details>
      {applicability('environments')}
    </section>
    <ProductGitlabCi configuration={profile?.gitlab_ci} disabled={disabled} onSave={environments => void save({ gitlab_ci: { environments } })} />
    <section id="product-backlog" className="blueprint-card product-card space-y-3" aria-label="Backlog">
      <div className="product-section-heading"><div><h2>Backlog</h2><p className="product-muted">Where your product’s work is planned. Add links to Jira, GitHub Projects or GitLab.</p></div>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" disabled={disabled} onClick={() => editLink('backlog_links', { id: crypto.randomUUID(), label: '', provider: 'jira', url: '' })}>Add backlog link</Button>
        </div></div>
      <ul>{linkRows('backlog_links')}{backlog.map(resource => resourceLine(resource))}</ul>
      {!backlogLinks.length && !backlog.length && <p className="product-muted">No backlog added yet.</p>}
      <p className="product-muted">Links use your existing sign-in. An ADP connection is optional.</p>
      <div className="flex flex-wrap gap-4"><button type="button" className="product-text-button" disabled={disabled} onClick={event => openConnectionSetup(event.currentTarget, 'jira')}>Connect Jira</button>{applicability('backlog')}</div>
    </section>
    <section id="product-plans" className="blueprint-card product-card space-y-3" aria-label="Plans & timelines">
      <div className="product-section-heading"><div><h2>Plans &amp; timelines</h2><p className="product-muted">Roadmaps, project plans and release milestones for your product.</p></div>
        <Button variant="secondary" disabled={disabled} onClick={() => editLink('plan_links', { id: crypto.randomUUID(), label: '', provider: 'jira', url: '' })}>Add plan link</Button></div>
      <ul>{linkRows('plan_links')}</ul>
      {!planLinks.length && <p className="product-muted">No plans added yet.</p>}
      <p className="product-muted">Shared with your product team and agents. Dates and milestones stay in the linked plans.</p>
    </section>
    <section id="product-knowledge" className="blueprint-card product-card space-y-3" aria-label="Product Knowledge">
      <div className="product-section-heading"><div><h2>Knowledge</h2><p className="product-muted">Shared documents and reference material for everyone on the product team.</p></div>
        <Link className="product-action-link" to={workspacePath(productId, projectId, 'knowledge')}>Open Knowledge</Link></div>
      <p>{profile?.knowledge_count == null ? 'Open Knowledge to view the shared collection.' : `${profile.knowledge_count} shared knowledge ${profile.knowledge_count === 1 ? 'source' : 'sources'}`}</p>
      <ul>{documents.map(resource => resourceLine(resource))}</ul>{applicability('knowledge')}
    </section>
    <details className="product-profile-more"><summary>Other tools and advanced settings</summary>
      <p className="product-muted">Manage workflows, additional providers and connections used by individual projects.</p>
      <Button variant="secondary" disabled={disabled} aria-expanded={connections} aria-controls="product-connection-manager" onClick={() => connections ? setConnections(false) : openConnections()}>Manage connections</Button>
    </details>
    <Modal isOpen={!!repository} onClose={() => { if (!saving && !retryWrite) setRepository(null); }} title="Repository" size="sm">
      {repository && <form className="product-workspace space-y-4" onSubmit={event => { event.preventDefault(); void save({ repositories: { [repository.id]: { purpose: repository.purpose ?? 'product_code', label: repository.label } }, ...(repository.default ? { default_repository: repository.id } : profile?.resources.some(r => r.id === repository.id && r.default) ? { default_repository: null } : {}) }); }}>
        <label className="block">Name<input className="product-profile-input" required maxLength={200} value={repository.label} disabled={disabled} onChange={event => setRepository({ ...repository, label: event.target.value })} /></label>
        <label className="block">Purpose<select className="product-profile-input" value={repository.purpose} disabled={disabled} onChange={event => setRepository({ ...repository, purpose: event.target.value as 'product_code' | 'reference', default: event.target.value === 'reference' ? false : repository.default })}><option value="product_code">Product code</option><option value="reference">Reference</option></select></label>
        {repository.purpose !== 'reference' && <label className="flex gap-2"><input type="checkbox" checked={!!repository.default} disabled={disabled} onChange={event => setRepository({ ...repository, default: event.target.checked })} />Default code repository</label>}
        <Button type="submit" disabled={disabled}>Save repository</Button>
        {message && <p role="status">{message}</p>}
        {retryWrite && <Button type="button" variant="secondary" disabled={saving} onClick={() => void save(pending.current!.patch)}>Check save status</Button>}
      </form>}
    </Modal>
    <Modal isOpen={!!profileLink} onClose={() => { if (!saving && !retryWrite) setProfileLink(null); }} title={linkSection.title} size="md">
      {profileLink && <form className="product-workspace space-y-4" onSubmit={event => { event.preventDefault(); saveLink(); }}>
        <label className="block">Name<input className="product-profile-input" required maxLength={200} value={profileLink.label} disabled={disabled}
          placeholder={linkSection.placeholder} onChange={event => setProfileLink({ ...profileLink, label: event.target.value })} /></label>
        <label className="block">Source<select className="product-profile-input" value={profileLink.provider} disabled={disabled}
          onChange={event => setProfileLink({ ...profileLink, provider: event.target.value as ProfileLink['provider'] })}>
          {Object.entries(linkSection.providers).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <label className="block">Link<input className="product-profile-input" type="url" required maxLength={2048} value={profileLink.url} disabled={disabled}
          placeholder="https://…" onChange={event => setProfileLink({ ...profileLink, url: event.target.value })} /></label>
        <p className="product-muted">{linkSection.help}</p>
        {linkError && <p role="alert">{linkError}</p>}
        <div className="flex flex-wrap gap-3"><Button type="submit" disabled={disabled}>Save {linkSection.name} link</Button>
          {profile?.[linkKind]?.some(link => link.id === profileLink.id) && <Button type="button" variant="secondary" disabled={disabled} onClick={() => void save({ [linkKind]: { [profileLink.id]: null } })}>Remove link</Button>}
          <Button type="button" variant="secondary" disabled={saving || retryWrite} onClick={() => setProfileLink(null)}>Cancel</Button></div>
        {message && <p role="status">{message}</p>}
        {retryWrite && <Button type="button" variant="secondary" disabled={saving} onClick={() => void save(pending.current!.patch)}>Check save status</Button>}
      </form>}
    </Modal>
    <Modal isOpen={!!environment} onClose={() => { if (!saving && !retryWrite) setEnvironment(null); }} title="Environment" size="sm">
      {environment && <form className="product-workspace space-y-4" onSubmit={event => { event.preventDefault(); const { id, ...value } = environment; void save({ environments: { [id]: value } }); }}>
        <label className="block">Name<input className="product-profile-input" value={environment.name} required maxLength={200} disabled={disabled} placeholder="e.g. Dev, Test, Prod or Preview" onChange={event => setEnvironment({ ...environment, name: event.target.value })} /></label>
        <label className="block">Type<select className="product-profile-input" value={environment.environment_class} disabled={disabled} onChange={event => setEnvironment({ ...environment, environment_class: event.target.value as ProfileEnvironment['environment_class'] })}>{environmentClasses.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        <details><summary>Infrastructure (optional)</summary><label className="block">Default account or deployment application<select className="product-profile-input" value={environment.resource_id ?? ''} disabled={disabled} onChange={event => setEnvironment({ ...environment, resource_id: event.target.value || null })}><option value="">No default account</option>{targets.map(target => <option key={target.id} value={target.id}>{target.label}</option>)}</select></label>
        <button type="button" className="product-text-button" disabled={disabled} onClick={event => { setEnvironment(null); openResource(event.currentTarget, 'aws'); }}>Add AWS account</button>
        <label className="block">Deployment target (optional)<input className="product-profile-input" value={environment.deployment_target} maxLength={512} disabled={disabled} placeholder="e.g. application, cluster / namespace or stack" onChange={event => setEnvironment({ ...environment, deployment_target: event.target.value })} /></label></details>
        <div className="flex flex-wrap gap-3"><Button type="submit" disabled={disabled}>Save environment</Button>
          {profile?.environments.some(env => env.id === environment.id) && <Button type="button" variant="secondary" disabled={disabled} onClick={() => void save({ environments: { [environment.id]: null } })}>Remove environment</Button>}</div>
        {message && <p role="status">{message}</p>}
        {retryWrite && <Button type="button" variant="secondary" disabled={saving} onClick={() => void save(pending.current!.patch)}>Check save status</Button>}
      </form>}
    </Modal>
  </>;
}
