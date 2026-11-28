import { useCallback, useEffect, useRef, useState } from 'react';
import { AssetTypeIcon } from './AssetTypeIcon';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { Input } from '@/components/ui/Input';
import { Select } from '@/components/ui/Select';
import {
  getProductContextConfiguration, setProductContextConfiguration, listProductKnowledgeSources, listAssets,
  type ProductContextConfiguration, type ProductContextConfigurationView,
} from '@/services/knowledge';

type Source = ProductContextConfiguration['sources'][number];
type Capability = keyof ProductContextConfiguration['capabilities'];

const capabilities: Array<{ name: Capability; label: string }> = [
  { name: 'search', label: 'Search' },
  { name: 'structure', label: 'Architecture maps' },
  { name: 'documentation', label: 'Guides' },
  { name: 'impact', label: 'Impact analysis' },
];

function failureMessage(error: unknown) {
  const detail = (error as { detail?: string | { message?: string } })?.detail;
  return typeof detail === 'string' ? detail : detail?.message || 'Could not load Product Context settings. Please retry.';
}

export function ProductContextSetup({ productId, onChanged }: { productId: string; onChanged?: () => void }) {
  const [view, setView] = useState<ProductContextConfigurationView | null>(null);
  const [draft, setDraft] = useState<ProductContextConfiguration | null>(null);
  const [options, setOptions] = useState<Array<{ source: Source; label: string; type: string; eligible: boolean }>>([]);
  const [choicesError, setChoicesError] = useState('');
  const [state, setState] = useState<'loading' | 'ready' | 'saving' | 'saved' | 'conflict' | 'unavailable'>('loading');
  const [error, setError] = useState('');
  const pending = useRef<AbortController | null>(null);
  const mounted = useRef(true);

  const load = useCallback(async () => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setState('loading');
    setError('');
    setChoicesError('');
    setView(null);
    setDraft(null);
    setOptions([]);
    try {
      const configuration = await getProductContextConfiguration(productId, controller.signal);
      if (controller.signal.aborted || !mounted.current) return;
      setView(configuration);
      setDraft(configuration.requested);
      setState('ready');
      try {
        const available: typeof options = [];
        let cursor: string | null = null;
        do {
          const result = await listProductKnowledgeSources(productId, cursor ?? undefined);
          available.push(...result.items.map(item => ({
            source: { kind: 'binding' as const, id: item.binding_id },
            label: item.name || 'Saved repository', type: 'repo', eligible: item.eligible && !item.needs_reconnect,
          })));
          cursor = result.after;
        } while (cursor && !controller.signal.aborted);
        let page = 1;
        let more = true;
        while (more && !controller.signal.aborted) {
          const result = await listAssets({ scope: 'product', productId, page, pageSize: 100 });
          available.push(...result.items.filter(item => ['repo', 'url', 'doc'].includes(item.assetType) && item.status !== 'removed').map(item => ({
            source: { kind: 'asset' as const, id: item.id },
            label: item.displayName || item.sourceRef, type: item.assetType, eligible: true,
          })));
          more = result.hasMore;
          page += 1;
        }
        if (!controller.signal.aborted && mounted.current) setOptions(available);
      } catch {
        if (!controller.signal.aborted && mounted.current) setChoicesError('Source choices are unavailable. Saved selections remain unchanged; retry to load choices.');
      }
    } catch (failure) {
      if (controller.signal.aborted || !mounted.current) return;
      setError(failureMessage(failure));
      setState('unavailable');
    }
  }, [productId]);

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => { mounted.current = false; pending.current?.abort(); };
  }, [load]);

  function toggleSource(source: Source, selected: boolean) {
    if (draft?.profile_sources?.enabled && source.kind === 'binding') {
      setDraft(previous => previous && ({ ...previous, profile_sources: {
        enabled: true, excluded_binding_ids: selected
          ? (previous.profile_sources?.excluded_binding_ids ?? []).filter(id => id !== source.id)
          : [...new Set([...(previous.profile_sources?.excluded_binding_ids ?? []), source.id])],
      } }));
      if (state === 'saved') setState('ready');
      return;
    }
    setDraft(previous => previous && ({ ...previous, sources: selected
      ? [...previous.sources, source]
      : previous.sources.filter(choice => !(choice.kind === source.kind && choice.id === source.id)) }));
    if (state === 'saved') setState('ready');
  }

  async function save(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!view || !draft || !view.can_configure || state === 'saving' || state === 'conflict') return;
    const controller = new AbortController();
    pending.current = controller;
    setState('saving');
    setError('');
    try {
      const result = await setProductContextConfiguration(productId, view.revision, draft, controller.signal);
      if (controller.signal.aborted || !mounted.current) return;
      setView(result);
      setDraft(result.requested);
      setState('saved');
      onChanged?.();
    } catch (failure) {
      if (controller.signal.aborted || !mounted.current) return;
      const status = (failure as { status?: number })?.status;
      setState(status === 409 ? 'conflict' : status === 403 || status === 503 ? 'unavailable' : 'ready');
      setError(status === 409 ? 'Settings changed elsewhere. Reload before saving your choices.'
        : failureMessage(failure));
    }
  }

  const editable = !!view?.can_configure && state !== 'saving' && state !== 'conflict' && state !== 'unavailable';
  const selected = draft?.sources ?? [];
  const visible = [
    ...options,
    ...selected.filter(source => !options.some(option => option.source.kind === source.kind && option.source.id === source.id))
      .map(source => ({ source, label: `Previously selected ${source.kind}`, type: source.kind === 'binding' ? 'repo' : 'folder', eligible: false })),
  ];

  return <section aria-label="Product Context Setup">
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-base font-semibold text-gray-900 dark:text-white">Product Context Setup</h3>
          <p className="mt-1 text-sm text-gray-600 dark:text-gray-400">Choose what Context can understand. Enable automatic profile ingestion to include supported sources now and as they are added.</p>
        </div>
        <Button type="button" variant="ghost" size="sm" disabled={state === 'loading' || state === 'saving'} onClick={() => void load()}>Reload settings</Button>
      </div>
      {state === 'loading' && <p role="status" className="mt-4">Loading Context settings…</p>}
      {state === 'unavailable' && !view && <p role="alert" className="mt-4">Settings unavailable. {error}</p>}
      {view && draft && <form className="mt-4 space-y-5" onSubmit={event => void save(event)}>
        <p className="text-sm text-gray-600 dark:text-gray-400">Configuration revision {view.revision}</p>
        {!view.can_configure && <p role="status">Only a Product owner or platform administrator can change these settings.</p>}
        {choicesError && <p role="alert">{choicesError}</p>}
        <fieldset disabled={!editable} className="space-y-2">
          <legend className="font-medium">Profile sources</legend>
          <label className="flex items-center gap-2">
            <input type="checkbox" role="switch" checked={draft.profile_sources?.enabled ?? false}
              onChange={event => {
                setDraft(previous => previous && ({ ...previous, profile_sources: {
                  enabled: event.target.checked, excluded_binding_ids: previous.profile_sources?.excluded_binding_ids ?? [],
                } }));
                if (state === 'saved') setState('ready');
              }} />
            Automatically ingest product profile sources
          </label>
          <p className="text-sm text-gray-600 dark:text-gray-400">Off by default. When saved on, supported sources are indexed and refreshed daily using existing connections and access. Uncheck a source below to exclude it. Turning this off stops automatic updates; existing knowledge is retained.</p>
        </fieldset>
        <fieldset disabled={!editable} className="space-y-2">
          <legend className="font-medium text-gray-900 dark:text-white">Sources</legend>
          {visible.length === 0 && <p className="text-sm text-gray-600 dark:text-gray-400">No saved sources. Add repositories, documents or URLs using the controls on this page.</p>}
          {visible.map(({ source, label, type, eligible }) => {
            const checked = draft.profile_sources?.enabled && source.kind === 'binding'
              ? eligible && !draft.profile_sources.excluded_binding_ids.includes(source.id)
              : selected.some(choice => choice.kind === source.kind && choice.id === source.id);
            const availability = view.source_availability.find(item => item.kind === source.kind && item.id === source.id)?.state;
            return <label key={`${source.kind}:${source.id}`} className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200">
              <input type="checkbox" checked={checked} disabled={!editable || (!eligible && !checked) || !!choicesError}
                onChange={event => toggleSource(source, event.target.checked)} />
              {source.kind === 'binding' ? <AssetTypeIcon type="repo" /> : <AssetTypeIcon type={type} />}
              <span>{label} ({source.kind === 'binding' ? 'repository' : type}){availability && availability !== 'available' ? ` — ${availability === 'connection_unavailable' ? 'connection unavailable' : 'read invalidated'}` : ''}</span>
            </label>;
          })}
        </fieldset>
        <fieldset disabled={!editable} className="space-y-2">
          <legend className="font-medium text-gray-900 dark:text-white">Capabilities</legend>
          {capabilities.map(({ name, label }) => <label key={name} className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200">
            <input type="checkbox" checked={draft.capabilities[name]} onChange={event => {
              setDraft(previous => previous && ({ ...previous, capabilities: { ...previous.capabilities, [name]: event.target.checked } }));
              if (state === 'saved') setState('ready');
            }} />{label}
            {draft.capabilities[name] && name === 'impact' && !draft.capabilities.structure
              ? <span>({view.availability.structure ? 'includes Architecture maps automatically' : 'requires Architecture maps; engine unavailable'})</span>
              : view.reasons[name] === 'required_by_impact'
                ? draft.capabilities.impact && !draft.capabilities.structure && <span>(included for Impact analysis)</span>
                : view.reasons[name] && <span>({view.reasons[name] === 'requires_structure' ? 'requires Architecture maps'
                  : view.reasons[name] === 'storage_unavailable' ? 'storage setup required' : 'engine unavailable'})</span>}
            {!view.availability[name] && <span>(unavailable)</span>}
          </label>)}
        </fieldset>
        <details><summary className="cursor-pointer font-medium">Advanced settings</summary>
        <fieldset disabled={!editable} className="mt-4 grid gap-3 sm:grid-cols-3">
          <legend className="mb-2 font-medium text-gray-900 dark:text-white">Engines</legend>
          {(['search', 'structure', 'documentation'] as const).map(name => <Select key={name} id={`context-engine-${name}`} label={`${name[0].toUpperCase()}${name.slice(1)} engine`}
            value={draft.engines[name]} options={[{ value: draft.engines[name], label: draft.engines[name] }]}
            onChange={event => setDraft(previous => previous && ({ ...previous, engines: { ...previous.engines, [name]: event.target.value } }))} />)}
        </fieldset>
        <fieldset disabled={!editable} className="space-y-3">
          <legend className="font-medium text-gray-900 dark:text-white">Refresh and limits</legend>
          <label className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200"><input type="checkbox" checked={draft.refresh.enabled}
            onChange={event => setDraft(previous => previous && ({ ...previous, refresh: { ...previous.refresh, enabled: event.target.checked } }))} /> Enable scheduled refresh</label>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            {([
              { group: 'refresh', name: 'interval_minutes', label: 'Refresh interval (minutes)', min: 60, max: 10080 },
              { group: 'limits', name: 'compute_seconds', label: 'Compute limit (seconds)', min: 1, max: 7200 },
              { group: 'limits', name: 'model_tokens', label: 'Model token limit', min: 1, max: 8192 },
              { group: 'limits', name: 'concurrency', label: 'Concurrency limit', min: 1, max: 4 },
            ] as const).map(field => <Input key={field.name} id={`context-${field.name}`} label={field.label} type="number" required min={field.min} max={field.max}
              value={field.group === 'refresh' ? draft.refresh.interval_minutes : draft.limits[field.name]} onChange={event => setDraft(previous => previous && ({ ...previous,
                [field.group]: { ...previous[field.group], [field.name]: Number(event.target.value) },
              }))} />)}
          </div>
        </fieldset>
        </details>
        {view.coverage === 'partial' && <p role="status">Partial coverage: a selected source is unavailable or its read was invalidated. Saved selections are retained.</p>}
        {Object.entries(view.reasons).some(([name, reason]) => reason !== 'required_by_impact' && draft.capabilities[name as Capability]) && <p role="status">Some requested capabilities cannot run yet; check dependencies and engine availability above.</p>}
        {state === 'saved' && <p role="status">Settings saved at revision {view.revision}. Indexing progress is shown separately below.</p>}
        {error && <p role="alert">{error}</p>}
        {view.can_configure && <Button type="submit" disabled={!editable} isLoading={state === 'saving'}>Save Context settings</Button>}
      </form>}
    </Card>
  </section>;
}
