import { useEffect, useState } from 'react';
import { apiClient } from '@/services/api';
import { Button } from '@/components/ui';
import { getModelCatalogue, getPreferences } from '@/services/personaModelsSelf';

const personas = [
  ['developer', 'Developer', '@agent-codex-developer'],
  ['reviewer', 'Reviewer', '@agent-codex-reviewer'],
  ['architect', 'Architect', '@agent-codex-architect'],
  ['product', 'Product', '@agent-codex-product'],
  ['pm', 'PM', '@agent-codex-pm'],
  ['intent-refinement', 'Intent Refinement', '@agent-codex-intent-refinement'],
  ['aidlc', 'AI-DLC', '@agent-aidlc'],
] as const;

const personaId = (key: string) => key === 'aidlc' ? key : `agent-codex-${key}`;

interface Automation {
  available?: boolean;
  enabled: boolean;
  revision: number;
  status: string;
  personas: string[];
  repositories: { project_id: number; repository: string; status: string }[];
}

function YourAgentModels({ allowed }: { allowed: string[] }) {
  const [state, setState] = useState<'checking' | 'ready' | 'choose' | 'unavailable'>('checking');
  const keys = allowed.join(',');
  useEffect(() => {
    const controller = new AbortController();
    setState('checking');
    void (async () => {
      try {
        const preferences = await getPreferences(controller.signal);
        const entries = keys.split(',').filter(Boolean).map(key => preferences.entries.find(row => row.persona_key === key));
        if (entries.some(row => !row?.effective_model_id || row.effective_is_candidate)) {
          if (!controller.signal.aborted) setState('choose');
          return;
        }
        const ready = await Promise.all(entries.map(async entry => {
          const catalogue = await getModelCatalogue(entry!.persona_key, controller.signal, true);
          return catalogue.models.some(row => row.canonical_model_id === entry!.effective_model_id
            && row.selectable && row.invocable === true && row.evidence?.stale === false
            && row.harness_contract_revision === entry!.harness_contract_revision);
        }));
        if (!controller.signal.aborted) setState(ready.every(Boolean) ? 'ready' : 'unavailable');
      } catch {
        if (!controller.signal.aborted) setState('unavailable');
      }
    })();
    return () => controller.abort();
  }, [keys]);
  return <p aria-label="Your GitLab agent models">
    {state === 'checking' ? 'Checking your agent models…' : state === 'ready' ? 'Your agent models are ready for GitLab work.'
      : state === 'choose' ? 'Choose a model for each allowed agent before mentioning it in GitLab. '
        : 'Your agent models need an availability check before GitLab work can start. Contact your ADP administrator. '}
    {(state === 'choose' || state === 'unavailable') && <a href="/settings/agent-models">Open Agent Models</a>}
  </p>;
}

export default function ProductGitlabAutomation({ productId }: { productId: string }) {
  const [config, setConfig] = useState<Automation | null>(null);
  const [selected, setSelected] = useState<string[]>(personas.map(([key]) => personaId(key)));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [generation, setGeneration] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async (initial = false) => {
      try {
        const value = await apiClient.get<Automation>(`/v1/products/${encodeURIComponent(productId)}/gitlab/automation`);
        if (cancelled) return;
        setConfig(value);
        if (initial && value.personas) setSelected(value.personas);
        if (value.enabled) timer = setTimeout(() => void refresh(), 10000);
      } catch {
        if (!cancelled) setError('GitLab agent setup is temporarily unavailable.');
      }
    };
    void refresh(true);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [productId, generation]);

  const save = async (enabled: boolean, allowed = selected) => {
    if (!config) return;
    setBusy(true);
    setError('');
    try {
      await apiClient.put(`/v1/products/${encodeURIComponent(productId)}/gitlab/automation`, {
        enabled, personas: allowed, expected_revision: config.revision,
      });
      setGeneration(value => value + 1);
    } catch {
      setError('GitLab setup could not be saved. Refresh the Product and try again.');
    } finally {
      setBusy(false);
    }
  };

  if (!config?.available) return error ? <p role="alert">{error}</p> : null;
  return <div className="space-y-3" aria-label="GitLab agents">
    <p>This Product’s GitLab repositories are connected to agents automatically. Once your agent models are ready, use an allowed mention below in a GitLab issue or issue comment to start work. For a review, mention Reviewer in a merge request comment.</p>
    <p className="product-muted">New repositories use this Product’s Base project. Existing project mappings are preserved.</p>
    <fieldset disabled={busy} className="flex flex-wrap gap-3">
      <legend>Allowed agents</legend>
      {personas.map(([key, label, mention]) => {
        const id = personaId(key);
        return <label key={id} className="flex items-center gap-2">
          <input type="checkbox" aria-label={label} checked={selected.includes(id)} onChange={event => setSelected(current =>
            event.target.checked ? [...current, id] : current.filter(value => value !== id))} />
          {label} <code className="text-xs">{mention}</code>
        </label>;
      })}
    </fieldset>
    <div className="flex flex-wrap gap-3">
      <Button disabled={busy || selected.length === 0} onClick={() => void save(config.enabled)}>
        Save allowed agents
      </Button>
      <Button disabled={busy} onClick={() => void save(!config.enabled, config.personas)}>
        {config.enabled ? 'Pause GitLab agents' : 'Resume GitLab agents'}
      </Button>
    </div>
    <p role="status">{!config.enabled ? 'GitLab agents are paused for this Product.' : config.status === 'ready'
      ? `GitLab repositories ready · ${config.repositories.length} ${config.repositories.length === 1 ? 'repository' : 'repositories'} connected. New repositories are connected automatically.`
      : config.status === 'error' ? 'GitLab setup is retrying. Existing repositories remain available when healthy.'
        : 'Preparing repositories and agent access automatically…'}</p>
    <YourAgentModels allowed={config.personas} />
    {config.repositories.length > 0 && <ul aria-label="Connected GitLab repositories">
      {config.repositories.map(repo => <li key={repo.project_id}>{repo.repository.split('/').pop()}</li>)}
    </ul>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
