import { useEffect, useRef, useState } from 'react';
import { apiClient } from '@/services/api';
import { validateGitlabDestination } from '@/services/gitlabSso';
import { Button } from '@/components/ui';
import ProductGitlabAutomation from './ProductGitlabAutomation';

interface Home {
  status: 'disabled' | 'preparing' | 'ready' | 'error' | 'unavailable' | 'archived';
  message: string;
  can_create?: boolean;
}

export default function ProductGitlabHome({ productId, onBrowse, onCreate, disabled = false, compact = false }: { productId: string; onBrowse?: () => void; onCreate?: () => void; disabled?: boolean; compact?: boolean }) {
  const [home, setHome] = useState<Home | null>(null);
  const [error, setError] = useState('');
  const [opening, setOpening] = useState(false);
  const active = useRef(true);

  useEffect(() => {
    let cancelled = false;
    active.current = true;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const value = await apiClient.get<Home>(`/v1/products/${encodeURIComponent(productId)}/gitlab`);
        if (cancelled) return;
        setHome(value);
        setError('');
        if (value.status === 'preparing' || value.status === 'error') timer = setTimeout(() => void refresh(), 10000);
      } catch {
        if (!cancelled) setError('GitLab home is temporarily unavailable.');
      }
    };
    setHome(null);
    void refresh();
    return () => { cancelled = true; active.current = false; clearTimeout(timer); };
  }, [productId]);

  const open = async () => {
    setOpening(true);
    setError('');
    try {
      const handoff = await apiClient.post<{ redirect_url?: string; message?: string }>(`/v1/products/${encodeURIComponent(productId)}/gitlab/launch`);
      if (!active.current) return;
      if (!handoff.redirect_url) throw new Error(handoff.message || 'GitLab access is being prepared. Please try again shortly.');
      const destination = validateGitlabDestination(handoff.redirect_url);
      window.location.assign(destination);
    } catch (reason) {
      if (!active.current) return;
      setError(reason instanceof Error ? reason.message : 'GitLab sign-in is temporarily unavailable.');
      setOpening(false);
    }
  };

  if (onBrowse) return <section aria-label="Product GitLab space" className="space-y-3">
    <p>This product has its own ADP GitLab space, shared with the product team.</p>
    {home?.status !== 'ready' && <p role="status">{home?.message ?? 'Checking your Product’s GitLab space…'}</p>}
    {error && <p role="alert">{error}</p>}
    <div className="flex flex-wrap gap-2">
      <Button disabled={disabled || opening || home?.status !== 'ready'} onClick={onBrowse}>Add existing repository</Button>
      <Button variant="secondary" disabled={disabled || opening || !home?.can_create || !onCreate} onClick={onCreate}>Create repository</Button>
    </div>
    {home?.status === 'ready' && !home.can_create && <p className="product-muted">Your team role can browse repositories. A team member or lead can create one.</p>}
    <p className="product-muted">New repositories are private, shared with your product team, and added to Profile automatically.</p>
  </section>;

  if (home?.status === 'disabled') return null;
  const launch = <Button variant={compact ? 'secondary' : undefined} disabled={opening || home?.status !== 'ready'} onClick={() => void open()}>
    {opening ? 'Opening GitLab…' : compact ? 'Open GitLab' : 'Open GitLab home'}
  </Button>;
  if (compact) return <div className="space-y-2">
    {launch}
    {home?.status !== 'ready' && <p role="status" className="product-muted">{home?.message ?? 'Checking your Product’s GitLab home…'}</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
  return <section className="blueprint-card product-card space-y-3" aria-label="Product GitLab home">
    <h2>GitLab home</h2>
    <ProductGitlabAutomation key={productId} productId={productId} />
    <p className="product-muted">{home?.message ?? 'Checking your Product’s GitLab home…'}</p>
    {error && <p role="alert">{error}</p>}
    {launch}
  </section>;
}
