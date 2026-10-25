import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import './productWorkspace.css';
import { listProducts, productPath, type ProductSummary } from '@/services/products';

export default function ProductsList() {
  const [items, setItems] = useState<ProductSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);

  async function load(next?: string) {
    setLoading(true);
    setError(false);
    try {
      const page = await listProducts(next);
      setItems((previous) => next ? [...previous, ...page.items] : page.items);
      setCursor(page.next_cursor);
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { void load(); }, []);

  return (
    <main className="product-workspace space-y-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div><p className="product-eyebrow">Your workspace</p><h1>Products</h1><p className="product-muted mt-2">Your people, tools and delivery context, together.</p></div>
        <Link className="rounded bg-primary-600 px-4 py-2 text-white" to="/products/new">Create product</Link>
      </header>
      {error && <div role="alert">Could not load products. <button className="underline" onClick={() => void load()}>Try again</button></div>}
      {!loading && !error && items.length === 0 && <p>No products yet. Create your first product.</p>}
      {items.length > 0 && <div className="overflow-x-auto rounded-xl border bg-white"><table className="w-full text-left text-sm">
        <thead className="border-b bg-slate-50 text-xs text-slate-500"><tr><th className="p-4">Product</th><th className="p-4">Team</th><th className="p-4">Delivery scopes</th><th className="p-4">Status</th></tr></thead>
        <tbody>{items.map(item => <tr key={item.id} className="border-b last:border-0">
          <td className="p-4"><Link className="font-semibold text-blue-700 hover:underline" to={productPath(item.id, item.project_ids[0])}>{item.name}</Link></td>
          <td className="p-4">{item.team?.name ?? 'Not assigned'}</td><td className="p-4">{item.project_ids.length}</td><td className="p-4 capitalize">{item.lifecycle_status ?? 'Saved'}</td>
        </tr>)}</tbody>
      </table></div>}
      {loading && <p role="status">Loading products…</p>}
      {cursor && !loading && <button className="underline" onClick={() => void load(cursor)}>Load more</button>}
    </main>
  );
}
