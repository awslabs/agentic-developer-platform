import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { TaskEventStream } from '@/components/TaskEventStream';
import { getLatestReleaseTask, getProduct, getSharedProductProfile, runReleaseAgent, saveReleaseAgentSetup,
  type ProductProfile, type ReleaseAgentSetup, type ReleaseTaskReceipt, type SharedProductProfile } from '@/services/products';

const emptySetup: ReleaseAgentSetup = {
  target_environment_id: null, pipeline_id: null, critical_checks: [], schedule: null, timezone: null,
  schedule_enabled: false, source_branch: null, allow_repair: false, max_repair_attempts: 2,
};

function nextNightlyTime(time: string | null, timezone: string | null) {
  if (!time || !timezone) return null;
  try {
    const formatter = new Intl.DateTimeFormat('en-GB', { timeZone: timezone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    const start = Date.now() + 60_000;
    for (let minutes = 0; minutes < 48 * 60; minutes++) {
      const instant = new Date(start + minutes * 60_000);
      if (formatter.format(instant) === time) return instant.toLocaleString('en-GB', { timeZone: timezone, dateStyle: 'medium', timeStyle: 'short' });
    }
  } catch { return null; }
  return null;
}

export default function ProductReleaseAgent({ productId, projectId, isOwner }: { productId: string; projectId: string; isOwner: boolean }) {
  const [product, setProduct] = useState<ProductProfile | null>(null);
  const [profile, setProfile] = useState<SharedProductProfile | null>(null);
  const [setup, setSetup] = useState<ReleaseAgentSetup>(emptySetup);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [latest, setLatest] = useState<ReleaseTaskReceipt | null>(null);

  useEffect(() => {
    let active = true;
    Promise.all([getProduct(productId, projectId), getSharedProductProfile(productId), getLatestReleaseTask(productId, projectId)]).then(([current, shared, task]) => {
      if (!active) return;
      setProduct(current); setProfile(shared); setSetup({ ...emptySetup, ...current.configuration.release_agent_setup }); setLatest(task.latest);
    }).catch(() => { if (active) setMessage('Could not load Release Agent setup. Check Product access and retry.'); });
    return () => { active = false; };
  }, [productId, projectId]);

  const pipelines = profile?.delivery?.pipelines.filter(item => item.purpose === 'deployment') ?? [];
  const selectedPipeline = pipelines.find(item => item.id === setup.pipeline_id);
  const selectedTarget = profile?.environments.find(item => item.id === setup.target_environment_id);
  const availablePipeline = selectedPipeline?.environment_id === setup.target_environment_id;
  const repository = profile?.resources.find(item => item.id === selectedPipeline?.repository_id && item.kind === 'repository');
  const canEdit = isOwner && !!profile?.can_edit;
  const ready = !!selectedTarget && !!availablePipeline && !!repository;
  const saved = !!product?.configuration.release_agent_setup
    && JSON.stringify({ ...emptySetup, ...product.configuration.release_agent_setup }) === JSON.stringify(setup);
  const nextTime = useMemo(() => setup.schedule_enabled ? nextNightlyTime(setup.schedule, setup.timezone) : null,
    [setup.schedule_enabled, setup.schedule, setup.timezone]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!product || !canEdit || busy) return;
    setBusy(true); setMessage('');
    try {
      const result = await saveReleaseAgentSetup(productId, projectId, product.revision, product.configuration, setup);
      setProduct(result); setSetup({ ...emptySetup, ...result.configuration.release_agent_setup });
      setMessage('Release Agent setup saved. No Task was started.');
    } catch (error) {
      const status = (error as { status?: number }).status;
      setMessage(status === 422 ? 'Missing setup or target access: check the Product environment, pipeline and repository connection before enabling the schedule.'
        : status === 403 ? 'Only the Product owner with current Task permissions can enable a schedule.'
          : 'Save not confirmed. Reload the Product before retrying so another change is not overwritten.');
    } finally { setBusy(false); }
  }

  async function runNow() {
    if (!product || !canEdit || !ready || !saved || busy) return;
    setBusy(true); setMessage('Submitting release Task…');
    try {
      const task = await runReleaseAgent(productId, projectId, product.revision);
      setLatest(task); setMessage('Release Task submitted. Follow its progress below.');
    } catch {
      setMessage('Release not submitted. Check target access and Task permissions, then reload the Product before retrying.');
    } finally { setBusy(false); }
  }

  return <section aria-label="Release Agent setup" className="space-y-3">
    <h3>Release Agent</h3>
    <p className="product-muted">Choose a target from the Product profile. Saving setup does not start a release.</p>
    {message && <p role="status">{message}</p>}
    {!product || !profile ? <p>Loading Release Agent setup…</p> : <form onSubmit={event => void save(event)} className="space-y-3">
      <label>Target environment <select value={setup.target_environment_id ?? ''} disabled={!canEdit || busy}
        onChange={event => setSetup(current => ({ ...current, target_environment_id: event.target.value || null, pipeline_id: null }))}>
        <option value="">Select an environment</option>
        {setup.target_environment_id && !selectedTarget && <option value={setup.target_environment_id}>Unavailable saved target</option>}
        {profile.environments.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></label>
      <label>Deployment pipeline <select value={setup.pipeline_id ?? ''} disabled={!canEdit || busy}
        onChange={event => setSetup(current => ({ ...current, pipeline_id: event.target.value || null }))}>
        <option value="">Select a Product pipeline</option>
        {setup.pipeline_id && !selectedPipeline && <option value={setup.pipeline_id}>Unavailable saved pipeline</option>}
        {pipelines.filter(item => item.environment_id === setup.target_environment_id || item.id === setup.pipeline_id)
          .map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></label>
      {selectedPipeline && availablePipeline && repository && <p className="product-muted">Inherited repository: {repository.label}</p>}
      {setup.target_environment_id && !selectedTarget && <p role="alert">The saved target is no longer in the Product profile. Choose a target explicitly before running.</p>}
      {setup.pipeline_id && (!availablePipeline || !repository) && <p role="alert">The saved pipeline or repository conflicts with the current Product profile. Review the mapping before running.</p>}
      <label>Critical checks (one per line) <textarea value={setup.critical_checks.join('\n')} disabled={!canEdit || busy}
        onChange={event => setSetup(current => ({ ...current, critical_checks: event.target.value.split('\n').map(value => value.trim()).filter(Boolean) }))} /></label>
      <label>Nightly release time <input type="time" value={setup.schedule ?? ''} disabled={!canEdit || busy}
        onChange={event => setSetup(current => ({ ...current, schedule: event.target.value || null }))} /></label>
      <label>Schedule timezone <input value={setup.timezone ?? ''} placeholder="e.g. UTC" disabled={!canEdit || busy}
        onChange={event => setSetup(current => ({ ...current, timezone: event.target.value || null }))} /></label>
      <label><input type="checkbox" checked={setup.schedule_enabled} disabled={!canEdit || busy}
        onChange={event => setSetup(current => ({ ...current, schedule_enabled: event.target.checked }))} /> Enable nightly releases</label>
      {setup.schedule_enabled && nextTime && <p>Next release: {nextTime} ({setup.timezone})</p>}
      <details><summary>Advanced</summary>
        <label>Source branch override <input value={setup.source_branch ?? ''} disabled={!canEdit || busy}
          onChange={event => setSetup(current => ({ ...current, source_branch: event.target.value || null }))} /></label>
        <label><input type="checkbox" checked={setup.allow_repair} disabled={!canEdit || busy}
          onChange={event => setSetup(current => ({ ...current, allow_repair: event.target.checked }))} /> Allow repair</label>
        <label>Maximum repair attempts <input type="number" min={0} max={2} value={setup.max_repair_attempts} disabled={!canEdit || busy}
          onChange={event => setSetup(current => ({ ...current, max_repair_attempts: Number(event.target.value) }))} /></label>
      </details>
      {!canEdit && <p className="product-muted">Only the Product owner can change or run this agent.</p>}
      {!ready && <p role="alert">Missing setup: select an available target and deployment pipeline with repository access before running.</p>}
      {ready && !saved && <p className="product-muted">Save your choices before running.</p>}
      <button type="submit" disabled={!canEdit || busy}>Save Release Agent setup</button>
      <button type="button" disabled={!canEdit || !ready || !saved || busy} onClick={() => void runNow()}>Run now</button>
    </form>}
    {latest && <div id={`release-task-${latest.task_id}`}>
      <a href={`#release-task-${latest.task_id}`}>Latest Task {latest.task_id}</a>
      <TaskEventStream taskId={latest.task_id} isOpen presentation="timeline" />
    </div>}
  </section>;
}
