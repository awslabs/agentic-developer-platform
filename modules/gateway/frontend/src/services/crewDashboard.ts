import { getAccessToken } from './auth';

export async function resolveCrewDashboardDestination(handoffUrl: string): Promise<string> {
  const token = getAccessToken();
  if (!token) throw new Error('Sign in to open your Crew dashboard.');
  const handoff = new URL(handoffUrl);
  if (handoff.protocol !== 'https:' || handoff.username || handoff.password ||
      handoff.pathname !== '/crew/handoff' || handoff.search || handoff.hash) {
    throw new Error('Invalid Crew host');
  }
  const response = await fetch(handoff.href, {
    headers: { Authorization: `Bearer ${token}`, Accept: 'application/json' },
    credentials: 'include', redirect: 'error', cache: 'no-store', mode: 'cors',
  });
  if (!response.ok || response.redirected) throw new Error('Crew handoff unavailable');
  const body: unknown = await response.json();
  if (!body || typeof body !== 'object' || !('redirect_url' in body) ||
      typeof body.redirect_url !== 'string') throw new Error('Invalid Crew handoff');
  const destination = new URL(body.redirect_url);
  if (destination.origin !== handoff.origin || destination.pathname !== '/' ||
      destination.username || destination.password || destination.hash ||
      Array.from(destination.searchParams.keys()).length !== 1 ||
      !/^[A-Za-z0-9_.-]{16,4096}$/.test(destination.searchParams.get('token') ?? '')) {
    throw new Error('Invalid Crew destination');
  }
  return destination.href;
}

export function handleCrewDashboardClick(event: { preventDefault: () => void }, handoffUrl: string): void {
  event.preventDefault();
  if (!getAccessToken()) {
    window.alert('Sign in to open your Crew dashboard.');
    return;
  }
  void resolveCrewDashboardDestination(handoffUrl)
    .then(destination => { window.location.href = destination; })
    .catch(() => window.alert('Crew dashboard is unavailable. Try again later.'));
}
