import { useEffect, useRef, useState } from 'react';
import { getOnboarding, getProduct, listProductChanges, productReceipt, saveFinancialsStep, setFinancialsApplicabilityStep, startOnboarding, type FinancialAllocation, type RecordReference, type OnboardingSession, type ProductProfile } from '@/services/products';

type Props = { productId: string; projectId: string; revision: number; userId: string; orgId: string };

const blankAllocation = () => ({ name: '', amount: '', currency: 'USD', category: 'ai' as FinancialAllocation['category'], period_start: '', period_end: '' });

export default function ProductOnboarding({ productId, projectId, revision, userId, orgId }: Props) {
  const storageKey = `product-onboarding:${orgId}:${userId}:${productId}:${projectId}`;
  const receiptKey = `${storageKey}:receipt`;
  const scopeRef = useRef(storageKey);
  scopeRef.current = storageKey;
  const [loadedKey, setLoadedKey] = useState('');
  const [session, setSession] = useState<OnboardingSession | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [profile, setProfile] = useState<ProductProfile | null>(null);
  const [targetRevision, setTargetRevision] = useState('');
  const [initiative, setInitiative] = useState('');
  const [releaseDate, setReleaseDate] = useState('');
  const [applicabilityReason, setApplicabilityReason] = useState('');
  const [allocation, setAllocation] = useState(blankAllocation);

  useEffect(() => {
    const sessionId = sessionStorage.getItem(storageKey);
    let active = true;
    setSession(null);
    setProfile(null);
    setTargetRevision('');
    setInitiative('');
    setReleaseDate('');
    setApplicabilityReason('');
    setAllocation(blankAllocation());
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

  useEffect(() => {
    if (!session || loadedKey !== storageKey) return;
    let active = true;
    void Promise.all([getProduct(productId, projectId), listProductChanges(productId, projectId)]).then(([current, changes]) => {
      if (!active) return;
      setProfile(current);
      setTargetRevision(changes.items[0]?.event_id ?? '');
      setInitiative(current.configuration?.financials?.initiatives?.[0] ? JSON.stringify(current.configuration.financials.initiatives[0]) : '');
      setReleaseDate(current.configuration?.financials?.release_target_date ?? '');
      const savedAllocation = current.configuration?.financials?.allocations?.[0];
      if (savedAllocation) setAllocation({ name: savedAllocation.name, amount: savedAllocation.amount.amount,
        currency: savedAllocation.amount.currency, category: savedAllocation.category,
        period_start: savedAllocation.period_start, period_end: savedAllocation.period_end });
      else setAllocation(blankAllocation());
    }).catch(() => { if (active) setError('Could not read Financials. Retry after checking your connection.'); });
    return () => { active = false; };
  }, [session?.id, loadedKey, storageKey, productId, projectId]);

  async function saveFinancials(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!session || !profile || !targetRevision || loading) return;
    setLoading(true);
    setError('');
    const previous = profile.configuration?.financials ?? {};
    const entry: FinancialAllocation = {
      id: previous.allocations?.[0]?.id ?? productReceipt(), name: allocation.name,
      target_ref: { tenant_id: profile.tenant_id, project_id: projectId, source_connection_id: 'adp.profile',
        record_type: 'product', record_id: productId, record_revision: targetRevision },
      amount: { amount: allocation.amount, currency: allocation.currency }, category: allocation.category,
      period_start: allocation.period_start, period_end: allocation.period_end, approval_status: 'proposed',
      owner_ref: { kind: 'user', id: profile.project?.owner_user_id ?? profile.product.owner_ref.id },
    };
    const selectedInitiative = initiative ? JSON.parse(initiative) as RecordReference : undefined;
    try {
      const updated = await saveFinancialsStep(productId, projectId, session.id, session.revision,
        { ...previous, allocations: [entry, ...(previous.allocations?.slice(1) ?? [])],
          initiatives: selectedInitiative ? [selectedInitiative] : [],
          release_target_date: releaseDate || undefined });
      const confirmed = await getProduct(productId, projectId);
      if (scopeRef.current !== storageKey) return;
      setProfile(confirmed);
      setSession(updated);
    } catch {
      if (scopeRef.current !== storageKey) return;
      setError('Financials could not be confirmed. Read the latest Profile before retrying.');
    } finally {
      if (scopeRef.current === storageKey) setLoading(false);
    }
  }

  async function chooseApplicability(action: 'later' | 'not_applicable') {
    if (!session || loading || (action === 'not_applicable' && !applicabilityReason.trim())) return;
    setLoading(true);
    setError('');
    try {
      const updated = await setFinancialsApplicabilityStep(productId, projectId, session.id, session.revision, action,
        applicabilityReason.trim() || 'Deferred for later.');
      const confirmed = await getProduct(productId, projectId);
      if (scopeRef.current !== storageKey) return;
      setProfile(confirmed);
      setSession(updated);
    } catch {
      if (scopeRef.current !== storageKey) return;
      setError('Could not save applicability. Check your access and mandatory checks, then retry.');
    } finally {
      if (scopeRef.current === storageKey) setLoading(false);
    }
  }

  async function resume() {
    if (loading) return;
    setLoading(true);
    setError('');
    const receipt = sessionStorage.getItem(receiptKey) ?? productReceipt();
    sessionStorage.setItem(receiptKey, receipt);
    try {
      const started = await startOnboarding(productId, projectId, revision, receipt);
      const saved = await getOnboarding(productId, projectId, started.id);
      if (scopeRef.current !== storageKey) return;
      sessionStorage.setItem(storageKey, saved.id);
      sessionStorage.removeItem(receiptKey);
      setSession(saved);
      setLoadedKey(storageKey);
    } catch {
      if (scopeRef.current !== storageKey) return;
      setError('Could not confirm the session. Check your connection, then retry with the same request.');
    } finally {
      if (scopeRef.current === storageKey) setLoading(false);
    }
  }

  const saved = loadedKey === storageKey ? session : null;
  const initiatives = (profile?.provenance ?? []).filter((proof) => proof.state === 'accepted'
    && proof.paths.includes('/configuration/financials/initiatives') && proof.observed_at && Date.parse(proof.observed_at) <= Date.now()
    && proof.stale_after && Date.parse(proof.stale_after) > Date.now())
    .flatMap((proof) => (proof.method === 'connector' ? proof.source_refs
      : proof.method === 'manual' ? profile?.configuration?.financials?.initiatives ?? [] : [])
      .filter((ref) => ref.record_type === 'initiative' && ref.project_id === projectId));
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
    {saved && <div className="space-y-2">
      <label>Applicability reason <input value={applicabilityReason} onChange={(event) => setApplicabilityReason(event.target.value)} /></label>
      <button type="button" disabled={loading} onClick={() => void chooseApplicability('later')}>Financials Later</button>
      <button type="button" disabled={loading || !applicabilityReason.trim()} onClick={() => void chooseApplicability('not_applicable')}>Financials Not Applicable</button>
    </div>}
    {saved && profile && targetRevision && <form onSubmit={(event) => void saveFinancials(event)} aria-label="Financials" className="space-y-2">
      <h3>Financials · proposed plan</h3>
      <p>Product: {profile.product.name} · Owner: {profile.project?.owner_user_id ?? profile.product.owner_ref.id}</p>
      <label>Name <input required value={allocation.name} onChange={(event) => setAllocation({ ...allocation, name: event.target.value })} /></label>
      <label>Amount <input required inputMode="decimal" value={allocation.amount} onChange={(event) => setAllocation({ ...allocation, amount: event.target.value })} /></label>
      <label>Currency <input required maxLength={3} value={allocation.currency} onChange={(event) => setAllocation({ ...allocation, currency: event.target.value })} /></label>
      <label>Category <select value={allocation.category} onChange={(event) => setAllocation({ ...allocation, category: event.target.value as FinancialAllocation['category'] })}><option value="ai">AI</option><option value="cloud">Cloud</option><option value="other">Other</option></select></label>
      <label>Period start <input type="date" required value={allocation.period_start} onChange={(event) => setAllocation({ ...allocation, period_start: event.target.value })} /></label>
      <label>Period end <input type="date" required value={allocation.period_end} onChange={(event) => setAllocation({ ...allocation, period_end: event.target.value })} /></label>
      <label>Existing Initiative <select value={initiative} onChange={(event) => setInitiative(event.target.value)}>
        <option value="">None</option>
        {initiatives.map((reference) => <option key={JSON.stringify(reference)} value={JSON.stringify(reference)}>{reference.record_id}</option>)}
      </select></label>
      <label>Release target date <input type="date" value={releaseDate} onChange={(event) => setReleaseDate(event.target.value)} /></label>
      <button type="submit" disabled={loading}>Save proposed allocation</button>
      {profile.configuration?.financials?.initiatives?.map((ref) => <p key={JSON.stringify(ref)}>Initiative: {ref.record_id}</p>)}
      {profile.configuration?.financials?.release_target_date && <p>Release target: {profile.configuration.financials.release_target_date}</p>}
      {profile.configuration?.financials?.allocations?.map((entry) => <p key={entry.id}>{entry.name}: {entry.amount.amount} {entry.amount.currency} · {entry.period_start}–{entry.period_end} · {entry.category} · {entry.approval_status}</p>)}
    </form>}
  </section>;
}
