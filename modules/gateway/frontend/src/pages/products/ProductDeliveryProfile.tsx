import { useEffect, useRef, useState } from 'react';
import { Button, Modal } from '@/components/ui';
import { ProviderIcon } from '@/components/ui/ProviderIcon';
import { ProductDeliveryIcon } from './ProductDeliveryIcon';
import { inspectProductPipelines, listSourceBindings, pipelineEnvironment, type DeliveryPipeline, type ProfileEnvironment, type PromotionStage, type SharedProductProfile, type SharedProfilePatch, type SourceResource } from '@/services/products';

import { loadProductDeploymentEvidence, type DeploymentEvidence } from './productDeploymentEvidence';
import { ProductComponents, ProductEnvironmentSources } from './ProductDeliveryMappings';

const purposes = { build: 'Build release', test: 'Test / check', deployment: 'Deploy software', promotion: 'Promote release' };
const purposeLabels = { build: 'Build', test: 'Test', deployment: 'Deploy', promotion: 'Promote' };
const environmentGroups = [
  { type: 'production', label: 'Production', hint: 'Live environments', always: true },
  { type: 'development', label: 'Dev', hint: 'Development environments', always: true },
  { type: 'test', label: 'Test', hint: 'Automated testing and validation', always: true },
  { type: 'staging', label: 'Staging', hint: 'Validation before production', always: false },
  { type: 'other', label: 'Other', hint: 'Additional environments', always: false },
] as const;
type Props = { productId: string; profile: SharedProductProfile; disabled: boolean; onEditEnvironment: (environment: ProfileEnvironment) => void; onSave: (patch: SharedProfilePatch) => Promise<boolean>; message: string; retryWrite: boolean; saving: boolean; onRetry: () => Promise<boolean> };

