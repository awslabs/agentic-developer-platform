import { useSearchParams } from 'react-router-dom';
import { Button } from '@/components/ui/Button';
import { ProductArchitecture } from './ProductArchitecture';
import { ProductKnowledge } from './ProductKnowledge';

/** Explore indexed outputs first; keep the existing source controls one click away. */
export function ProductKnowledgeWorkspace({ productId, projectId }: { productId: string; projectId: string }) {
  const [params, setParams] = useSearchParams();
  const requested = params.get('view');
  const view = requested === 'map' || requested === 'sources' ? requested : 'guides';
  return <div className="space-y-5">
    <nav aria-label="Knowledge views" className="flex flex-wrap gap-2">
      {([['guides', 'Guides'], ['map', 'Architecture'], ['sources', 'Sources']] as const).map(([value, label]) =>
        <Button key={value} variant={view === value ? 'primary' : 'secondary'} aria-pressed={view === value}
          onClick={() => setParams(previous => { const next = new URLSearchParams(previous); next.set('view', value); return next; })}>{label}</Button>)}
    </nav>
    {view === 'sources' ? <ProductKnowledge productId={productId} />
      : <ProductArchitecture productId={productId} projectId={projectId} embeddedView={view} />}
  </div>;
}
