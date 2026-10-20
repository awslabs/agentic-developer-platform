import { useEffect, useState } from 'react';
import { getOnboarding, productReceipt, startOnboarding, type OnboardingSession } from '@/services/products';

type Props = { productId: string; projectId: string; revision: number; userId: string; orgId: string };

export default function ProductOnboarding({ productId, projectId, revision, userId, orgId }: Props) {
  const storageKey = `product-onboarding:${orgId}:${userId}:${productId}:${projectId}`;
  const receiptKey = `${storageKey}:receipt`;
  const [loadedKey, setLoadedKey] = useState('');
  const [session, setSession] = useState<OnboardingSession | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    const sessionId = sessionStorage.getItem(storageKey);
    let active = true;
    setSession(null);
    setLoadedKey('');
    if (sessionId) {
      void getOnboarding(productId, projectId, sessionId).then((saved) => {
        if (active) { setSession(saved); setLoadedKey(storageKey); }
      }).catch(() => {
        if (active) { sessionStorage.removeItem(storageKey); setLoadedKey(storageKey); }
      });
    } else {
      setLoadedKey(storageKey);
    }
    return () => { active = false; };
  }, [storageKey, productId, projectId]);

  async function resume() {
    if (loading) return;
    setLoading(true);
    setError('');
    const receipt = sessionStorage.getItem(receiptKey) ?? productReceipt();
    sessionStorage.setItem(receiptKey, receipt);
    try {
      const started = await startOnboarding(productId, projectId, revision, receipt);
      const saved = await getOnboarding(productId, projectId, started.id);
      sessionStorage.setItem(storageKey, saved.id);
      sessionStorage.removeItem(receiptKey);
      setSession(saved);
      setLoadedKey(storageKey);
    } catch {
      setError('Could not confirm the session. Check your connection, then retry with the same request.');
    } finally {
      setLoading(false);
    }
  }

  const saved = loadedKey === storageKey ? session : null;
  const maturity = saved && ({ saved: 'Saved', getting_started: 'Getting Started', advanced: 'Advanced', pro: 'Pro' }[saved.progress.maturity] ?? saved.progress.maturity);
  return <section aria-label="Product onboarding" className="space-y-3 rounded-lg border p-4">
    <h2 className="text-xl font-semibold">Onboarding</h2>
    <button type="button" className="rounded bg-primary-600 px-4 py-2 text-white disabled:opacity-50" disabled={loading} onClick={() => void resume()}>
      {loading ? 'Checking saved session…' : 'Start or resume onboarding'}
    </button>
    {error && <p role="alert">{error}</p>}
    {saved && <div role="status">
      <p>Session {saved.id} · Revision {saved.revision} · {saved.state}</p>
      <p>{saved.progress.completed}/{saved.progress.applicable} checks · {saved.progress.percentage}% · {maturity}</p>
      <ul>{(['information', 'basic', 'advanced', 'financials'] as const).map((name) =>
        <li key={name}>{name}: {saved.steps[name]?.status ?? 'not_started'}</li>)}</ul>
    </div>}
  </section>;
}
