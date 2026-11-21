import { expect, test, type Page } from '@playwright/test';

const productId = 'product-one';
const projectId = 'project-one';
const otherProjectId = 'project-two';
const scope = `/products/${productId}/projects/${projectId}`;
const endpoint = `/api/v1${scope}`;
const otherEndpoint = `/api/v1/products/${productId}/projects/${otherProjectId}`;
const selectedSources = [
  { tool: 'gitlab', connection_id: 'gitlab-connection', scope: 'team/repo', binding_id: 'gitlab-binding', generation: 1, revision: 2 },
  { tool: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/build', binding_id: 'jenkins-binding', generation: 3, revision: 4 },
] as const;

async function install(page: Page) {
  await page.addInitScript(() => {
    const expiry = Date.now() + 3_600_000;
    const token = `${btoa('{}')}.${btoa(JSON.stringify({ sub: 'fixture-owner', email: 'owner@example.test',
      'custom:role': 'member', 'custom:org_id': 'fixture-tenant', exp: Math.floor(expiry / 1000), auth_time: Math.floor(Date.now() / 1000) }))}.fixture`;
    sessionStorage.setItem('cognito_access_token', token);
    sessionStorage.setItem('cognito_id_token', token);
    sessionStorage.setItem('cognito_token_expiry', String(expiry));
  });
  const admissions: Array<{ body: unknown; key: string | undefined; revision: string | undefined }> = [];
  let historyReads = 0;
  let jobReads = 0;
  let errors = 0;
  page.on('pageerror', () => { errors++; });
  await page.route('**/api/**', route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const send = (json: unknown) => route.fulfill({ json });
    if (path === '/api/features') return send({ features: { product_profile: true } });
    if (path === '/api/access/status') return send({ status: 'registered' });
    if (path === `/api/auth/credentials/aws/product/${productId}/connections`) return send([]);
    if (path === '/api/auth/workspaces') return send({ items: [{ org_id: 'fixture-tenant', name: 'Fixture organization' }] });
    if (path === '/api/v1/products') return send({ items: [{ id: productId, name: 'Example product', revision: 7,
      project_ids: [projectId, otherProjectId], projects: [{ id: projectId, name: 'Example project' }, { id: otherProjectId, name: 'Other project' }] }], next_cursor: null });
    if (path === `/api/v1/products/${productId}/profile`) return send({ product_id: productId, revision: 7,
      base_project_id: projectId, can_edit: true, resources: [], environments: [], not_applicable: [], knowledge_count: 0,
      completion: { completed: 0, applicable: 1, percentage: 0, sections: [{ id: 'details', status: 'missing' }] } });
    if (path === endpoint) return send({ tenant_id: 'fixture-tenant', product_id: productId, project_id: projectId, revision: 7, configuration: {},
      product: { name: 'Example product', purpose: 'Fixture', intended_users: ['Team'], owner_ref: { kind: 'user', id: 'fixture-owner' } },
      project: { id: projectId, name: 'Example project', owner_user_id: 'fixture-owner' } });
    if (path === otherEndpoint) return send({ tenant_id: 'fixture-tenant', product_id: productId, project_id: otherProjectId, revision: 7, configuration: {},
      product: { name: 'Example product', purpose: 'Fixture', intended_users: ['Team'], owner_ref: { kind: 'user', id: 'fixture-owner' } },
      project: { id: otherProjectId, name: 'Other project', owner_user_id: 'fixture-owner' } });
    if (path === `${endpoint}/people`) return send({ product_id: productId, revision: 7, owner: { id: 'fixture-owner', name: 'Example owner' },
      team: null, members: [], next_offset: null, is_owner: true, permissions: {} });
    if (path === `${otherEndpoint}/people`) return send({ product_id: productId, revision: 7, owner: { id: 'fixture-owner', name: 'Example owner' },
      team: null, members: [], next_offset: null, is_owner: true, permissions: {} });
    if (path === `${otherEndpoint}/bindings`) return send({ items: [] });
    if (path === `${endpoint}/bindings`) return send({ items: [
      { id: 'gitlab-binding', project_id: projectId, status: 'healthy', selection: { provider: 'gitlab', kind: 'repository', namespace: 'team', native_id: 'repo' } },
      { id: 'jenkins-binding', project_id: projectId, status: 'healthy', selection: { provider: 'jenkins', kind: 'job', namespace: 'team', native_id: 'build' } },
    ] });
    if (path.endsWith('/pipeline-sources')) {
      expect(url.searchParams.getAll('binding_id')).toEqual(['gitlab-binding', 'jenkins-binding']);
      return send({ schema_version: 'pipeline-preparation-v1', product_id: productId, project_id: projectId,
        profile_revision: 7, generated_at: new Date().toISOString(), cell: { id: 'cell', consumer: 'consumer' },
        sources: selectedSources.map(source => ({ provider: source.tool, label: source.scope, binding_id: source.binding_id,
          binding_generation: source.generation, binding_revision: source.revision, status: 'healthy',
          consent: { state: 'usable', grant_id: `${source.tool}-grant`, expires_at: new Date(Date.now() + 3600000).toISOString() } })),
        refresh: { state: 'ready', reason: null } });
    }
    if (path.endsWith('/pipelines')) {
      historyReads++;
      return send({ schema_version: 'pipeline-history/1.0', product_id: productId, project_id: projectId,
        dataset_version: `fixture-${historyReads}`, as_of: new Date().toISOString(), window: { start: url.searchParams.get('start'), end: url.searchParams.get('end') },
        coverage: { status: 'complete', reasons: [], sources: selectedSources.map(source => ({ provider: source.tool, connection_id: source.connection_id,
          scope: source.scope, binding_id: source.binding_id, binding_generation: source.generation, binding_revision: source.revision,
          input_receipts: [{ content_digest: admissions.length && historyReads > 2 ? 'job-digest' : 'previous-digest', batch_id: null }] })), refresh: null },
        items: [], next_cursor: null });
    }
    if (path === `${endpoint}/collection-jobs` && route.request().method() === 'POST') {
      admissions.push({ body: route.request().postDataJSON(), key: route.request().headers()['idempotency-key'], revision: route.request().headers()['if-profile-revision'] });
      if (admissions.length === 1) return route.abort('failed');
      return send({ job_id: 'job-one', tenant_id: 'fixture-tenant', state: 'pending' });
    }
    if (path === `${endpoint}/collection-jobs/job-one`) {
      jobReads++;
      return send({ job_id: 'job-one', tenant_id: 'fixture-tenant', product_id: productId, project_id: projectId, cell_id: 'cell',
        created_at: new Date().toISOString(), state: 'succeeded', receipt: { content_digest: 'job-digest' }, selected_sources: selectedSources });
    }
    return send({});
  });
  return { admissions, historyReads: () => historyReads, jobReads: () => jobReads, errors: () => errors };
}

