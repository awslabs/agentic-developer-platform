import { useEffect, useState } from 'react';
import { getOAuthApp, registerOAuthApp, type OAuthAppStatus } from '@/services/oauthConnections';
import { extractCredentialError } from '@/services/credentials';

export function OAuthAppSetup({ provider, name, onRegistered }: {
  provider: string; name: string; onRegistered: () => void;
}) {
  const [app, setApp] = useState<OAuthAppStatus | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [clientId, setClientId] = useState('');
  const [clientSecret, setClientSecret] = useState('');

  useEffect(() => {
    let cancelled = false;
    getOAuthApp(provider).then((result) => { if (!cancelled) setApp(result); })
      .catch((err: unknown) => { if (!cancelled) setError(extractCredentialError(err)); });
    return () => { cancelled = true; };
  }, [provider]);

  const register = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      setApp(await registerOAuthApp(provider, clientId, clientSecret));
      onRegistered();
    } catch (err: unknown) {
      setError(extractCredentialError(err));
      // A timed-out registration may have succeeded. Read status before another write.
      try { setApp(await getOAuthApp(provider)); onRegistered(); } catch { setApp(null); }
    } finally {
      setClientSecret('');
      setBusy(false);
    }
  };

  return <div className="mt-3 space-y-3 text-sm">
    {error && <p role="alert">{error}</p>}
    {!app && !error && <p role="status">Loading app setup…</p>}
    {app && <>
      <p>A platform administrator registers one app for this ADP deployment. Each user then connects their own account.</p>
      <a href={app.developer_url} target="_blank" rel="noopener noreferrer" className="text-blue-600 underline">Open {name} app settings</a>
      {app.status === 'setup_required' && <form onSubmit={register} className="space-y-3">
        <p>Create an OAuth app in the provider’s settings, then enter its client credentials here.
          {provider === 'atlassian' && ' Choose OAuth 2.0 (3LO) and enable sharing for other users.'}
          {provider === 'slack' && ' Add the requested permissions as user token scopes.'}
          {' '}Allow these permissions: {app.scopes.join(', ')}. After registration, ADP supplies the callback URL to save in that app.</p>
        <label className="block">Client ID<input required maxLength={1024} value={clientId}
          onChange={(event) => setClientId(event.target.value)} className="mt-1 block w-full rounded border p-2 dark:bg-gray-800" /></label>
        <label className="block">Client secret<input required type="password" autoComplete="new-password" maxLength={4096} value={clientSecret}
          onChange={(event) => setClientSecret(event.target.value)} className="mt-1 block w-full rounded border p-2 dark:bg-gray-800" /></label>
        <button type="submit" disabled={busy || !clientId || !clientSecret} className="rounded border px-3 py-1 disabled:opacity-50">
          {busy ? 'Registering…' : `Register ${name} app`}
        </button>
      </form>}
      {app.callback_url && <>
        <p>Save this exact callback URL in the app’s authorization settings, then connect your account.</p>
        <label className="block">Callback URL<input readOnly value={app.callback_url} onFocus={(event) => event.target.select()}
          className="mt-1 block w-full rounded border p-2 dark:bg-gray-800" /></label>
      </>}
      {app.status === 'deployment_incomplete' && <p>The app exists, but deployment setup needs an operator update before accounts can connect.</p>}
      {app.status === 'unavailable' && <p>App setup is currently unavailable. Refresh to check again.</p>}
    </>}
  </div>;
}
