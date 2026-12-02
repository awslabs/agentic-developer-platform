import type { FinOpsBinding } from '@/services/l5Services';

const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const string = (value: unknown) => typeof value === 'string' ? value : '';

/** Edit saved monthly intent while preserving unrelated triggers and source scope. */
export default function FinOpsScheduleFields({ value, onChange, bindings }: {
  value: string; onChange: (value: string) => void; bindings: FinOpsBinding[];
}) {
  let draft: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(value);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error();
    draft = record(parsed);
    if (draft.triggers !== undefined && (!Array.isArray(draft.triggers)
      || draft.triggers.some(item => !item || typeof item !== 'object' || Array.isArray(item)))) throw new Error();
  } catch { return <p>Correct the configuration and triggers in Advanced settings before editing schedules.</p>; }
  const triggers = (draft.triggers ?? []) as Record<string, unknown>[];
  const monthly = triggers.map((trigger, index) => ({ trigger, index }))
    .filter(({ trigger }) => trigger.kind === 'schedule' && trigger.capability === 'cost_inquiry');
  const manual = triggers.map((trigger, index) => ({ trigger, index }))
    .filter(({ trigger }) => trigger.kind === 'manual' && trigger.capability === 'cost_inquiry');
  const update = (next: Record<string, unknown>[]) => onChange(JSON.stringify({ ...draft, triggers: next }, null, 2));
  const edit = (index: number, patch: Record<string, unknown>) => update(triggers.map((trigger, position) =>
    position === index ? { ...trigger, ...patch, ...(trigger.kind === 'schedule' ? {
      template_revision: Number.isSafeInteger(trigger.template_revision) && Number(trigger.template_revision) > 0
        ? Number(trigger.template_revision) + 1 : 1 } : {}) } : trigger));
  const add = () => {
    let id = 'monthly-cost';
    for (let suffix = 2; triggers.some(trigger => trigger.trigger_id === id); suffix++) id = `monthly-cost-${suffix}`;
    update([...triggers, { trigger_id: id, kind: 'schedule', capability: 'cost_inquiry', enabled: false,
      binding_id: bindings.length === 1 ? bindings[0].binding_id : '', source_refs: [],
      schedule: '0 0 1 * *', period_template: 'previous_closed_month', template_revision: 1,
      question: 'What were the previous month’s cost drivers?',
      query_template: { metric: 'UnblendedCost', granularity: 'MONTHLY', group_by: ['SERVICE'], currency: 'USD' } }]);
  };
  const addManual = () => {
    let id = 'manual-cost';
    for (let suffix = 2; triggers.some(trigger => trigger.trigger_id === id); suffix++) id = `manual-cost-${suffix}`;
    update([...triggers, { trigger_id: id, kind: 'manual', capability: 'cost_inquiry', enabled: false,
      binding_id: bindings.length === 1 ? bindings[0].binding_id : '', source_refs: [], debounce_seconds: 0 }]);
  };
  const bindingField = (trigger: Record<string, unknown>, index: number, kind: 'Manual' | 'Monthly') =>
    <label>{kind} inquiry binding <select value={string(trigger.binding_id)} required={trigger.enabled === true}
      onChange={event => edit(index, { binding_id: event.target.value })}>
      <option value="">Choose a binding</option>
      {!bindings.some(binding => binding.binding_id === trigger.binding_id) && Boolean(trigger.binding_id)
        && <option value={string(trigger.binding_id)} disabled>{string(trigger.binding_id)} — unavailable</option>}
      {bindings.map(binding => <option key={binding.binding_id} value={binding.binding_id}>{binding.binding_id} — {binding.state}</option>)}
    </select></label>;
  return <fieldset className="space-y-3">
    <legend>Inquiry triggers</legend>
    <h4>Manual inquiries</h4>
    {manual.map(({ trigger, index }) => <fieldset key={string(trigger.trigger_id) || index}>
      <legend>Manual trigger {string(trigger.trigger_id)}</legend>
      <label><input type="checkbox" checked={trigger.enabled === true}
        onChange={event => edit(index, { enabled: event.target.checked })} />Enable manual inquiry {string(trigger.trigger_id)}</label>
      {bindingField(trigger, index, 'Manual')}
      <button type="button" onClick={() => update(triggers.filter((_, position) => position !== index))}>Remove trigger {string(trigger.trigger_id)}</button>
    </fieldset>)}
    <button type="button" onClick={addManual}>Add manual inquiry trigger</button>
    <p>Keep one enabled manual trigger per binding and source selection. Enter the question and billing period under Runs &amp; schedules.</p>
    <h4>Monthly inquiries</h4>
    <p>Run at midnight UTC on the first day of each month, covering the previous calendar month.
      Save the configuration, reconnect the selected binding, and renew owner consent after editing a schedule.</p>
    {monthly.map(({ trigger, index }) => {
      const query = record(trigger.query_template);
      const supported = trigger.schedule === '0 0 1 * *' && trigger.period_template === 'previous_closed_month';
      return <fieldset key={string(trigger.trigger_id) || index} className="space-y-2">
        <legend>Schedule {string(trigger.trigger_id)}</legend>
        {!supported ? <p>This schedule uses an unsupported period. Review it in Advanced settings.</p> : <>
          <label><input type="checkbox" checked={trigger.enabled === true}
            onChange={event => edit(index, { enabled: event.target.checked })} />Enable monthly inquiry {string(trigger.trigger_id)}</label>
          {bindingField(trigger, index, 'Monthly')}
          <label>Monthly inquiry question <textarea value={string(trigger.question)} required={trigger.enabled === true} maxLength={2000}
            onChange={event => edit(index, { question: event.target.value })} /></label>
          <label>Monthly inquiry granularity <select value={string(query.granularity)}
            onChange={event => edit(index, { query_template: { ...query, granularity: event.target.value } })}>
            <option value="MONTHLY">Monthly</option><option value="DAILY">Daily</option>
          </select></label>
          <p>Uses the saved billing accounts and {string(query.metric)} in {string(query.currency)}.
            Optional context sources and grouping are retained in Advanced settings.</p>
        </>}
        <button type="button" onClick={() => update(triggers.filter((_, position) => position !== index))}>Remove schedule {string(trigger.trigger_id)}</button>
      </fieldset>;
    })}
    <button type="button" onClick={add}>Add monthly inquiry</button>
    <p>Each occurrence checks current billing access, execution limits, native provider readiness, and owner consent.</p>
  </fieldset>;
}
