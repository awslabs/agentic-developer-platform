import { useEffect, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Button } from '@/components/ui/Button';
import { askProductKnowledge, listProductGuides, type ProductAnswer, type ProductGuide } from '@/services/knowledge';
import { GuideSection, guideProse } from './GuideSection';
import { sourceLabel } from './sourceLabel';
import { sourceFileUrl } from './sourceFileUrl';

export function ProductKnowledgeAnswer({ productId }: { productId: string }) {
  const [open, setOpen] = useState(false);
  const [question, setQuestion] = useState('');
  const [source, setSource] = useState('');
  const [sources, setSources] = useState<ProductGuide[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<{ productId: string; answer: ProductAnswer; guides: ProductGuide[] } | null>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => {
    setResult(null); setQuestion(''); setSource(''); setSources([]); setError(''); setBusy(false); setOpen(false);
    return () => request.current?.abort();
  }, [productId]);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void listProductGuides(productId, {}, controller.signal)
      .then(value => { if (!controller.signal.aborted) setSources(value.guides); })
      .catch(() => { if (!controller.signal.aborted) setSources([]); });
    return () => controller.abort();
  }, [productId, open]);

  async function ask() {
    request.current?.abort();
    const controller = new AbortController(); request.current = controller;
    setBusy(true); setError(''); setResult(null);
    try {
      const [answer, guides] = await Promise.all([
        askProductKnowledge(productId, question.trim(), controller.signal, source ? [source] : []),
        listProductGuides(productId, {}, controller.signal).catch(() => ({ guides: [] })),
      ]);
      if (!controller.signal.aborted) setResult({ productId, answer, guides: guides.guides });
    } catch {
      if (!controller.signal.aborted) setError('Knowledge could not answer this question. Check source availability or try again.');
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  const current = result?.productId === productId ? result : null;
  const claims = current?.answer.sections.flatMap(section => section.claims) ?? [];
  const explanations = claims.filter(claim => ['guide', 'service', 'indexed_passage', 'repository_passage'].includes(claim.kind));
  const sourceMatches = claims.filter(claim => !['guide', 'service', 'indexed_passage', 'repository_passage'].includes(claim.kind));
  const searchUnavailable = current?.answer.coverage.missing_sources.includes('indexed_search') ?? false;
  const citedGuides = current?.guides.filter(guide => claims.some(claim =>
    claim.kind === 'guide' && claim.source_id === guide.source_id && claim.analyzed_revision === guide.analyzed_revision)) ?? [];
  function renderClaim(claim: typeof claims[number], index: number) {
    const guide = current?.guides.find(item => item.source_id === claim.source_id && item.analyzed_revision === claim.analyzed_revision
      && item.sections.some(section => guideProse(section).trim() === claim.text.trim()));
    const section = guide?.sections.find(item => guideProse(item).trim() === claim.text.trim());
    const sourceGuide = current?.guides.find(item => item.source_id === claim.source_id && item.analyzed_revision === claim.analyzed_revision);
    return <div key={`${claim.citation_id}:${index}`} className="border-t pt-4">
      {guide && section ? <GuideSection guide={guide} section={section} /> : <>
        {claim.kind === 'repository_passage' ? <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded bg-gray-100 p-3 text-sm dark:bg-gray-900">{claim.text}</pre>
          : <div className="live-markdown overflow-x-auto break-words text-sm leading-7"><ReactMarkdown skipHtml remarkPlugins={[remarkGfm]}
            components={{ img: () => null, a: ({ children }) => <span>{children}</span> }}>{claim.text}</ReactMarkdown></div>}
        {claim.kind === 'repository_passage' && <ul className="mt-3 text-sm">{claim.evidence.map((ref, refIndex) => {
          if (typeof ref.file !== 'string') return null;
          const line = typeof ref.first_line === 'number' ? ref.first_line : undefined;
          const url = sourceFileUrl(sourceGuide?.source_url, ref.file, claim.analyzed_revision, line);
          const label = `${ref.file}${line ? `:${line}` : ''}`;
          return <li key={refIndex}>{url ? <a href={url} target="_blank" rel="noopener noreferrer" className="text-blue-600 underline dark:text-blue-400">{label}</a> : label}</li>;
        })}</ul>}
        <p className="mt-3 break-all text-xs text-gray-500">{claim.kind === 'service' ? 'Service result' : 'Indexed source'} · revision {claim.analyzed_revision} · {claim.evidence.length} citation(s)</p>
      </>}
    </div>;
  }
  return <section aria-label="Ask Knowledge" className="mb-5">
    <Button variant="secondary" aria-expanded={open} onClick={() => setOpen(value => !value)}>Ask Knowledge</Button>
    {open && <div className="mt-3 rounded-lg border p-4">
      <form onSubmit={event => { event.preventDefault(); if (question.trim() && !busy) void ask(); }}>
        <label htmlFor="knowledge-question-source" className="block font-medium">Answer using</label>
        <select id="knowledge-question-source" value={source} disabled={busy}
          onChange={event => { setSource(event.target.value); setResult(null); setError(''); }}
          className="my-2 w-full rounded border px-3 py-2 dark:bg-gray-900">
          <option value="">All Product sources</option>
          {[...new Map(sources.map(guide => [guide.source_id, guide])).values()].map(guide =>
            <option key={guide.source_id} value={guide.source_id}>{sourceLabel(guide.source_name || 'Repository')}</option>)}
        </select>
        <label htmlFor="knowledge-question" className="block font-medium">What do you want to understand?</label>
        <textarea id="knowledge-question" value={question} onChange={event => setQuestion(event.target.value)} maxLength={4096}
          placeholder="Explain a workflow, find a calculation, or locate where to change behavior."
          className="my-3 min-h-20 w-full rounded border px-3 py-2 dark:bg-gray-900" />
        <Button type="submit" disabled={busy || !question.trim()}>{busy ? 'Finding evidence…' : 'Ask'}</Button>
      </form>
      {error && <p role="alert" className="mt-3">{error}</p>}
      {current && <article aria-label="Knowledge answer" className="mt-5 space-y-6">
        <h3 className="font-semibold">{searchUnavailable ? 'Related saved knowledge' : 'Answer from indexed evidence'}</h3>
        {searchUnavailable && <p role="status" className="rounded border p-3">
          Semantic repository search is unavailable. These saved guide and source excerpts may not answer all parts of your question.
          {' '}A platform administrator needs to restore search availability before a full repository search can run.
        </p>}
        {current.answer.coverage.status !== 'complete' && <p className="text-sm text-gray-600 dark:text-gray-400">This answer covers part of the available source material.</p>}
        {citedGuides.length > 0 && <div aria-label="Source freshness" className="rounded border p-3 text-sm">
          <p className="font-semibold">Check source freshness</p>
          <p>Compare the analyzed revision below with the commit you want to check. Current indexed evidence does not mean the latest repository branch has been analyzed.</p>
          <ul className="mt-2 space-y-2">{citedGuides.map(guide => <li key={`${guide.source_id}:${guide.analyzed_revision}`}>
            {sourceLabel(guide.source_name || guide.source_url || 'Repository')} — analyzed revision <code>{guide.analyzed_revision}</code>
            {guide.indexed_at && <>; indexed {guide.indexed_at}</>}
          </li>)}</ul>
          <p className="mt-2">Use the supporting source links to inspect that revision. If it differs from your change, this answer cannot confirm the change; refresh the repository in Knowledge and check its completed revision.</p>
        </div>}
        {!claims.length && <p>No supporting evidence was found. Try a component or workflow name.</p>}
        {(explanations.length ? explanations : claims).map(renderClaim)}
        {explanations.length > 0 && sourceMatches.length > 0 && <details className="rounded border p-3">
          <summary className="cursor-pointer font-medium">Additional source matches ({sourceMatches.length})</summary>
          <div className="mt-3 space-y-4">{sourceMatches.map(renderClaim)}</div>
        </details>}
      </article>}
    </div>}
  </section>;
}
