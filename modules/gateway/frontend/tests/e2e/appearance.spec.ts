/**
 * Real production CSS/components with localhost-only identity/API fixtures.
 * Run `npm run test:appearance`. Live explanation browser CI runs it on frontend
 * PRs; gateway-ci's opt-in browser checks also retain the manual option.
 * Kept outside src so the ordinary Vitest runner never loads Playwright tests.
 */
import { expect, test, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';

const template = JSON.parse(readFileSync(new URL('./fixtures/agent-control-invocation.json', import.meta.url), 'utf8'));
const invocation = { ...template, invocation_id: 'theme-run', status: 'complete',
  summary: 'Appearance fixture', transcript_key: 'fixture.md', viewer_is_run_owner: true };

async function openTranscript(page: Page) {
  await page.addInitScript(() => {
    if (!['127.0.0.1', 'localhost'].includes(location.hostname)) throw new Error('Local appearance fixture only');
    const expiry = Date.now() + 3_600_000;
    const token = `${btoa('{}')}.${btoa(JSON.stringify({ sub: 'theme-fixture', email: 'theme@example.invalid',
      'custom:role': 'member', 'custom:org_id': 'theme-org', exp: Math.floor(expiry / 1000),
      auth_time: Math.floor(Date.now() / 1000) }))}.fixture`;
    sessionStorage.setItem('cognito_access_token', token);
    sessionStorage.setItem('cognito_id_token', token);
    sessionStorage.setItem('cognito_token_expiry', String(expiry));
  });
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (!['127.0.0.1', 'localhost'].includes(url.hostname)) return route.abort();
    if (route.request().method() !== 'GET') return route.abort();
    const path = url.pathname;
    if (!path.startsWith('/api/')) return route.continue();
    if (path.endsWith('/transcript')) return route.fulfill({ contentType: 'text/markdown',
      body: '# Readable report\n\nThe report keeps its app-selected appearance.\n\n```python\nprint("Verified")\n```' });
    let body: unknown = {};
    if (path.endsWith('/features')) body = { features: { agent_control: true, agent_explanations: false } };
    else if (path.endsWith('/access/status')) body = { status: 'registered' };
    else if (path.endsWith('/auth/workspaces')) body = { items: [] };
    else if (path.endsWith('/auth/workflow-permissions')) body = { org_id: 'theme-org', permissions: [] };
    else if (path.endsWith('/agent-invocations/theme-run')) body = invocation;
    else if (path.includes('/agent-invocations')) body = { items: [invocation], last_key: null };
    return route.fulfill({ json: body });
  });
  await page.goto('/activity?scope=mine&view=runs&id=theme-run');
  await page.getByRole('button', { name: 'View full transcript', exact: true }).click();
  await expect(page.locator('.transcript-document')).toBeVisible();
}

async function colors(page: Page) {
  return page.evaluate(() => {
    const selectors = ['html', '.blueprint-ui', '.blueprint-header', 'select',
      '[role=dialog] > div.relative', '[role=dialog] h2', '.transcript-document', '.transcript-document pre'];
    return Object.fromEntries(selectors.map(selector => {
      const element = document.querySelector(selector);
      if (!element) throw new Error(`Missing real component: ${selector}`);
      const style = getComputedStyle(element);
      return [selector, { color: style.color, background: style.backgroundColor,
        border: style.borderColor, colorScheme: style.colorScheme }];
    }));
  });
}

test('OS appearance does not recolor the light shell, selectors or body-portalled transcript', async ({ page }, testInfo) => {
  await page.emulateMedia({ colorScheme: 'light' });
  await openTranscript(page);
  const light = await colors(page);
  expect(light.html.colorScheme).toBe('light');
  expect(light.select).toMatchObject({ color: 'rgb(23, 45, 69)', background: 'rgb(255, 255, 255)' });
  expect(light['.transcript-document'].color).toBe('rgb(30, 41, 59)');
  await page.screenshot({ path: testInfo.outputPath('os-light.png') });

  // Both a running OS change and a dark-start reload must retain readable colors.
  await page.emulateMedia({ colorScheme: 'dark' });
  expect(await colors(page)).toEqual(light);
  await page.reload();
  await page.getByRole('button', { name: 'View full transcript', exact: true }).click();
  await expect(page.locator('.transcript-document')).toBeVisible();
  expect(await colors(page)).toEqual(light);
  await page.screenshot({ path: testInfo.outputPath('os-dark.png') });
});

test('an explicit app dark class still selects utility, transcript and native-control colors', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'light' });
  await openTranscript(page);
  const light = await colors(page);
  await page.evaluate(() => document.documentElement.classList.add('dark'));
  const dark = await colors(page);
  expect(dark.html.colorScheme).toBe('dark');
  expect(dark['[role=dialog] > div.relative'].background).not.toBe(light['[role=dialog] > div.relative'].background);
  expect(dark['[role=dialog] h2'].color).toBe('rgb(255, 255, 255)');
  expect(dark['.transcript-document'].color).toBe('rgb(226, 232, 240)');
  await page.emulateMedia({ colorScheme: 'dark' });
  expect(await colors(page)).toEqual(dark);
  await page.evaluate(() => document.documentElement.classList.remove('dark'));
  expect(await colors(page)).toEqual(light);
});
