import { useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/Button';
import { getProductTrace, type ProductTrace } from '@/services/knowledge';

export function ProductComponentTrace({ productId, target, sourceId, revision }: {
  productId: string; target: string; sourceId: string; revision: string;
}) {
  const [result, setResult] = useState<ProductTrace | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const generation = useRef(0);
  useEffect(() => {
    generation.current += 1;
    setResult(null);
    setError('');
    setBusy(false);
    return () => { generation.current += 1; };
  }, [productId, target, sourceId, revision]);

  async function trace() {
    const request = ++generation.current;
    setBusy(true);
    setResult(null);
    setError('');
    try {
      const value = await getProductTrace(productId, target, sourceId);
      if (request !== generation.current) return;
      if (value.paths.some(path => path.entities.some(entity => entity.source_revision !== revision))) {
        setError('This repository has been reindexed. Refresh the map before tracing calls.');
      } else setResult(value);
    } catch {
      if (request === generation.current) setError('Calls could not be traced. Refresh the map and try again.');
    } finally {
      if (request === generation.current) setBusy(false);
    }
  }

  return <section aria-label="Call trace" className="mt-4 space-y-2">
    <Button variant="secondary" disabled={busy} onClick={() => void trace()}>{busy ? 'Tracing calls…' : 'Trace calls'}</Button>
    {error && <p role="alert">{error}</p>}
    {result && <>
      <p className="text-sm">Calls found in the indexed code. Runtime behavior may include other paths.</p>
      {result.status === 'not_found' && <p>This component is no longer in the current index. Refresh the map.</p>}
      {(result.status === 'partial' || result.truncated) && <p role="status">Some paths are incomplete. Showing the calls we could verify.</p>}
      {result.paths.map((path, index) => <ol key={index} className="list-decimal space-y-1 pl-5">
        {path.entities.map(entity => <li key={entity.record_id} className="break-words">
          {entity.payload.name || entity.payload.file || 'Component'}
          {entity.payload.name && <span className="block text-sm text-gray-500">{entity.payload.file}{entity.payload.line ? `:${entity.payload.line}` : ''}</span>}
        </li>)}
      </ol>)}
    </>}
  </section>;
}
