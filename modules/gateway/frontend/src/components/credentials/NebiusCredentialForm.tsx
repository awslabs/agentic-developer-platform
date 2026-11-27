import { useRef, useState } from 'react';
import { registerNebiusCredential, type CredentialItem } from '@/services/credentials';

const MAX_BYTES = 65536;
const resourceId = (value: unknown): value is string => typeof value === 'string' && /^[A-Za-z0-9_-]{1,255}$/.test(value);

export function NebiusCredentialForm({ onSaved, onCancel }: {
  onSaved: (credential: CredentialItem) => void; onCancel: () => void;
}) {
  const [operationId] = useState(() => crypto.randomUUID());
  const [label, setLabel] = useState('');
  const [tenant, setTenant] = useState('');
  const [type, setType] = useState<'config_file' | 'bearer'>('config_file');
  const [token, setToken] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState('');
  const attempt = useRef<Parameters<typeof registerNebiusCredential>[1] | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (!attempt.current) {
        if (!label.trim() || label.trim().length > 255 || !resourceId(tenant.trim())) throw new Error('metadata');
        let value = token;
        if (type === 'config_file') {
          if (!file || file.size > MAX_BYTES || file.size === 0) throw new Error('file');
          value = await file.text();
          const credentials = JSON.parse(value)?.['subject-credentials'];
          if (!credentials || credentials.type !== 'JWT' || credentials.alg !== 'RS256'
            || !resourceId(credentials.kid) || !resourceId(credentials.iss) || credentials.iss !== credentials.sub
            || typeof credentials['private-key'] !== 'string'
            || !/-----BEGIN (?:RSA )?PRIVATE KEY-----/.test(credentials['private-key'])) throw new Error('file');
        }
        if (!value.trim() || new TextEncoder().encode(value).length > MAX_BYTES) throw new Error('value');
        attempt.current = { label: label.trim(), tenant_id: tenant.trim(), credential_type: type, value };
        setSubmitted(true);
      }
      const result = await registerNebiusCredential(operationId, attempt.current);
      if (result.id !== operationId || result.service !== 'nebius' || result.scope !== 'user'
        || result.credential_type !== attempt.current.credential_type) throw new Error('acknowledgement');
      attempt.current = null;
      setToken('');
      setFile(null);
      onSaved(result);
    } catch {
      setError(attempt.current
        ? 'Registration was not confirmed. Check My Credentials before retrying this same request.'
        : 'Check the label and tenant ID. Upload a Nebius JWT/RS256 service account credentials.json, or enter an IAM access token.');
    } finally {
      setBusy(false);
    }
  };

  return <form aria-label="Add Nebius compute credentials" onSubmit={event => void submit(event)} className="space-y-3 rounded border p-4">
    <label className="block">Credential label<input required maxLength={255} value={label} disabled={busy || submitted}
      onChange={event => setLabel(event.target.value)} className="block rounded border p-2" /></label>
    <label className="block">Nebius tenant ID<input required maxLength={255} value={tenant} disabled={busy || submitted}
      onChange={event => setTenant(event.target.value)} className="block rounded border p-2" /></label>
    <label className="block">Credential type<select value={type} disabled={busy || submitted}
      onChange={event => { setType(event.target.value as 'config_file' | 'bearer'); setToken(''); setFile(null); }} className="block rounded border p-2">
      <option value="config_file">Service account credential file (recommended)</option>
      <option value="bearer">IAM access token</option>
    </select></label>
    {type === 'config_file' ? <label className="block">Nebius credentials.json<input type="file" accept=".json,application/json" required
      disabled={busy || submitted} onChange={event => setFile(event.target.files?.[0] ?? null)} className="block" /></label>
      : <label className="block">IAM access token<input type="password" autoComplete="off" required value={token} disabled={busy || submitted}
        onChange={event => setToken(event.target.value)} className="block rounded border p-2" /></label>}
    <p className="text-sm text-gray-600 dark:text-gray-400">Stored in your encrypted ADP vault. Agent access is controlled separately in My Credentials.</p>
    {error && <p role="alert">{error}</p>}
    <div className="flex gap-3">
      <button type="submit" disabled={busy} className="rounded bg-blue-600 px-3 py-2 text-white">{busy ? 'Storing…' : submitted ? 'Retry same registration' : 'Store compute credentials'}</button>
      <button type="button" disabled={busy} onClick={onCancel} className="rounded border px-3 py-2">Cancel</button>
    </div>
  </form>;
}
