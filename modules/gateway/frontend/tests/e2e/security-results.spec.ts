import { test, expect, type Page } from '@playwright/test';
import { configuration, context, findings, repair, result, run, secondRun, taskId } from '../../src/__tests__/fixtures/securityResultsWorkflow';

async function install(page: Page, ongoing = false) {
  let completed = false;
  let update = false;
  const writes: string[] = [];
  await page.route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1' ? route.continue() : route.abort());
  await page.addInitScript(() => {
    const now = Math.floor(Date.now() / 1000);
    const token = `${btoa('{"alg":"RS256"}')}.${btoa(JSON.stringify({ sub: 'owner', email: 'owner@example.test', auth_time: now, 'custom:role': 'member', 'custom:org_id': 'tenant', exp: now + 3600 }))}.${btoa('fixture')}`;
    sessionStorage.setItem('cognito_id_token', token); sessionStorage.setItem('cognito_access_token', token);
    sessionStorage.setItem('cognito_token_expiry', String((now + 3600) * 1000));
  });
  const product = '/api/v1/products/product/projects/project';
  const security = product + '/services/security';
  await page.route('**/api/**', async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname;
    const reply = (value: unknown, status = 200, etag?: string) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value), headers: etag ? { ETag: etag } : {} });
    if (request.method() !== 'GET') { writes.push(path); return reply({ detail: 'Unexpected mutation' }, 405); }
    if (path === '/api/features') return reply({ features: { product_profile: true } });
    if (path === '/api/access/status') return reply({ status: 'registered' });
    if (path === '/api/auth/workspaces') return reply({ items: [{ org_id: 'tenant', name: 'Example team' }] });
    if (path === '/api/v1/products') return reply({ items: [{ id: 'product', name: 'Example application', revision: 1, project_ids: ['project'] }] });
    if (path === product) return reply({ tenant_id: 'tenant', product_id: 'product', project_id: 'project', revision: 1,
      product: { name: 'Example application', purpose: 'Review code', intended_users: ['Maintainers'], owner_ref: { kind: 'user', id: 'owner' } }, project: { id: 'project', name: 'Development', owner_user_id: 'owner' }, configuration: {} });
    if (path === product + '/people') return reply({ product_id: 'product', revision: 1, owner: { id: 'owner', name: 'Example owner' }, members: [], is_owner: true, permissions: {} });
    if (path === product + '/sources') return reply({ items: [], next_cursor: null });
    if (path === security + '/configuration/options') return reply({ connections: [], sources: configuration.settings.source_refs, regions: [], capabilities: ['vulnerability_remediation'], unavailable_reasons: [] });
    if (path === security + '/configuration') return reply(configuration, 200, '"config-one"');
    if (path === security + '/bindings') return reply({ items: [] });
    if (path === security + '/runs') return reply({ items: [run, secondRun] });
    if (path === security + '/runs/run-one') return reply(run, 200, '"run-one"');
    if (path === security + '/runs/run-two') return reply(secondRun, 200, '"run-two"');
    if (path === security + '/results') return reply({ items: url.searchParams.get('run_id') === run.run_id ? [result] : [] });
    if (path === security + '/results/result-one') return reply(result);
    if (path === security + '/results/result-one/findings') return reply({ items: findings });
    if (path.endsWith('/triage')) return reply({ items: [] }, 200, '"triage"');
    if (path.includes('/continuum-patches/')) {
      if (path.endsWith('/context')) return reply(context);
      if (path.endsWith('/attempts')) return reply({ current_attempt_id: null, attempts: [] });
      if (path.endsWith('/status')) return path.includes('/patch-first/') ? reply(repair(ongoing ? completed ? 'merged' : 'running' : 'blocked')) : reply({}, 404);
    }
    if (path === `/api/v1/tasks/${taskId}/events`) {
      const cursor = Number(request.headers()['last-event-id']?.split(':').at(-1) ?? 0);
      const messages = ['Reviewing the import vulnerability.', ...(update ? ['Repair applied; running tests.'] : [])];
      const frames = ['event: snapshot\ndata: ' + JSON.stringify({ schema_version: '1.0', task_id: taskId, frame: 'snapshot', advances_last_event_id: false, status: ongoing && !completed ? 'running' : 'completed' })];
      messages.forEach((message, index) => {
        if (index + 1 > cursor) frames.push(`event: event\nid: ${taskId}:${index + 1}\ndata: ` + JSON.stringify({ schema_version: '1.0', task_id: taskId, event_id: `${taskId}:${index + 1}`, sequence: index + 1,
          timestamp: `2026-11-19T12:0${index}:00Z`, type: 'progress.updated', data: { stage: 'repair', message } }));
      });
      return route.fulfill({ status: 200, contentType: 'text/event-stream', body: frames.join('\n\n') + '\n\n' });
    }
    return reply({ detail: 'Not found' }, 404);
  });
  return { writes, update: () => { update = true; }, complete: () => { completed = true; } };
}

