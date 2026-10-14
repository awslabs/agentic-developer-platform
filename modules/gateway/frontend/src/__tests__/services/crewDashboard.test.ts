import { afterEach, describe, expect, it, vi } from 'vitest';
import { getAccessToken } from '@/services/auth';
import { handleCrewDashboardClick } from '@/services/crewDashboard';

vi.mock('@/services/auth', () => ({ getAccessToken: vi.fn(() => 'synthetic-token') }));
afterEach(() => { vi.unstubAllGlobals(); vi.mocked(getAccessToken).mockReturnValue('synthetic-token'); });
const handoff = 'https://crew.example.test/crew/handoff';
const destination = 'https://crew.example.test/?token=single-use-link-12345';
function browser() {
  const location = { href: '' };
  const alert = vi.fn();
  vi.stubGlobal('window', { location, alert });
  return { location, alert };
}

describe('Crew dashboard browser handoff', () => {
  it('sends the ADP token only to the configured host and navigates after the cookie response', async () => {
    const { location, alert } = browser();
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ redirect_url: destination })));
    vi.stubGlobal('fetch', fetcher);
    const preventDefault = vi.fn();
    handleCrewDashboardClick({ preventDefault }, handoff);
    await vi.waitFor(() => expect(location.href).toBe(destination));
    expect(preventDefault).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenCalledExactlyOnceWith(handoff, {
      headers: { Authorization: 'Bearer synthetic-token', Accept: 'application/json' },
      credentials: 'include', redirect: 'error', cache: 'no-store', mode: 'cors',
    });
    expect(alert).not.toHaveBeenCalled();
  });

  it.each([
    'https://attacker.test/crew/handoff',
    'https://crew.example.test/api/token/local',
    'https://crew.example.test/?token=short',
    'https://crew.example.test/?token=single-use-link-12345&token=another-link-12345',
    'javascript:alert(1)',
  ])('refuses an untrusted destination %s without navigating', async (redirect_url) => {
    const { location, alert } = browser();
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ redirect_url })));
    vi.stubGlobal('fetch', fetcher);
    handleCrewDashboardClick({ preventDefault: vi.fn() }, handoff);
    await vi.waitFor(() => expect(alert).toHaveBeenCalledOnce());
    expect(location.href).toBe('');
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each([401, 404, 409, 503])('refuses HTTP %d without retry or navigation', async (status) => {
    const { location, alert } = browser();
    const fetcher = vi.fn().mockResolvedValue(new Response('{}', { status }));
    vi.stubGlobal('fetch', fetcher);
    handleCrewDashboardClick({ preventDefault: vi.fn() }, handoff);
    await vi.waitFor(() => expect(alert).toHaveBeenCalledOnce());
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(location.href).toBe('');
  });

  it('does not send a credential to malformed or non-HTTPS hosts', async () => {
    const { location, alert } = browser();
    const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher);
    handleCrewDashboardClick({ preventDefault: vi.fn() }, 'http://attacker.test/crew/handoff');
    await vi.waitFor(() => expect(alert).toHaveBeenCalledOnce());
    expect(fetcher).not.toHaveBeenCalled();
    expect(location.href).toBe('');
  });

  it('does not attempt handoff without a signed-in ADP identity', () => {
    vi.mocked(getAccessToken).mockReturnValue(null);
    const { location, alert } = browser();
    const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher);
    const preventDefault = vi.fn();
    handleCrewDashboardClick({ preventDefault }, handoff);
    expect(preventDefault).toHaveBeenCalledOnce();
    expect(fetcher).not.toHaveBeenCalled();
    expect(location.href).toBe('');
    expect(alert).toHaveBeenCalledOnce();
  });
});
