import { useId } from 'react';
import type { ProfileEnvironment } from '@/services/products';

export type EnvironmentChoice = Pick<ProfileEnvironment, 'name' | 'environment_class'>;

const choices: { id: string; value: EnvironmentChoice }[] = [
  { id: 'development', value: { name: 'Dev', environment_class: 'development' } },
  { id: 'test', value: { name: 'Test', environment_class: 'test' } },
  { id: 'integration_test', value: { name: 'Integration test', environment_class: 'test' } },
  { id: 'staging', value: { name: 'Staging', environment_class: 'staging' } },
  { id: 'production', value: { name: 'Prod', environment_class: 'production' } },
];

type Props = { value: EnvironmentChoice | null; onChange: (value: EnvironmentChoice | null) => void; disabled?: boolean };

export default function ProductEnvironmentChoice({ value, onChange, disabled }: Props) {
  const id = useId();
  const selected = value ? choices.find(choice => choice.value.name === value.name && choice.value.environment_class === value.environment_class)?.id ?? 'custom' : '';
  return <div className="space-y-2">
    <label className="block" htmlFor={id}>Environment</label>
    <select id={id} aria-describedby={`${id}-help`} className="product-profile-input" value={selected} disabled={disabled} onChange={event => {
      const preset = choices.find(choice => choice.id === event.target.value);
      onChange(preset ? { ...preset.value } : event.target.value === 'custom' ? { name: '', environment_class: 'other' } : null);
    }}>
      <option value="">Choose later</option>
      {choices.map(choice => <option key={choice.id} value={choice.id}>{choice.value.name}</option>)}
      <option value="custom">Custom…</option>
    </select>
    {selected === 'custom' && <>
      <label className="block" htmlFor={`${id}-name`}>Environment name</label>
      <input id={`${id}-name`} className="product-profile-input" value={value?.name ?? ''} maxLength={200} disabled={disabled}
        placeholder="e.g. Performance test" onChange={event => onChange({ name: event.target.value, environment_class: 'other' })} />
    </>}
    <p id={`${id}-help`} className="product-muted text-sm">AWS access permissions are set separately.</p>
  </div>;
}
