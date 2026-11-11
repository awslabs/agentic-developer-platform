import type { RecordReference } from '@/services/products';
import type { SecuritySettings } from '@/services/l5Services';

export default function SecurityContinuumFields({ value, connection, onChange }: {
  value?: SecuritySettings['continuum']; connection?: RecordReference;
  onChange: (value: SecuritySettings['continuum']) => void;
}) {
  const update = (field: string, text: string) => {
    const reference = { ...(connection ?? { tenant_id: '', project_id: '', source_connection_id: '', record_id: '', record_revision: '' }),
      record_type: 'continuum_integration', record_id: value?.integration_ref.record_id ?? '',
      record_revision: value?.integration_ref.record_revision ?? '' };
    onChange({ source_bucket: field === 'source_bucket' ? text : value?.source_bucket ?? '',
      integration_ref: field === 'source_bucket' ? reference : { ...reference, [field]: text } });
  };
  return <fieldset className="security-form-grid"><legend>AWS Continuum source integration</legend>
    <p>Use the source integration provisioned for this Product. ADP verifies it when you check the Security workspace. Each run scans a saved repository revision and returns validation evidence and proposed patches.</p>
    <label>Integration ID<input required value={value?.integration_ref.record_id ?? ''} onChange={event => update('record_id', event.target.value)} /></label>
    <label>Integration creation time<input required placeholder="From the integration receipt" value={value?.integration_ref.record_revision ?? ''} onChange={event => update('record_revision', event.target.value)} /></label>
    <label>Source bucket<input required value={value?.source_bucket ?? ''} onChange={event => update('source_bucket', event.target.value)} /></label>
    <p>Generated patches need review and a validated delivery task. A new scan verifies the published revision before ADP records the fix.</p>
  </fieldset>;
}
