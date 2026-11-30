import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Card } from '@/components/ui';
import { getDevBoxUsage } from '@/services/budgetOverview';
import { formatWireMoney } from '@/utils/cost';

const tokens = (value: number | null) => value == null ? '—' : value.toLocaleString();

export function DevBoxModelUsage({ month }: { month: string | undefined }) {
  const [open, setOpen] = useState(false);
  const usage = useQuery({
    queryKey: ['devBoxModelUsage', month],
    queryFn: () => getDevBoxUsage(month!),
    enabled: open && !!month,
    refetchInterval: open ? 30_000 : false,
  });
  return <Card><details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer font-medium">Dev Box &amp; Kiro Crew model usage</summary>
    <p className="mt-2 text-sm text-gray-500 dark:text-gray-400">Model calls through the gateway, included in Cloud agents above. Recorded model costs may lag settled budget totals.</p>
    {!month ? <p role="status" className="mt-3">The monthly usage window is unavailable.</p>
      : usage.isPending ? <p role="status" className="mt-3">Loading Dev Box model usage…</p>
      : usage.error || !usage.data ? <div className="mt-3"><p role="status">Dev Box model usage is unavailable. This does not mean there was no usage.</p><button className="mt-2 underline" onClick={() => void usage.refetch()}>Retry model usage</button></div>
      : <>
        {!usage.data.within_retention && <p role="status" className="mt-3 text-sm">Some older records in this month may have expired.</p>}
        {!usage.data.models.length ? <p className="mt-3 text-sm">No Dev Box or Kiro Crew model usage records were found for this month.</p>
          : <div className="mt-4 overflow-x-auto"><table aria-label="Dev Box and Kiro Crew usage by model" className="w-full text-sm tabular-nums">
            <thead><tr className="border-b border-gray-200 dark:border-gray-700">{['Model', 'Requests', 'Input tokens', 'Output tokens', 'Cache read tokens', 'Cache write tokens', 'Recorded cost'].map((label, index) => <th key={label} scope="col" className={`py-3 px-2 whitespace-nowrap ${index ? 'text-right' : 'text-left'}`}>{label}</th>)}</tr></thead>
            <tbody>{usage.data.models.map(model => <tr key={model.model} className="border-b border-gray-100 dark:border-gray-700">
              <th scope="row" className="text-left font-normal py-3 px-2">{model.model}</th>
              {[model.requests, model.input_tokens, model.output_tokens, model.cache_read_input_tokens, model.cache_creation_input_tokens].map((value, index) => <td key={index} className="text-right py-3 px-2">{tokens(value)}</td>)}
              <td className="text-right py-3 px-2 whitespace-nowrap">{model.recorded_cost_usd == null ? 'Not priced' : `${model.unpriced_requests ? 'At least ' : ''}${formatWireMoney(model.recorded_cost_usd)}`}</td>
            </tr>)}</tbody>
          </table><p className="mt-2 text-xs text-gray-500 dark:text-gray-400">Cache tokens are reported separately from input tokens. — means the provider did not report a complete counter. “At least” excludes requests whose pricing is unavailable.</p></div>}
      </>}
  </details></Card>;
}
