import { useEffect, useState } from 'react';
import { productReceipt, type RecordReference } from '@/services/products';
import type { WellArchitectedConfiguration } from '@/services/l5Services';
import { scopedReference } from './wellArchitectedProvider';

export interface ReviewRequestReceipt {
  scope: string; key: string; bindingId: string; configurationRevision: number; sources: RecordReference[];
  state: 'pending' | 'confirmed' | 'rejected'; runId?: string;
}

export default function useWellArchitectedRunReceipt(configuration: WellArchitectedConfiguration) {
  const owner = (configuration.scope as typeof configuration.scope & { owner_id?: string }).owner_id;
  const { tenant_id: tenant, product_id: product, project_id: project, relationship_revision: relationship } = configuration.scope;
  const scope = JSON.stringify([tenant, product, project, 'well_architected', configuration.configuration_id, owner, relationship]);
  const storageKey = owner?.trim() ? `adp:wa-review-request:${scope}` : null;
  const [saved, setSaved] = useState<{ scope: string; receipt: ReviewRequestReceipt | null; error: string }>();
  useEffect(() => {
    try {
      if (!storageKey) throw new Error('Reload the configuration with its current owner before starting a review.');
      const raw = sessionStorage.getItem(storageKey);
      const receipt = raw ? JSON.parse(raw) as ReviewRequestReceipt : null;
      if (receipt && (receipt.scope !== scope || !/^[A-Za-z0-9_-]{16,128}$/.test(receipt.key)
        || typeof receipt.bindingId !== 'string' || !receipt.bindingId
        || !Number.isInteger(receipt.configurationRevision) || receipt.configurationRevision < 1
        || !['pending', 'confirmed', 'rejected'].includes(receipt.state)
        || !Array.isArray(receipt.sources) || !receipt.sources.length
        || receipt.sources.some(ref => !scopedReference(ref, tenant, project))
        || (receipt.state === 'confirmed' && (typeof receipt.runId !== 'string' || !receipt.runId)))) {
        throw new Error('The original review receipt could not be verified. Have the service operator inspect it before starting another review.');
      }
      setSaved({ scope, receipt, error: '' });
    } catch (error) {
      setSaved({ scope, receipt: null, error: error instanceof Error ? error.message : 'The original review receipt is unavailable.' });
    }
  }, [scope, storageKey, tenant, project]);

  const receipt = saved?.scope === scope ? saved.receipt : null;
  const ready = Boolean(storageKey && saved?.scope === scope && !saved.error);
  const pending = receipt?.state === 'pending';
  function retain(value: ReviewRequestReceipt) {
    if (!storageKey || value.scope !== scope) throw new Error('The current owner review scope is unavailable.');
    // Keep the exact request before admission, including after a lost response.
    sessionStorage.setItem(`${storageKey}:${value.key}`, JSON.stringify(value));
    sessionStorage.setItem(storageKey, JSON.stringify(value));
    setSaved({ scope, receipt: value, error: '' });
  }
  function prepare(bindingId: string): ReviewRequestReceipt {
    if (!ready || pending) throw new Error('Resolve the original review request before starting another.');
    const next: ReviewRequestReceipt = { scope, key: productReceipt(), bindingId,
      configurationRevision: configuration.revision,
      sources: structuredClone(configuration.settings.source_refs), state: 'pending' };
    retain(next);
    return next;
  }
  return { receipt, ready, pending, prepare, retain, error: saved?.scope === scope ? saved.error : '' };
}