for (const mobile of [false, true]) test(`results: run, finding, shared MR and blocked CI on ${mobile ? 'mobile' : 'desktop'}`, async ({ page }, info) => {
  await page.setViewportSize(mobile ? { width: 390, height: 844 } : { width: 1440, height: 1000 });
  const fixture = await install(page);
  await page.goto('/products/product/projects/project/services/security#l5-security-results');
  await page.getByRole('combobox', { name: 'Run', exact: true }).selectOption('run-one');
  await page.getByRole('button', { name: new RegExp(findings[0].claim) }).click();
  await expect(page.getByRole('link', { name: 'Open merge request !6' })).toBeVisible();
  await expect(page.locator('.security-remediation > .security-panel-heading').filter({ visible: true })).toContainText('Needs attention');
  await expect(page.getByLabel('Remediation stages').filter({ visible: true })).toContainText('Code fixCompleted');
  await expect(page.getByLabel('Remediation stages').filter({ visible: true })).toContainText('Automatic mergeBlocked');
  await expect(page.getByLabel('Remediation timeline').filter({ visible: true })).toContainText('Reviewing the import vulnerability.');
  await expect(page.getByText('Repair settings and selected patches').locator('..')).not.toHaveAttribute('open');
  await page.screenshot({ path: info.outputPath('results.png'), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByRole('button', { name: new RegExp(findings[1].claim) }).click();
  await expect(page.getByRole('link', { name: 'Open merge request !6' })).toBeVisible();
  await page.getByRole('combobox', { name: 'Run', exact: true }).selectOption('run-two');
  await expect(page.getByLabel('Finding detail')).toHaveCount(0);
  await expect(page.getByText(/No result has been registered/)).toBeVisible();
  expect(fixture.writes).toEqual([]);
});

test('ongoing remediation receives new Task API timeline events and completes through status readback', async ({ page }) => {
  const fixture = await install(page, true);
  await page.goto('/products/product/projects/project/services/security#l5-security-results');
  await page.getByRole('combobox', { name: 'Run', exact: true }).selectOption('run-one');
  await page.getByRole('button', { name: new RegExp(findings[0].claim) }).click();
  await expect(page.locator('.security-remediation > .security-panel-heading').filter({ visible: true })).toContainText('In progress');
  await expect(page.getByLabel('Remediation timeline')).toContainText('Reviewing the import vulnerability.');
  fixture.update();
  await expect(page.getByLabel('Remediation timeline')).toContainText('Repair applied; running tests.');
  fixture.complete();
  await expect(page.locator('.security-remediation > .security-panel-heading').filter({ visible: true })).toContainText('Completed', { timeout: 15000 });
  await expect(page.getByRole('link', { name: 'Open merge request !6' })).toBeVisible();
  expect(fixture.writes).toEqual([]);
});
