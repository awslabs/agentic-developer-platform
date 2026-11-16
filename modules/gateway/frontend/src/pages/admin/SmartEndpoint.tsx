import { useCallback, useEffect, useState } from 'react';
import { getSmartEndpoint, requestToggle, type SmartEndpointMode, type SmartEndpointState } from '@/services/smartEndpoint';

function errorText(error: unknown): string {
  if (error && typeof error === 'object') {
    const response = error as { detail?: unknown; message?: unknown };
    if (typeof response.detail === 'string') return response.detail;
    if (typeof response.message === 'string') return response.message;
  }
  return 'Smart Endpoint settings are unavailable; please retry.';
}

export default function SmartEndpoint() {
  const [state, setState] = useState<SmartEndpointState | null>(null);
  const [admittedDesired, setAdmittedDesired] = useState<SmartEndpointMode | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const desired = admittedDesired ?? state?.desired;

  const refresh = useCallback(async () => {
    try {
      setState(await getSmartEndpoint());
      setAdmittedDesired(null);
    } catch (cause) {
      setError(errorText(cause));
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  useEffect(() => {
    if (!admittedDesired && (!state || (state.desired === state.observed && !state.active_operation_id))) return;
    const interval = window.setInterval(() => { void refresh(); }, 10_000);
    return () => window.clearInterval(interval);
  }, [state, admittedDesired, refresh]);

  async function toggle(enabled: boolean) {
    setSaving(true);
    setError(null);
    try {
      await requestToggle(enabled ? 'enable' : 'disable');
      setAdmittedDesired(enabled ? 'enabled' : 'disabled');
      await refresh();
    } catch (cause) {
      setError(errorText(cause));
    } finally {
      setSaving(false);
    }
  }

  return (
    <main className="p-6 space-y-4">
      <h1 className="text-2xl font-semibold">Smart Endpoint</h1>
      {error && <p role="alert">{error}</p>}
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={desired === 'enabled'}
          disabled={!state || saving || admittedDesired !== null || !!state.active_operation_id}
          onChange={event => { void toggle(event.target.checked); }}
        />
        Enable Smart Endpoint
      </label>
      <p>Enabling Smart Endpoint incurs the cost of one GPU node while enabled.</p>
      {state && (
        <>
          <p>Desired: {desired}</p>
          <p>Observed: {state.observed}</p>
          {(admittedDesired !== null || state.desired !== state.observed) && <p role="status">Provisioning…</p>}
          <h2 className="text-xl font-semibold">Recent events</h2>
          <ul>
            {state.events.map((event, index) => (
              <li key={`${event.created_at}-${event.event_type}-${index}`}>
                {event.event_type} — <time dateTime={event.created_at}>{new Date(event.created_at).toLocaleString()}</time>
              </li>
            ))}
          </ul>
        </>
      )}
    </main>
  );
}
