import { test, expect, type Page } from '@playwright/test';

// Local browser fixtures: every API is intercepted, including consent writes.
const base = process.env.GATEWAY_URL || 'http://127.0.0.1:4197';

async function setup(page: Page) {
  await page.addInitScript(() => {
    const expiry = Date.now() + 3_600_000;
    const token = `${btoa('{"alg":"RS256"}')}.${btoa(JSON.stringify({
      sub: 'example-user', email: 'member@example.com', 'custom:role': 'member',
      'custom:org_id': 'example-org', auth_time: Math.floor(Date.now() / 1000), exp: Math.floor(expiry / 1000),
    }))}.fixture`;
    sessionStorage.setItem('cognito_id_token', token);
    sessionStorage.setItem('cognito_access_token', token);
    sessionStorage.setItem('cognito_token_expiry', String(expiry));
  });
  let revision = 1;
  let optedOut = ['browser.start'];
  let fail = false;
  const writes: unknown[] = [];
  const allowed = ['websearch.answer', 'websearch.search', 'browser.start', 'slack.search', 'knowledge.search'];
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/auth/tools/consent') {
      if (route.request().method() === 'PUT') {
        const body = route.request().postDataJSON();
        writes.push(body);
        if (body.expected_revision !== revision) return route.fulfill({ status: 409, json: { detail: 'Changed' } });
        optedOut = body.opted_out_tools; revision++;
      }
      return route.fulfill({ json: { allowed_tools: allowed, consented_tools: allowed.filter(name => !optedOut.includes(name)),
        consent_mode: 'default', tenant_consent_default: 'granted', opted_out_tools: optedOut, entitled_tools: allowed, revision } });
    }
    if (path === '/api/auth/tools/access') {
      if (fail) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } });
      return route.fulfill({ json: { schema_version: '1.0', user_id: 'example-user', tenant_id: 'example-org', team_id: 'example-team', policy_revision: revision,
        tools: [...allowed.map(name => ({ name, ready: !optedOut.includes(name) && name !== 'slack.search',
          reason: optedOut.includes(name) ? 'not_consented' : name === 'slack.search' ? 'disconnected' : null,
          discovery_reason: name === 'knowledge.search' ? 'catalogue_stale' : null, max_cost_usd: '1' })),
        { name: 'github.create_issue', ready: false, reason: 'tenant_disabled', max_cost_usd: null }] } });
    }
    if (route.request().method() !== 'GET') return route.abort();
    if (path === '/api/access/status') return route.fulfill({ json: { status: 'registered' } });
    if (path === '/api/auth/workspaces') return route.fulfill({ json: { items: [] } });
    if (path === '/api/auth/workflow-permissions') return route.fulfill({ json: { org_id: 'example-org', permissions: [] } });
    if (path === '/api/features') return route.fulfill({ json: { features: { credentials: true, connections: true, new_ui: false } } });
    return route.fulfill({ status: 404, json: { detail: 'No fixture for this API' } });
  });
  return { writes, setFailure: (value: boolean) => { fail = value; } };
}

for (const width of [1440, 390]) {
  test(`My Tools access and preferences at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 1000 });
    const fixture = await setup(page);
    await page.goto(`${base}/settings/tools`);
    await expect(page.getByRole('heading', { name: 'My Tools', exact: true })).toBeVisible();
    const web = page.getByRole('region', { name: 'Web', exact: true });
    await expect(web.getByRole('heading', { name: 'Web Answer' })).toBeVisible();
    await expect(page.getByRole('region', { name: 'Code & context' }).getByText('Unavailable', { exact: true })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Set up connection →' })).toHaveAttribute('href', '/settings/connections#slack');
    await expect(page.getByRole('region', { name: 'GitHub', exact: true }).getByRole('switch')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)).toBe(false);
    await page.screenshot({ path: testInfo.outputPath(`my-tools-${width}.png`), fullPage: true });
    await page.getByRole('searchbox', { name: 'Search tools' }).fill('web answer');
    await expect(page.locator('.my-tool-card')).toHaveCount(1);
    await page.getByRole('switch', { name: 'Allow Web Answer' }).click();
    await expect(page.getByRole('switch', { name: 'Allow Web Answer' })).not.toBeChecked();
    await expect(page.locator('.my-tool-card').getByText('Disabled by you', { exact: true })).toBeVisible();
    expect(fixture.writes).toEqual([{ consent_mode: 'default', opted_out_tools: ['browser.start', 'websearch.answer'], expected_revision: 1 }]);
    await page.getByRole('searchbox', { name: 'Search tools' }).fill('does-not-exist');
    await expect(page.getByText('No matching tools')).toBeVisible();
    await page.getByRole('button', { name: 'Clear filters' }).click();
    await expect(page.locator('.my-tool-card')).toHaveCount(6);
    fixture.setFailure(true);
    await page.getByRole('button', { name: 'Refresh access' }).click();
    await expect(page.getByText('Tool access could not be checked.')).toBeVisible();
    await expect(page.locator('.my-tool-card')).toHaveCount(0);
    fixture.setFailure(false);
    await page.getByRole('button', { name: 'Refresh access' }).click();
    await expect(page.locator('.my-tool-card')).toHaveCount(6);
    await page.evaluate(() => document.documentElement.classList.add('dark'));
    await page.screenshot({ path: testInfo.outputPath(`my-tools-dark-${width}.png`), fullPage: true });
  });
}
