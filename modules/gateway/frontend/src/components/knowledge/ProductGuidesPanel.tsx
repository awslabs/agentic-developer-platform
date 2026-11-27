import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { sourceLabel } from './sourceLabel';
import { GuideSection } from './GuideSection';
import { IndexedAt } from './IndexedAt';
import { getProductGuide, listProductGuides, type ProductGuide } from '@/services/knowledge';

export function ProductGuidesPanel({ productId, emptyState }: { productId: string; emptyState?: ReactNode }) {
  const [source, setSource] = useState('');
  const [guides, setGuides] = useState<ProductGuide[]>([]);
  const [coverage, setCoverage] = useState<ProductGuide['coverage'] | null>(null);
  const [selected, setSelected] = useState<ProductGuide | null>(null);
  const [loading, setLoading] = useState(true);
  const [sectionId, setSectionId] = useState('');
  const [reading, setReading] = useState(false);
  const [error, setError] = useState('');
  const [stale, setStale] = useState(false);
  const [revision, setRevision] = useState(0);
  const readRequest = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setReading(false);
    setGuides([]);
    setSource('');
    setCoverage(null);
    setSelected(null);
    setStale(false);
    setError('');
    void listProductGuides(productId, {}, controller.signal)
      .then(result => { if (!controller.signal.aborted) { setGuides(result.guides); setCoverage(result.coverage ?? null); } })
      .catch(() => { if (!controller.signal.aborted) { setGuides([]); setError('Guides unavailable. Retry to load this Product’s guides.'); } })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => { controller.abort(); readRequest.current?.abort(); };
  }, [productId, revision]);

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
      setSectionId(detail.sections[0]?.section_id ?? '');
    } catch {
      if (!controller.signal.aborted) setStale(true);
    } finally {
      if (!controller.signal.aborted) setReading(false);
    }
  }

  const sources = [...new Map(guides.map(guide => [guide.source_id, sourceLabel(guide.source_name || 'Repository')])).entries()];
  const visible = guides.filter(guide => !source || guide.source_id === source);

  return <section aria-label="Product guides">
    <Card>
      <div className="flex items-center justify-between gap-3">
        <div><h3 className="text-base font-semibold">Guides</h3>
          <p className="text-sm text-gray-600 dark:text-gray-400">Explore how this Product works, with explanations from its indexed sources.</p></div>
        <Button variant="ghost" size="sm" onClick={() => setRevision(current => current + 1)}>Refresh guides</Button>
      </div>
      {sources.length > 1 && <label className="mt-4 block text-sm font-medium">Repository
        <select className="ml-3 rounded border bg-white px-3 py-2 dark:bg-gray-800" value={source}
          onChange={event => { readRequest.current?.abort(); setReading(false); setSelected(null); setStale(false); setSource(event.target.value); }}>
          <option value="">All repositories</option>
          {sources.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select>
      </label>}
      {loading && <p role="status">Loading guides…</p>}
      {error && <p role="alert">{error}</p>}
      {!loading && coverage?.unavailable_stages?.length && <p role="status">Some guides could not be indexed. Showing the available guides.</p>}
      {!loading && !error && guides.length === 0 && <div><p>No guides have been indexed yet.</p>{emptyState}</div>}
      {!loading && visible.map(guide => <div key={guide.guide_id} className="mt-3 border-t pt-3">
        <Button type="button" variant="ghost" disabled={loading} onClick={() => void read(guide)}>{guide.sections[0]?.title || 'Read guide'}</Button>
        <p className="text-sm">{sourceLabel(guide.source_name || 'Repository')} · <IndexedAt value={guide.indexed_at} /></p>
        {guide.coverage.status !== 'complete' && <p className="text-sm">This guide covers part of the source.</p>}
      </div>)}
      {reading && <p role="status">Loading guide sections…</p>}
      {stale && <p role="alert">This guide changed or became unavailable. Refresh guides before reading.</p>}
      {selected && <div className="mt-6 grid items-start gap-6 lg:grid-cols-[16rem_minmax(0,1fr)]">
        <nav aria-label="Guide sections" className="max-h-[65vh] overflow-y-auto rounded-lg border p-3 lg:sticky lg:top-4">
          <h4 className="mb-2 font-semibold">In this guide</h4>
          {selected.sections.map(section => <button key={section.section_id} type="button"
            aria-current={sectionId === section.section_id ? 'location' : undefined}
            onClick={() => setSectionId(section.section_id)}
            className={`block w-full rounded px-3 py-2 text-left text-sm ${sectionId === section.section_id
              ? 'bg-blue-50 font-semibold text-blue-800 dark:bg-blue-950 dark:text-blue-200' : 'hover:bg-gray-100 dark:hover:bg-gray-800'}`}>
            {section.title}
          </button>)}
        </nav>
        <article aria-label="Guide sections" className="min-w-0">
          {selected.sections.filter(section => section.section_id === sectionId).map(section =>
            <GuideSection key={section.section_id} guide={selected} section={section} />)}
          <div className="mt-6 flex justify-between gap-3 border-t pt-4">
            {selected.sections.findIndex(section => section.section_id === sectionId) > 0
              ? <Button variant="secondary" onClick={() => setSectionId(selected.sections[selected.sections.findIndex(section => section.section_id === sectionId) - 1].section_id)}>Previous section</Button> : <span />}
            {selected.sections.findIndex(section => section.section_id === sectionId) < selected.sections.length - 1 &&
              <Button variant="secondary" onClick={() => setSectionId(selected.sections[selected.sections.findIndex(section => section.section_id === sectionId) + 1].section_id)}>Next section</Button>}
          </div>
        </article>
      </div>}
    </Card>
  </section>;
}
