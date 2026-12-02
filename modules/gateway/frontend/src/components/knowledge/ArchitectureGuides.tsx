import { useEffect, useState } from 'react';
import { listProductGuides, type ProductGuide, type ProductMap } from '@/services/knowledge';
import { GuideSection, guideProse } from './GuideSection';

export function ArchitectureGuides({ productId, groups, directory, file, refreshKey = 0 }: {
  productId: string; groups: ProductMap['groups']; directory: string; file?: string; refreshKey?: number;
}) {
  const [result, setResult] = useState<{ productId: string; guides: ProductGuide[] } | null>(null);
  const [query, setQuery] = useState('');
  const [error, setError] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setResult(null); setQuery(''); setError(false);
    void listProductGuides(productId, {}, controller.signal)
      .then(value => { if (!controller.signal.aborted) setResult({ productId, guides: value.guides }); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [productId, refreshKey]);
  const guides = result?.productId === productId ? result.guides : [];
  const topics = guides.filter(guide => groups.some(group =>
    group.source_id === guide.asset_id && group.analyzed_revision === guide.analyzed_revision))
    .flatMap(guide => guide.sections.filter(section => !directory && !file || section.source_paths?.some(path =>
      file ? path === file : path.startsWith(directory + '/'))).map(section => ({ guide, section })));
  const visible = topics.filter(({ section }) => !query || `${section.title} ${guideProse(section)}`.toLowerCase().includes(query.toLowerCase()));
  return <section aria-label="Documented architecture" className="my-5 rounded-lg border border-blue-100 bg-blue-50/30 p-4 dark:border-blue-900 dark:bg-blue-950/20">
    <h3 className="text-base font-semibold">{file ? 'Documented behavior in this file' : directory ? 'How this module works' : 'Understand the system'}</h3>
    <p className="mt-1 text-sm text-gray-600 dark:text-gray-400">Read responsibilities and workflows, then use the source links and code map to investigate a change.</p>
    {error ? <p role="status" className="mt-3 text-sm">Explanations could not be loaded. Refresh the map to retry.</p>
      : !result ? <p className="mt-3 text-sm">Loading source-backed explanations…</p>
        : !topics.length ? <p className="mt-3 text-sm">No current guide explains this {file ? 'file' : 'area'} yet. The source inventory below remains available.</p>
          : <>
            {topics.length > 4 && <input aria-label="Find an architecture topic" placeholder="Find a workflow, feature or component"
              value={query} onChange={event => setQuery(event.target.value)} className="my-3 w-full rounded border px-3 py-2 text-sm dark:bg-gray-900" />}
            <div className="mt-3 space-y-2">{visible.map(({ guide, section }) => <details key={`${guide.guide_id}:${section.section_id}`}
              className="rounded border bg-white p-3 dark:border-gray-700 dark:bg-gray-800">
              <summary className="cursor-pointer text-sm font-medium">{section.title}</summary>
              <div className="mt-4"><GuideSection guide={guide} section={section} /></div>
            </details>)}</div>
            {!visible.length && <p className="mt-3 text-sm">No matching topic. Try a component or workflow name.</p>}
          </>}
  </section>;
}
