import { test, expect, type Page } from '@playwright/test';

const base = process.env.GATEWAY_URL || 'http://127.0.0.1:4198';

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
  let historyReads = 0;
  const allowed = ['websearch.answer', 'websearch.search', 'browser.start', 'slack.search', 'knowledge.search'];
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/me/tool-calls') {
      historyReads++;
      if (fail) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } });
      const query = new URL(route.request().url()).searchParams;
      const rows = ['authorized', 'succeeded', 'failed', 'unknown', 'denied'].map((outcome, i) => ({
        id: `call-${i}`, occurred_at: '2026-11-08T07:00:00Z', tool: 'websearch.answer', outcome,
        user_id: 'example-user', run_id: 'run-example', request_id: `request-${i}`,
        origin: ['user_client', 'dev_box', 'adp_agent', null, 'adp_agent'][i],
        estimated_cost_usd: outcome === 'denied' ? null : .01,
        settled_cost_usd: outcome === 'succeeded' ? .01 : null,
        denial_code: outcome === 'denied' ? 'personal_preference' : null,
      })).filter(row => !query.get('outcome') || query.get('outcome') === row.outcome);
      return route.fulfill({ json: { tenant_id: 'example-org', scope: 'mine', items: rows, last_key: null } });
    }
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
  return { writes, historyReads: () => historyReads, setFailure: (value: boolean) => { fail = value; } };
}

for (const width of [1440, 390]) {
  test(`Tool activity inspection at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 1000 });
    const fixture = await setup(page);
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(`${base}/settings/tools`);
    const card = page.locator('.my-tool-card').filter({ has: page.getByRole('heading', { name: 'Web Answer', exact: true }) });
    await expect(card).toBeVisible();
    expect(fixture.historyReads()).toBe(0);
    await card.getByRole('link', { name: 'View activity' }).click();
    await expect(page.getByRole('table', { name: 'Recorded tool calls' })).toBeVisible();
    await expect(page.locator('.tool-activity-table tbody tr')).toHaveCount(5);
    await expect(page.locator('.tool-activity-authorized')).toHaveText('Result not recorded');
    await expect(page.getByText('Access permitted', { exact: true })).toBeVisible();
    await expect(page.getByText(/Calls made before source logging was enabled/)).toBeVisible();
    for (const source of ['User client', 'Dev Box', 'ADP agent', 'Not recorded']) {
      await expect(page.locator('td[data-label="Source"]').filter({ hasText: new RegExp(`^${source}$`) }).first()).toBeVisible();
    }
    await page.getByRole('combobox', { name: 'Outcome', exact: true }).selectOption('failed');
    await page.getByRole('button', { name: 'Apply filters' }).click();
    await expect(page.locator('.tool-activity-table tbody tr')).toHaveCount(1);
    await expect(page.locator('.tool-activity-outcome')).toHaveText('Failed');
    await page.getByText('Inspect', { exact: true }).click();
    await expect(page.getByText('The tool reported a failure. Open the agent run for more context.')).toBeVisible();
    await expect(page.getByRole('link', { name: 'Run run-example' })).toHaveAttribute('href', '/activity?view=runs&id=run-example');
    await page.getByRole('combobox', { name: 'Outcome', exact: true }).selectOption('');
    await page.getByRole('button', { name: 'Apply filters' }).click();
    await expect(page.locator('.tool-activity-table tbody tr')).toHaveCount(5);
    await page.getByText('Inspect', { exact: true }).first().click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)).toBe(false);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: testInfo.outputPath(`tool-activity-${width}.png`), fullPage: true });
    fixture.setFailure(true);
    await page.getByRole('button', { name: 'Refresh activity' }).click();
    await expect(page.getByRole('alert')).toContainText('Tool activity could not be loaded');
    await expect(page.locator('.tool-activity-table')).toHaveCount(0);
    fixture.setFailure(false);
    await page.getByRole('button', { name: 'Refresh activity' }).click();
    await expect(page.locator('.tool-activity-table tbody tr')).toHaveCount(5);
    await page.evaluate(() => document.documentElement.classList.add('dark'));
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: testInfo.outputPath(`tool-activity-dark-${width}.png`), fullPage: true });
    expect(fixture.writes).toEqual([]);
    expect(errors).toEqual([]);
  });
}