export default function ProductDeliveryProfile({ productId, profile, disabled, onEditEnvironment, onSave, message, retryWrite, saving, onRetry }: Props) {
  const [evidence, setEvidence] = useState<DeploymentEvidence | null>(null);
  const [readingEvidence, setReadingEvidence] = useState(false);
  const evidenceRequest = useRef(0);
  useEffect(() => { evidenceRequest.current++; setEvidence(null); setReadingEvidence(false); }, [productId, profile.revision, profile.resources]);
  const [pipeline, setPipeline] = useState<DeliveryPipeline | null>(null);
  const [promotion, setPromotion] = useState<PromotionStage[] | null>(null);
  const [strategy, setStrategy] = useState<'same_artifact' | 'rebuild'>('same_artifact');
  const [workflows, setWorkflows] = useState<SourceResource[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [search, setSearch] = useState('');
  const [attempt, setAttempt] = useState(0);
  const delivery = profile.delivery;
  const mappingProps = { productId, profile, disabled, onSave, message, retryWrite, saving, onRetry };
  const repositories = profile.resources.filter(resource => resource.kind === 'repository' && ['github', 'gitlab'].includes(resource.provider));
  const environments = profile.environments;
  const locked = disabled || delivery?.editable === false;
  const repository = repositories.find(resource => resource.id === pipeline?.repository_id);
  const repositoryId = repository?.id;
  const project = repository?.bindings[0]?.project_id;
  const nativeId = repository?.native_id;
  const provider = repository?.provider;

  useEffect(() => {
    let active = true;
    setWorkflows([]); setError(''); setSearch('');
    if (!repositoryId || !project || !nativeId || provider !== 'github') { setLoading(false); return; }
    setLoading(true);
    void (async () => {
      try {
        const bindings = await listSourceBindings(productId, project);
        if (!active) return;
        const selection = bindings.items.find(binding => binding.selection?.kind === 'repository'
          && binding.selection.provider === 'github' && binding.selection.native_id === nativeId)?.selection;
        if (!selection?.connection_ref) throw new Error('Repository unavailable');
        const found: SourceResource[] = [];
        const cursors = new Set<string>();
        let cursor: string | undefined;
        do {
          const result = await inspectProductPipelines(productId, project, selection.connection_ref, nativeId, cursor);
          if (!active) return;
          const source = result.items[0];
          if (!source || source.connection_ref.id !== selection.connection_ref.id || source.connection_ref.kind !== selection.connection_ref.kind
            || ['denied', 'unavailable'].includes(source.coverage)) throw new Error('Discovery unavailable');
          for (const resource of source.resources ?? []) {
            if (resource.kind !== 'pipeline' || resource.repository_id !== nativeId) throw new Error('Repository changed');
            found.push(resource);
          }
          cursor = source.resource_cursor;
          if (cursor && (cursors.has(cursor) || cursors.size >= 20)) throw new Error('Too many workflow pages');
          if (cursor) cursors.add(cursor);
        } while (cursor);
        setWorkflows(found);
      } catch { if (active) setError('Could not load workflows. Check repository access and retry.'); }
      finally { if (active) setLoading(false); }
    })();
    return () => { active = false; };
  }, [productId, repositoryId, project, nativeId, provider, attempt]);

  function openPipeline(value?: DeliveryPipeline) {
    setPipeline(value ? { ...value } : { id: crypto.randomUUID(), name: '', repository_id: '', workflow_id: '',
      purpose: 'deployment', environment_id: null, deployment_environment: '' });
  }
  async function savePipeline() {
    if (!pipeline) return;
    const { id, ...value } = pipeline;
    if (await onSave({ delivery: { pipelines: { [id]: value } } })) setPipeline(null);
  }
  const recovery = retryWrite && <Button type="button" variant="secondary" disabled={saving} onClick={async () => { if (await onRetry()) { setPipeline(null); setPromotion(null); } }}>Check save status</Button>;
  const envName = (id: string | null) => environments.find(env => env.id === id)?.name ?? 'No target selected';
  const stageName = (stage: PromotionStage) => envName(stage.environment_id);
  const sharedPipelines = delivery?.pipelines.filter(item => !item.environment_id) ?? [];
  function pipelineRow(item: DeliveryPipeline) {
    const observation = evidence?.rows[item.id];
    const repository = repositories.find(repo => repo.id === item.repository_id);
    const ambiguous = !!item.component_id && delivery?.pipelines.some(other => other.id !== item.id && other.repository_id === item.repository_id && other.component_id !== item.component_id && pipelineEnvironment(profile, other) === pipelineEnvironment(profile, item));
    return <li key={item.id} className="product-delivery-pipeline">
      <div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><strong>{item.name}</strong><span className="product-delivery-purpose"><ProductDeliveryIcon kind={item.purpose} className="h-3.5 w-3.5 shrink-0" />{purposeLabels[item.purpose]}</span></div>
        <p className="product-muted product-delivery-icon-label">{repository && <><ProviderIcon provider={repository.provider} className="h-4 w-4 shrink-0" /><span>{repository.provider === 'github' ? 'GitHub' : 'GitLab'} · {repository.label}</span></>}</p>
        {item.purpose === 'deployment' && !pipelineEnvironment(profile, item) && <p className="product-muted">Add the reported environment to use this pipeline in Insights.</p>}
        {evidence && item.purpose === 'deployment' && <p className="product-muted">{ambiguous ? 'Shared repository environment: component version cannot be identified separately.' : observation ? `Repository environment evidence (${pipelineEnvironment(profile, item)}): ${observation.status ?? 'Unknown status'} · Observed revision ${observation.source_commit?.slice(0, 12) || 'unknown'} · ${new Date(observation.event_time ?? observation.received_at).toLocaleString()}` : 'Deployment status and version unknown — no matching admitted evidence in this window.'}</p>}
        <details><summary>Details</summary><p>Workflow: {item.workflow_id}</p>{pipelineEnvironment(profile, item) && <p>Reported environment: {pipelineEnvironment(profile, item)}</p>}</details>
      </div><Button variant="secondary" aria-label={`Edit ${item.name}`} disabled={locked} onClick={() => openPipeline(item)}>Edit</Button>
    </li>;
  }
  function move(index: number, direction: number) {
    if (!promotion) return;
    const next = [...promotion];
    [next[index], next[index + direction]] = [next[index + direction], next[index]];
    setPromotion(next);
  }
  return <div className="space-y-4">
    <section aria-label="Environments and pipelines" className="space-y-3">
      <div className="product-section-heading"><div><h3>Environments &amp; pipelines</h3><p className="product-muted">See what runs where and which pipelines deliver it.</p></div>
        <Button variant="secondary" disabled={locked || !repositories.length} onClick={() => openPipeline()}>Add pipeline</Button></div>
      {!repositories.length && <p className="product-muted">Add a code repository to choose its pipelines.</p>}
      <div className="product-delivery-groups">{environmentGroups.filter(group => group.always || environments.some(env => env.environment_class === group.type)).map(group => {
        const members = environments.filter(env => env.environment_class === group.type);
        return <section key={group.type} className="product-delivery-group" aria-label={`${group.label} environments`}>
          <header><h4 className="product-delivery-icon-label"><ProductDeliveryIcon kind={group.type} className="h-5 w-5 shrink-0" />{group.label} <span className="product-muted">({members.length})</span></h4><p className="product-muted">{group.hint}</p></header>
          {!members.length && <p className="product-muted product-delivery-empty">No {group.label.toLowerCase()} environments available.</p>}
          {members.map(env => {
            const target = profile.resources.find(resource => resource.id === env.resource_id);
            const pipelines = delivery?.pipelines.filter(item => item.environment_id === env.id) ?? [];
            return <section key={env.id} className="product-delivery-environment" aria-label={`${env.name} environment`}>
              <div className="flex items-start gap-3"><div className="min-w-0 flex-1"><h5>{env.name}</h5>
                <p className="product-muted product-delivery-icon-label">{target && <><ProviderIcon provider={target.provider} className="h-4 w-4 shrink-0" /><span>{target.provider === 'aws' ? `AWS · ${target.namespace} / ${target.native_id}` : target.label}</span></>}</p>
                {env.deployment_target && <p>{env.deployment_target}</p>}</div>
                <Button variant="secondary" aria-label={`Edit environment ${env.name}`} disabled={disabled} onClick={() => onEditEnvironment({ ...env })}>Edit</Button></div>
              {(delivery?.components ?? []).filter(component => pipelines.some(item => item.component_id === component.id)).map(component => <section key={component.id} aria-label={`${component.name} in ${env.name}`} className="product-delivery-component"><h6 className="product-delivery-icon-label"><ProductDeliveryIcon kind="component" />{component.name}</h6><ul>{pipelines.filter(item => item.component_id === component.id).map(pipelineRow)}</ul></section>)}
              <ul aria-label={`Pipelines for ${env.name}`}>{pipelines.filter(item => !item.component_id).map(pipelineRow)}</ul>
              <ProductEnvironmentSources {...mappingProps} environmentId={env.id} />
              {!pipelines.some(item => ['deployment', 'promotion'].includes(item.purpose)) && <p className="product-delivery-empty">{delivery?.editable === false ? 'Some pipeline settings are unavailable.' : 'No deployment pipeline selected'}</p>}
            </section>;
          })}
        </section>;
      })}</div>
      {!!sharedPipelines.length && <section aria-label="Shared build and test pipelines"><h4>Shared build &amp; test pipelines</h4><p className="product-muted">Pipelines without a specific target environment.</p><ul>{sharedPipelines.map(pipelineRow)}</ul></section>}
    </section>
    {!!delivery?.pipelines.some(item => item.purpose === 'deployment') && <div className="space-y-2"><button type="button" className="product-text-button" disabled={readingEvidence} onClick={async () => { const request = ++evidenceRequest.current; setReadingEvidence(true); try { const result = await loadProductDeploymentEvidence(productId, profile); if (request === evidenceRequest.current) setEvidence(result); } finally { if (request === evidenceRequest.current) setReadingEvidence(false); } }}>{readingEvidence ? 'Reading deployment evidence…' : 'Load recent deployment evidence'}</button>
      <p className="product-muted">Last 29 days, matched by repository and reported environment. Shared across pipelines using that source; individual workflow execution and current runtime state are not inferred.</p>
      {evidence?.limited && <p role="status">Some history is unavailable or exceeds this snapshot. Showing the evidence read so far.</p>}</div>}
    <ProductComponents {...mappingProps} />
    <section aria-label="Promotion order" className="space-y-3">
      <div className="product-section-heading"><div><h3 className="product-delivery-icon-label"><ProductDeliveryIcon kind="promotion" className="h-5 w-5 shrink-0" />Promotion order</h3><p className="product-muted">The path a release follows through your environments.</p></div>
        <Button variant="secondary" disabled={locked || !environments.length} onClick={() => { setPromotion((delivery?.promotion ?? []).map(stage => ({ ...stage }))); setStrategy(delivery?.artifact_strategy ?? 'same_artifact'); }}>Edit promotion order</Button></div>
      {!delivery?.promotion.length ? <p className="product-muted">No promotion order configured yet.</p> : <ol className="flex flex-wrap gap-3" aria-label="Release path">
        {delivery.promotion.map((stage, index) => <li key={stage.environment_id} className="rounded border p-3">
          <strong>{index + 1}. {stageName(stage)}</strong>
          {environments.find(env => env.id === stage.environment_id)?.environment_class === 'production' && <span className="ml-2 font-semibold">Production</span>}
          <p className="product-muted">{stage.approval_required ? 'Approval required' : 'No additional approval configured'}</p>
          {!delivery.pipelines.some(item => item.environment_id === stage.environment_id && ['deployment', 'promotion'].includes(item.purpose)) && <p>{delivery.editable === false ? 'Some pipeline settings are unavailable.' : 'No deployment pipeline selected'}</p>}
        </li>)}</ol>}
      {!!delivery?.promotion.length && <p className="product-muted">{delivery.artifact_strategy === 'rebuild' ? 'Build separately for each environment.' : 'Promote the same release artifacts between environments.'}</p>}
    </section>
    {delivery?.editable === false && <p role="status">Some configured sources are unavailable to you. Restore access before editing delivery settings.</p>}
    <p className="product-muted">Shared with Engineering Insights and release tools. Saving settings does not run a pipeline or grant deployment access.</p>
    <Modal isOpen={!!pipeline} onClose={() => { if (!disabled) setPipeline(null); }} title={delivery?.pipelines.some(item => item.id === pipeline?.id) ? 'Edit pipeline' : 'Add pipeline'} size="md">
      {pipeline && <form className="product-workspace space-y-4" onSubmit={event => { event.preventDefault(); void savePipeline(); }}>
        <label className="block">Repository<select className="product-profile-input" required disabled={locked} value={pipeline.repository_id} onChange={event => {
          const selected = repositories.find(repo => repo.id === event.target.value);
          setPipeline({ ...pipeline, repository_id: event.target.value, workflow_id: selected?.provider === 'gitlab' ? '.gitlab-ci.yml' : '', name: selected?.provider === 'gitlab' ? 'GitLab CI' : '', component_id: null, environment_source_id: null });
        }}><option value="">Choose a repository</option>{repositories.map(repo => <option key={repo.id} value={repo.id}>{repo.label}</option>)}</select></label>
        {provider === 'github' && <>
          {loading && <p role="status">Loading workflows…</p>}
          {error && <p role="alert">{error} <button type="button" onClick={() => setAttempt(value => value + 1)}>Retry</button></p>}
          {workflows.length > 10 && <label className="block">Find a workflow<input className="product-profile-input" type="search" value={search} onChange={event => setSearch(event.target.value)} /></label>}
          <label className="block">Workflow<select className="product-profile-input" required disabled={locked || loading} value={pipeline.workflow_id} onChange={event => {
            const selected = workflows.find(item => item.native_id === event.target.value);
            setPipeline({ ...pipeline, workflow_id: event.target.value, name: selected?.name ?? '' });
          }}><option value="">Choose a workflow</option>
            {pipeline.workflow_id && !workflows.some(item => item.native_id === pipeline.workflow_id) && <option value={pipeline.workflow_id}>{pipeline.name} (saved selection)</option>}
            {workflows.filter(item => item.native_id === pipeline.workflow_id || item.name.toLowerCase().includes(search.toLowerCase())).map(item => <option key={item.native_id} value={item.native_id}>{item.name}</option>)}
          </select></label>
        </>}
        {provider === 'gitlab' && <p className="product-muted">Uses this repository’s GitLab CI configuration. Select the purpose and environment for this mapping.</p>}

        <label className="block">Purpose<select className="product-profile-input" disabled={locked} value={pipeline.purpose} onChange={event => setPipeline({ ...pipeline, purpose: event.target.value as DeliveryPipeline['purpose'], deployment_environment: event.target.value === 'deployment' ? pipeline.deployment_environment : '' })}>
          {Object.entries(purposes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <label className="block">Target environment<select className="product-profile-input" disabled={locked} required={['deployment', 'promotion'].includes(pipeline.purpose)} value={pipeline.environment_id ?? ''} onChange={event => setPipeline({ ...pipeline, environment_id: event.target.value || null, environment_source_id: null })}>
          <option value="">{['deployment', 'promotion'].includes(pipeline.purpose) ? 'Choose an environment' : 'No specific environment'}</option>
          {environments.map(env => <option key={env.id} value={env.id}>{env.name}{env.environment_class === 'production' ? ' (Production)' : ''}</option>)}
        </select></label>
        {!!delivery?.components?.length && <label className="block">Component (optional)<select className="product-profile-input" disabled={locked} value={pipeline.component_id ?? ''} onChange={event => setPipeline({ ...pipeline, component_id: event.target.value || null })}><option value="">No component selected</option>{delivery.components.filter(component => component.repository_ids.includes(pipeline.repository_id)).map(component => <option key={component.id} value={component.id}>{component.name}</option>)}</select></label>}
        {!!pipeline.environment_id && <label className="block">Connected repository environment<select className="product-profile-input" disabled={locked} value={pipeline.environment_source_id ?? ''} onChange={event => setPipeline({ ...pipeline, environment_source_id: event.target.value || null })}><option value="">Use a manual environment name</option>{delivery?.environment_sources?.filter(source => source.environment_id === pipeline.environment_id && source.repository_id === pipeline.repository_id).map(source => <option key={source.id} value={source.id}>{source.name}</option>)}</select><small className="product-muted">Connect repository environments in the product environment card.</small></label>}
        <details><summary>Insights mapping &amp; display name</summary>
        <label className="block">Name<input className="product-profile-input" required maxLength={200} disabled={locked} value={pipeline.name} onChange={event => setPipeline({ ...pipeline, name: event.target.value })} /></label>
        {pipeline.purpose === 'deployment' && !pipeline.environment_source_id && <label className="block">Environment reported by the pipeline<input aria-label="Environment reported by the pipeline" className="product-profile-input" disabled={locked} maxLength={128} value={pipeline.deployment_environment} placeholder="e.g. production or customer-demo" onChange={event => setPipeline({ ...pipeline, deployment_environment: event.target.value })} /><small className="product-muted">Use the GitHub or GitLab deployment environment name. You can add it later.</small></label>}</details>
        <div className="flex flex-wrap gap-3"><Button type="submit" disabled={locked || loading || !pipeline.workflow_id}>Save pipeline</Button>
          {delivery?.pipelines.some(item => item.id === pipeline.id) && <Button type="button" variant="secondary" disabled={locked} onClick={async () => { if (await onSave({ delivery: { pipelines: { [pipeline.id]: null } } })) setPipeline(null); }}>Remove pipeline</Button>}
          <Button type="button" variant="secondary" disabled={disabled} onClick={() => setPipeline(null)}>Cancel</Button></div>
        {message && <p role="status">{message}</p>}{recovery}
      </form>}
    </Modal>
    <Modal isOpen={promotion !== null} onClose={() => { if (!disabled) setPromotion(null); }} title="Promotion order" size="md">
      {promotion && <form className="product-workspace space-y-4" onSubmit={async event => { event.preventDefault(); if (await onSave({ delivery: { promotion, artifact_strategy: strategy } })) setPromotion(null); }}>
        <p>Choose the environments in the order a release should reach them.</p>
        <ol className="space-y-3">{promotion.map((stage, index) => <li className="rounded border p-3 space-y-2" key={stage.environment_id}>
          <strong>{index + 1}. {stageName(stage)}</strong>
          <label className="flex gap-2"><input type="checkbox" disabled={locked} checked={stage.approval_required} onChange={event => setPromotion(promotion.map((item, i) => i === index ? { ...item, approval_required: event.target.checked } : item))} />Require approval before this stage</label>
          <div className="flex gap-3"><button type="button" disabled={locked || index === 0} aria-label={`Move ${stageName(stage)} earlier`} onClick={() => move(index, -1)}>↑ Earlier</button>
            <button type="button" disabled={locked || index === promotion.length - 1} aria-label={`Move ${stageName(stage)} later`} onClick={() => move(index, 1)}>↓ Later</button>
            <button type="button" disabled={locked} aria-label={`Remove ${stageName(stage)} from promotion`} onClick={() => setPromotion(promotion.filter((_, i) => i !== index))}>Remove</button></div>
        </li>)}</ol>
        <label className="block">Add environment<select className="product-profile-input" disabled={locked} value="" onChange={event => { if (event.target.value) setPromotion([...promotion, { environment_id: event.target.value, approval_required: true }]); }}>
          <option value="">Choose the next environment</option>{environments.filter(env => !promotion.some(stage => stage.environment_id === env.id)).map(env => <option key={env.id} value={env.id}>{env.name}</option>)}
        </select></label>
        <details><summary>Release artifacts</summary><label className="block">Promotion strategy<select className="product-profile-input" disabled={locked} value={strategy} onChange={event => setStrategy(event.target.value as typeof strategy)}><option value="same_artifact">Promote the same artifacts (recommended)</option><option value="rebuild">Rebuild for each environment</option></select></label></details>
        <div className="flex gap-3"><Button type="submit" disabled={locked}>Save promotion order</Button><Button type="button" variant="secondary" disabled={disabled} onClick={() => setPromotion(null)}>Cancel</Button></div>
        {message && <p role="status">{message}</p>}{recovery}
      </form>}
    </Modal>
  </div>;
}
