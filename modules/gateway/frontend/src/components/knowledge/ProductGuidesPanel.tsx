import { useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { Input } from '@/components/ui/Input';
import { getProductGuide, listProductGuides, type ProductGuide } from '@/services/knowledge';

export function ProductGuidesPanel({ productId }: { productId: string }) {
  const [filters, setFilters] = useState({ source: '', role: '', objective: '' });
  const [applied, setApplied] = useState(filters);
  const [guides, setGuides] = useState<ProductGuide[]>([]);
  const [coverage, setCoverage] = useState<ProductGuide['coverage'] | null>(null);
  const [selected, setSelected] = useState<ProductGuide | null>(null);
  const [loading, setLoading] = useState(true);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState('');
  const [stale, setStale] = useState(false);
  const [revision, setRevision] = useState(0);
  const readRequest = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setGuides([]);
    setCoverage(null);
    setSelected(null);
    setStale(false);
    setError('');
    void listProductGuides(productId, applied, controller.signal)
      .then(result => { if (!controller.signal.aborted) { setGuides(result.guides); setCoverage(result.coverage ?? null); } })
      .catch(() => { if (!controller.signal.aborted) { setGuides([]); setError('Guides unavailable. Retry to load this Product’s guides.'); } })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => { controller.abort(); readRequest.current?.abort(); };
  }, [productId, applied, revision]);

  async function read(guide: ProductGuide) {
    readRequest.current?.abort();
    const controller = new AbortController();
    readRequest.current = controller;
    setReading(true);
    setSelected(null);
    setStale(false);
    try {
      const detail = await getProductGuide(productId, guide.guide_id, controller.signal);
      if (controller.signal.aborted) return;
      if (detail.analyzed_revision !== guide.analyzed_revision) {
        setStale(true);
        return;
      }
      setSelected(detail);
    } catch {
      if (!controller.signal.aborted) setStale(true);
    } finally {
      if (!controller.signal.aborted) setReading(false);
    }
  }

  return <section aria-label="Product guides">
    <Card>
      <div className="flex items-center justify-between gap-3">
        <div><h3 className="text-base font-semibold">Guides</h3>
          <p className="text-sm text-gray-600 dark:text-gray-400">Source-backed sections for this Product. Generated prose is not authoritative without its citations.</p></div>
        <Button variant="ghost" size="sm" onClick={() => setRevision(current => current + 1)}>Refresh guides</Button>
      </div>
      <form className="mt-4 flex flex-wrap gap-3" onSubmit={event => { event.preventDefault(); setApplied({ ...filters }); }}>
        <Input aria-label="Guide source" placeholder="Source ID" value={filters.source} onChange={event => setFilters({ ...filters, source: event.target.value })} />
        <Input aria-label="Guide role" placeholder="Role" value={filters.role} onChange={event => setFilters({ ...filters, role: event.target.value })} />
        <Input aria-label="Guide objective" placeholder="Objective" value={filters.objective} onChange={event => setFilters({ ...filters, objective: event.target.value })} />
        <Button type="submit" variant="secondary">Filter guides</Button>
      </form>
      {loading && <p role="status">Loading guides…</p>}
      {error && <p role="alert">{error}</p>}
      {!loading && coverage?.unavailable_stages?.length && <p role="status">Partial guide coverage: {coverage.unavailable_stages.join(', ')} unavailable. Source search and available sections remain usable.</p>}
      {!loading && !error && guides.length === 0 && <p>No source-backed guides are available for these filters.</p>}
      {!loading && guides.map(guide => <div key={guide.guide_id} className="mt-3 border-t pt-3">
        <Button type="button" variant="ghost" disabled={loading} onClick={() => void read(guide)}>{guide.sections[0]?.title || 'Read guide'}</Button>
        <p className="text-sm">Source {guide.source_id}; analyzed revision {guide.analyzed_revision}; producer {guide.producer_version}</p>
        {guide.coverage.status !== 'complete' && <p>Partial coverage: {guide.coverage.omitted_uncited_sections ?? 0} uncited sections omitted{guide.coverage.truncated ? '; results truncated' : ''}.</p>}
      </div>)}
      {reading && <p role="status">Loading guide sections…</p>}
      {stale && <p role="alert">This guide changed or became unavailable. Refresh guides before reading.</p>}
      {selected && <article aria-label="Guide sections" className="mt-4 space-y-4">
        {selected.sections.map(section => <section key={section.section_id}>
          <h4 className="font-semibold">{section.title}</h4>
          <p className="whitespace-pre-wrap">{section.body}</p>
          <p className="text-sm">Source revision {section.source_revision}; {section.citations.length} versioned citation(s).</p>
          <ol>{section.citations.map((citation, index) => <li key={`${citation.version_id}:${index}`} className="text-sm">
            {section.source_paths?.[index] || 'Source artifact'}: evidence version {citation.version_id}, bytes {citation.start}–{citation.end}
          </li>)}</ol>
        </section>)}
      </article>}
    </Card>
  </section>;
}
