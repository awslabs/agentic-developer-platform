import { useState } from 'react';
import { Button } from '@/components/ui/Button';
import { getProductDiffImpact, type ProductDiffImpact } from '@/services/knowledge';

export function ProductImpactPanel({ productId }: { productId: string }) {
  const [source, setSource] = useState('');
  const [base, setBase] = useState('');
  const [head, setHead] = useState('');
  const [diff, setDiff] = useState('');
  const [result, setResult] = useState<ProductDiffImpact | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function analyze(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setResult(null);
    setError('');
    setBusy(true);
    try {
      const response = await getProductDiffImpact(productId, {
        source_binding_id: source.trim(), base_revision: base.trim(), head_revision: head.trim(), diff,
      });
      setResult(response);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Impact is unavailable. Please retry.');
    } finally {
      setBusy(false);
    }
  }

  return <section aria-label="Impact" className="rounded-lg border p-4 space-y-3">
    <h3 className="font-semibold">Impact</h3>
    <p>Inspect a pinned source diff. Suggested tests are advisory; incomplete coverage does not mean no impact.</p>
    <form onSubmit={event => void analyze(event)} className="grid gap-2">
      <label>Source binding ID<input className="w-full border rounded p-2" required disabled={busy} value={source} onChange={event => { setSource(event.target.value); setResult(null); }} /></label>
      <label>Base revision<input className="w-full border rounded p-2" required disabled={busy} value={base} onChange={event => { setBase(event.target.value); setResult(null); }} /></label>
      <label>Head revision<input className="w-full border rounded p-2" required disabled={busy} value={head} onChange={event => { setHead(event.target.value); setResult(null); }} /></label>
      <label>Unified diff<textarea className="w-full border rounded p-2 font-mono" rows={5} required disabled={busy} value={diff} onChange={event => { setDiff(event.target.value); setResult(null); }} /></label>
      <Button type="submit" disabled={busy || new TextEncoder().encode(diff).length > 32768}>Analyze impact</Button>
    </form>
    {error && <p role="alert">{error}</p>}
    {result && <div aria-label="Impact results" className="space-y-3">
      <p>Base {result.base_revision}; head {result.head_revision}. Coverage: {result.coverage.test_coverage}; dynamic calls {result.coverage.dynamic_calls}; unresolved changes {result.coverage.unresolved_changes}{result.truncated ? '; results truncated' : ''}.</p>
      <h4 className="font-semibold">Affected dependencies</h4>
      <ul>{result.affected.map((item, index) => <li key={`${item.record_id}:${index}`}>{item.file} ({item.source_revision}) {item.reason || 'dependency'}; {item.evidence_refs?.map(span => `${span.start}–${span.end}`).join(', ')}</li>)}</ul>
      <h4 className="font-semibold">Candidate tests (advisory only)</h4>
      <ul>{result.candidate_tests.map((item, index) => <li key={`${item.file}:${index}`}>{item.file} ({item.source_revision}) — {item.reason}; {item.evidence_refs?.map(span => `${span.start}–${span.end}`).join(', ')}</li>)}</ul>
      <h4 className="font-semibold">Unresolved changes</h4>
      <ul>{result.omissions.map((item, index) => <li key={index}>{item.old_path || item.new_path || 'Source'}: {item.status} — {item.reason}</li>)}</ul>
    </div>}
  </section>;
}
