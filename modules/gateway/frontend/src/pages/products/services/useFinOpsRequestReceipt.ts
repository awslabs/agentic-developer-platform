import { useEffect, useState } from 'react';
import { productReceipt, type RecordReference } from '@/services/products';
import type { BindingRequest, FinOpsConfiguration, FinOpsRunInput } from '@/services/l5Services';

export interface FinOpsRequestReceipt<T> {
  scope: string; key: string; input: T; state: 'pending' | 'confirmed' | 'rejected'; resourceId?: string;
}

const referenceValid = (value: RecordReference | undefined, configuration: FinOpsConfiguration) => Boolean(value
  && value.tenant_id === configuration.scope.tenant_id && value.project_id === configuration.scope.project_id
  && value.source_connection_id && value.record_type && value.record_id && value.record_revision);

export default function useFinOpsRequestReceipt<T extends FinOpsRunInput | BindingRequest>(
  configuration: FinOpsConfiguration | null, kind: 'inquiry' | 'setup',
) {
  const scope = configuration ? JSON.stringify([configuration.scope.tenant_id, configuration.scope.product_id,
    configuration.scope.project_id, 'finops', configuration.configuration_id, configuration.scope.owner_id,
    configuration.scope.relationship_revision, kind]) : '';
  const storageKey = configuration?.scope.owner_id?.trim() ? `adp:finops-request:${scope}` : null;
  const [saved, setSaved] = useState<{ scope: string; receipt: FinOpsRequestReceipt<T> | null; error: string }>();
  useEffect(() => {
    if (!configuration) return;
    try {
      if (!storageKey) throw new Error('Refresh the configuration with its current owner before starting a request.');
      const raw = sessionStorage.getItem(storageKey);
      const receipt = raw ? JSON.parse(raw) as FinOpsRequestReceipt<T> : null;
      if (receipt) {
        const input = receipt.input;
        const inquiry = input as FinOpsRunInput;
        const setup = input as BindingRequest;
        if (receipt.scope !== scope || !/^[A-Za-z0-9_-]{16,128}$/.test(receipt.key)
          || !['pending', 'confirmed', 'rejected'].includes(receipt.state)
          || !input || !Number.isInteger(input.configuration_revision) || input.configuration_revision < 1
          || (receipt.state === 'confirmed' && (typeof receipt.resourceId !== 'string' || !receipt.resourceId))
          || (kind === 'inquiry' ? inquiry.service_id !== 'finops' || inquiry.capability !== 'cost_inquiry'
            || typeof inquiry.binding_id !== 'string' || !inquiry.binding_id
            || typeof inquiry.question !== 'string' || !inquiry.question.trim()
            || !inquiry.query || !/^\d{4}-\d{2}-\d{2}$/.test(inquiry.query.start)
            || !/^\d{4}-\d{2}-\d{2}$/.test(inquiry.query.end) || inquiry.query.start >= inquiry.query.end
            || inquiry.query.metric !== 'UnblendedCost' || !['DAILY', 'MONTHLY'].includes(inquiry.query.granularity)
            || !Array.isArray(inquiry.query.group_by) || !inquiry.query.group_by.length
            || inquiry.query.group_by.some(value => !['SERVICE', 'LINKED_ACCOUNT'].includes(value))
            || inquiry.query.currency !== 'USD' || !Array.isArray(inquiry.sources)
            || inquiry.sources.some(ref => !referenceValid(ref, configuration))
            : setup.action !== 'link' || setup.native_resource_ref?.record_type !== 'finops_agent'
              || !referenceValid(setup.native_resource_ref, configuration))) {
          throw new Error('The original request receipt could not be verified. Have the service operator inspect it before starting another request.');
        }
      }
      setSaved({ scope, receipt, error: '' });
    } catch (error) {
      setSaved({ scope, receipt: null, error: error instanceof Error ? error.message : 'The original request receipt is unavailable.' });
    }
  }, [scope, storageKey, configuration, kind]);
  const receipt = saved?.scope === scope ? saved.receipt : null;
  const ready = Boolean(storageKey && saved?.scope === scope && !saved.error);
  const pending = receipt?.state === 'pending';
  function retain(value: FinOpsRequestReceipt<T>) {
    if (!storageKey || value.scope !== scope) throw new Error('The current owner request scope is unavailable.');
    sessionStorage.setItem(`${storageKey}:${value.key}`, JSON.stringify(value));
    sessionStorage.setItem(storageKey, JSON.stringify(value));
    setSaved({ scope, receipt: value, error: '' });
  }
  function prepare(input: T): FinOpsRequestReceipt<T> {
    if (!ready || pending) throw new Error('Resolve the original request before starting another.');
    const next: FinOpsRequestReceipt<T> = { scope, key: productReceipt(), input: structuredClone(input), state: 'pending' };
    retain(next);
    return next;
  }
  return { receipt, ready, pending, retain, prepare, error: saved?.scope === scope ? saved.error : '' };
}
