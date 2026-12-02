import { useState } from 'react';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it } from 'vitest';
import FinOpsScheduleFields from '@/pages/products/services/FinOpsScheduleFields';
import type { FinOpsBinding } from '@/services/l5Services';

const manual = { trigger_id: 'manual-cost', kind: 'manual', enabled: true, source_refs: [] };
const initial = { service_id: 'finops', limits: { max_cost_usd: 5 }, triggers: [manual],
  finops: { billing_scope: { account_ids: ['123456789012'] } } };
const binding = { binding_id: 'binding-example', state: 'ready' } as FinOpsBinding;
function Fixture({ draft = initial }: { draft?: unknown }) {
  const [value, setValue] = useState(JSON.stringify(draft));
  return <><FinOpsScheduleFields value={value} onChange={setValue} bindings={[binding]} />
    <output aria-label="Saved draft">{value}</output></>;
}
const draft = () => JSON.parse(screen.getByLabelText('Saved draft').textContent!);

it('creates an inactive monthly inquiry without discarding manual triggers or execution scope', async () => {
  const user = userEvent.setup(); render(<Fixture />);
  await user.click(screen.getByRole('button', { name: 'Add monthly inquiry' }));
  expect(draft().triggers[0]).toEqual(manual);
  expect(draft().triggers[1]).toMatchObject({ enabled: false, binding_id: 'binding-example',
    schedule: '0 0 1 * *', period_template: 'previous_closed_month', source_refs: [],
    query_template: { metric: 'UnblendedCost', granularity: 'MONTHLY', currency: 'USD', group_by: ['SERVICE'] } });
  expect(draft().limits).toEqual(initial.limits);
  expect(draft().finops).toEqual(initial.finops);
  await user.click(screen.getByRole('checkbox', { name: 'Enable monthly inquiry monthly-cost' }));
  expect(draft().triggers[1].enabled).toBe(true);
  await user.click(screen.getByRole('button', { name: 'Add monthly inquiry' }));
  expect(draft().triggers.map((item: { trigger_id: string }) => item.trigger_id)).toEqual(['manual-cost', 'monthly-cost', 'monthly-cost-2']);
});

it('configures an explicit manual trigger without adding recurring work', async () => {
  const user = userEvent.setup(); render(<Fixture />);
  await user.click(screen.getByRole('button', { name: 'Add manual inquiry trigger' }));
  await user.click(screen.getByRole('checkbox', { name: 'Enable manual inquiry manual-cost-2' }));
  expect(draft().triggers).toEqual([manual, { trigger_id: 'manual-cost-2', kind: 'manual',
    capability: 'cost_inquiry', enabled: true, binding_id: binding.binding_id, source_refs: [], debounce_seconds: 0 }]);
  expect(screen.queryByLabelText('Monthly inquiry question')).not.toBeInTheDocument();
});

it('edits one inquiry while retaining its optional sources and independent billing query choices', async () => {
  const source = { record_type: 'document', record_id: 'architecture-example', record_revision: '3' };
  const monthly = { trigger_id: 'saved-month', kind: 'schedule', capability: 'cost_inquiry', enabled: true,
    binding_id: binding.binding_id, question: 'Cost drivers?', template_revision: 4, source_refs: [source],
    schedule: '0 0 1 * *', period_template: 'previous_closed_month',
    query_template: { metric: 'UnblendedCost', granularity: 'MONTHLY', group_by: ['LINKED_ACCOUNT'], currency: 'EUR' } };
  const user = userEvent.setup(); render(<Fixture draft={{ ...initial, triggers: [manual, monthly] }} />);
  const section = within(screen.getByRole('group', { name: 'Schedule saved-month' }));
  await user.selectOptions(section.getByLabelText('Monthly inquiry granularity'), 'DAILY');
  expect(draft().triggers).toEqual([manual, { ...monthly, template_revision: 5,
    query_template: { ...monthly.query_template, granularity: 'DAILY' } }]);
  await user.click(section.getByRole('button', { name: 'Remove schedule saved-month' }));
  expect(draft().triggers).toEqual([manual]);
});

it('preserves a missing binding for explicit correction instead of silently selecting another', () => {
  render(<Fixture draft={{ ...initial, triggers: [{ kind: 'schedule', capability: 'cost_inquiry', trigger_id: 'missing',
    binding_id: 'previous-binding', schedule: '0 0 1 * *', period_template: 'previous_closed_month' }] }} />);
  expect(screen.getByLabelText('Monthly inquiry binding')).toHaveValue('previous-binding');
  expect(screen.getByRole('option', { name: 'previous-binding — unavailable' })).toBeDisabled();
  expect(draft().triggers[0].binding_id).toBe('previous-binding');
});

it('does not replace malformed trigger selections with a new default', () => {
  render(<Fixture draft={{ ...initial, triggers: { unexpected: true } }} />);
  expect(screen.getByText(/Correct the configuration and triggers/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Add monthly inquiry' })).not.toBeInTheDocument();
  expect(draft().triggers).toEqual({ unexpected: true });
});
