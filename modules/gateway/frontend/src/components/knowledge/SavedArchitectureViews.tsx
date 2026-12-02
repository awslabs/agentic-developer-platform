import { useEffect, useState } from 'react';
import { Button } from '@/components/ui/Button';
import { deleteArchitectureView, listArchitectureViews, type ArchitectureView } from '@/services/knowledge';

export function SavedArchitectureViews({ productId, revision, onSelect }: {
  productId: string; revision: number; onSelect: (view: ArchitectureView | null) => void;
}) {
  const [views, setViews] = useState<ArchitectureView[]>([]);
  const [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [selected, setSelected] = useState('');
  const [removing, setRemoving] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    void listArchitectureViews(productId, controller.signal)
      .then(result => { if (!controller.signal.aborted) setViews(result); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [productId, revision, refresh]);
  const remove = async () => {
    setRemoving(true);
    try {
      await deleteArchitectureView(productId, selected);
      setSelected(''); onSelect(null); setRefresh(value => value + 1);
    } catch { setError(true); }
    finally { setRemoving(false); }
  };
  return <div className="mb-3 flex flex-wrap items-center gap-3 text-sm">
    <label>View <select aria-label="Saved architecture view" className="ml-2 rounded border p-2 dark:bg-gray-900" value={selected}
      onChange={event => { setSelected(event.target.value); onSelect(views.find(view => view.id === event.target.value) ?? null); }}>
      <option value="">Current architecture</option>
      {views.filter(view => view.product_id === productId).map(view => <option key={view.id} value={view.id}>{view.name}</option>)}
    </select></label>
    {selected && <Button variant="secondary" disabled={removing} onClick={() => void remove()}>Remove saved view</Button>}
    {error && <span role="alert">Saved views could not be updated. <button className="underline" onClick={() => setRefresh(value => value + 1)}>Retry</button></span>}
  </div>;
}
