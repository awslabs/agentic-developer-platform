import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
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
    <main className="mx-auto max-w-4xl min-w-0 space-y-6 p-4 sm:p-8">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-bold">Products</h1>
        <Link className="rounded bg-primary-600 px-4 py-2 text-white" to="/products/new">Create product</Link>
      </header>
      {error && <div role="alert">Could not load products. <button className="underline" onClick={() => void load()}>Try again</button></div>}
      {!loading && !error && items.length === 0 && <p>No products yet. Create your first product.</p>}
      <ul className="space-y-3">
        {items.map((item) => <li key={item.id} className="rounded-lg border p-4">
          <Link className="font-semibold underline" to={productPath(item.id, item.project_ids[0])}>{item.name}</Link>
        </li>)}
      </ul>
      {loading && <p role="status">Loading products…</p>}
      {cursor && !loading && <button className="underline" onClick={() => void load(cursor)}>Load more</button>}
    </main>
  );
}