test('pipeline_browse_refresh_retry: exact native replay and source/receipt-matched publication', async ({ page }) => {
  const fixture = await install(page);
  await page.goto(`${scope}/insights`);
  await page.getByRole('button', { name: 'Pipeline history' }).click();
  await expect(page.getByText(/No pipeline records in this window. Coverage: complete/)).toBeVisible();
  await expect(page.getByRole('button', { name: 'Refresh pipelines' })).toBeEnabled();
  await page.getByRole('button', { name: 'Refresh pipelines' }).click();
  await expect(page.getByRole('button', { name: 'Retry the same job request' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Refresh pipelines' })).toBeDisabled();
  await page.getByRole('button', { name: 'Retry the same job request' }).click();
  await expect(page.getByText(/Collection succeeded; waiting for matching source and receipt publication/)).toBeVisible();
  expect(fixture.historyReads()).toBe(2);
  await expect(page.getByText('Matching pipeline publication is available.')).toHaveCount(0);
  await expect(page.getByText('Matching pipeline publication is available.')).toBeVisible({ timeout: 10_000 });
  expect(fixture.admissions).toHaveLength(2);
  expect(fixture.admissions[1]).toEqual(fixture.admissions[0]);
  expect(fixture.admissions[0].body).toEqual({ grant_ids: ['gitlab-grant', 'jenkins-grant'], cutoff: expect.any(String), page_size: 100, page_limit: 5 });
  expect(fixture.admissions[0].revision).toBe('7');
  expect(fixture.admissions[0].key).toMatch(/^[A-Za-z0-9_-]+$/);
  expect(fixture.jobReads()).toBe(1);
  expect(fixture.errors()).toBe(0);
});

test('scope_change_during_pending_response: delayed page from Project A cannot reach Project B', async ({ page }) => {
  const fixture = await install(page);
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  let pendingRead!: () => void;
  const received = new Promise<void>(resolve => { pendingRead = resolve; });
  await page.route('**/api/engineering-insights/v1/projects/*/pipelines?**', async route => {
    const url = new URL(route.request().url());
    const secondProject = url.pathname.includes(`/${otherProjectId}/`);
    const json = { schema_version: 'pipeline-history/1.0', product_id: productId, project_id: secondProject ? otherProjectId : projectId,
      dataset_version: 'fixture-history', as_of: new Date().toISOString(), window: { start: url.searchParams.get('start'), end: url.searchParams.get('end') },
      coverage: { status: 'complete', reasons: [], sources: [], refresh: null },
      items: [{ provider: 'gitlab', source_name: secondProject ? 'B pipeline' : 'A pipeline', native_id: 'run-one', url: null,
        started_at: null, finished_at: null, duration_seconds: null, status: 'finished', result: 'success', original_status: null, original_result: null,
        source_ref: { tenant_id: 'fixture-tenant', project_id: secondProject ? otherProjectId : projectId,
          source_connection_id: 'connection', record_type: 'cicd_pipelines', record_id: 'run-one', record_revision: 'one' } }],
      next_cursor: secondProject ? null : 'second-page' };
    if (url.searchParams.has('cursor')) {
      pendingRead();
      await pending;
    }
    try { await route.fulfill({ json }); } catch { return; }
  });
  await page.goto(`${scope}/insights`);
  await page.getByRole('button', { name: 'Pipeline history' }).click();
  await expect(page.getByText(/A pipeline/)).toBeVisible();
  await page.getByRole('button', { name: 'Next pipelines' }).click();
  await received;
  await page.getByRole('combobox', { name: 'Project' }).selectOption(otherProjectId);
  await expect(page).toHaveURL(new RegExp(`/projects/${otherProjectId}/insights`));
  await page.getByRole('button', { name: 'Pipeline history' }).click();
  await expect(page.getByText(/B pipeline/)).toBeVisible();
  release();
  await expect(page.getByText(/A pipeline/)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Next pipelines' })).toBeDisabled();
  expect(fixture.errors()).toBe(0);
});
