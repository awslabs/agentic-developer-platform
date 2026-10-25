import { expect, test, type Page } from '@playwright/test';

const flowId = 'fixture-flow-a';
const graph = {
  flow_id: flowId,
  slug: flowId,
  title: 'Fixture delivery flow',
  intent_ref: null,
  state: 'pending',
  execution_paused: true,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: null,
  cost: { status: 'unknown', reason: 'no_usage_rows', node_count: 2, unknown_node_count: 2, partial: true },
  nodes: [
    { id: 'story-a', epic_ref: 'epic-1', wave_ref: 'wave-1', node_ref: 'story-a', kind: 'story',
      title: 'Build the feature', state: 'pending', stalled: false, issue_ref: null, attempts: 0,
      cost: { status: 'unknown', reason: 'not_started' } },
    { id: 'story-b', epic_ref: 'epic-1', wave_ref: 'wave-1', node_ref: 'story-b', kind: 'story',
      title: 'Verify the feature', state: 'pending', stalled: false, issue_ref: null, attempts: 0,
      cost: { status: 'unknown', reason: 'not_started' } },
  ],
  edges: [{ from_node_id: 'story-a', to_node_id: 'story-b' }],
};

async function installAuthAndRoutes(page: Page, core = graph) {
  await page.addInitScript(() => {
    const expiry = Date.now() + 3_600_000;
    const token = `${btoa('{}')}.${btoa(JSON.stringify({
      sub: 'fixture-reader', email: 'reader@example.invalid', 'custom:role': 'member',
      'custom:org_id': 'fixture-tenant-a', exp: Math.floor(expiry / 1000), auth_time: Math.floor(Date.now() / 1000),
    }))}.fixture`;
    sessionStorage.setItem('cognito_access_token', token);
    sessionStorage.setItem('cognito_id_token', token);
    sessionStorage.setItem('cognito_token_expiry', String(expiry));
  });
  await page.route('**/api/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith(`/orchestration/flows/${flowId}`)) return route.fulfill({ json: core });
    if (path.endsWith('/execution')) return route.fulfill({ json: {
      flow_id: core.flow_id, server_time: '2026-01-01T00:00:00Z', legacy: true, executions: [],
    } });
    if (path.endsWith('/features')) return route.fulfill({ json: { features: { orchestration_engine: true } } });
    if (path.endsWith('/access/status')) return route.fulfill({ json: { status: 'registered' } });
    if (path.endsWith('/auth/workspaces')) {
      return route.fulfill({ json: { items: [{ org_id: 'fixture-tenant-a', name: 'Fixture workspace' }] } });
    }
    if (path.endsWith('/auth/workflow-permissions')) {
      return route.fulfill({ json: { org_id: 'fixture-tenant-a', permissions: [] } });
    }
    return route.fulfill({ json: {} });
  });
}

async function meaningfulGraph(page: Page, coreResponse: Promise<unknown>, timeout: number): Promise<boolean> {
  try {
    await page.getByRole('heading', { name: graph.title, exact: true }).waitFor({ state: 'visible', timeout });
    await page.getByTestId('node-story-a').waitFor({ state: 'visible', timeout });
    await page.getByTestId('node-story-b').waitFor({ state: 'visible', timeout });
    await page.getByRole('button', { name: 'Expand all waves' }).waitFor({ state: 'visible', timeout });
    const body = await coreResponse as typeof graph;
    return body.flow_id === flowId && body.nodes.length === 2 && body.edges.some(
      edge => edge.from_node_id === 'story-a' && edge.to_node_id === 'story-b',
    );
  } catch {
    return false;
  }
}

test('meaningful core graph renders before delayed execution enrichment', async ({ page }) => {
  await installAuthAndRoutes(page);
  const coreResponse = page.waitForResponse(response => new URL(response.url()).pathname.endsWith(`/orchestration/flows/${flowId}`)).then(response => response.json());
  let received!: () => void;
  let release!: () => void;
  const enrichmentRequested = new Promise<void>(resolve => { received = resolve; });
  const enrichmentReleased = new Promise<void>(resolve => { release = resolve; });
  await page.route(`**/api/orchestration/flows/${flowId}/execution*`, async route => {
    received();
    await enrichmentReleased;
    await route.fulfill({ json: { flow_id: flowId, observed_at: '2026-01-01T00:00:00Z', executions: [] } });
  });
  try {
    await page.goto(`/flows/${flowId}`);
    await expect(page.getByRole('heading', { name: graph.title, exact: true })).toBeVisible({ timeout: 8_000 });
    await enrichmentRequested;
    expect(await meaningfulGraph(page, coreResponse, 5_000)).toBe(true);
    await expect(page.getByTestId('stage-epic-1-wave-1-0')).toBeVisible();
    await expect(page.getByTestId('stage-epic-1-wave-1-1')).toBeVisible();
  } finally {
    release();
  }
});

test('a missing core response does not count as meaningful graph content', async ({ page }) => {
  await installAuthAndRoutes(page);
  let received!: () => void;
  let release!: () => void;
  const coreRequested = new Promise<void>(resolve => { received = resolve; });
  const coreReleased = new Promise<void>(resolve => { release = resolve; });
  await page.route(`**/api/orchestration/flows/${flowId}?*`, async route => {
    received();
    await coreReleased;
    await route.fulfill({ json: graph });
  });
  try {
    await page.goto(`/flows/${flowId}`);
    await coreRequested;
    expect(await meaningfulGraph(page, Promise.resolve(graph), 300)).toBe(false);
    await expect(page.getByTestId('graph-loading')).toBeVisible();
  } finally {
    release();
  }
});

test('a foreign graph identity cannot satisfy the expected-content check', async ({ page }) => {
  await installAuthAndRoutes(page, { ...graph, flow_id: 'foreign-flow' });
  const coreResponse = page.waitForResponse(response => new URL(response.url()).pathname.endsWith(`/orchestration/flows/${flowId}`)).then(response => response.json());
  await page.goto(`/flows/${flowId}`);
  expect(await meaningfulGraph(page, coreResponse, 5_000)).toBe(false);
});

for (const route of ['/flows', `/flows/${flowId}`]) {
  test(`${route} renders while membership discovery is still pending`, async ({ page }) => {
    await installAuthAndRoutes(page);
    await page.route('**/api/orchestration/flows?*', request => request.fulfill({ json: {
      flows: [{ id: flowId, slug: flowId, title: graph.title, status: 'queued', total_nodes: 2,
        waves: [], wave_count: 0, current_wave_ref: null,
        display_counts: { queued: 2, in_progress: 0, gate: 0, stalled: 0, complete: 0 },
        delivery_cost: { status: 'unknown', reason: 'no_usage_rows' } }],
      total: 1, limit: 25, offset: 0, status_counts: { queued: 1 },
    } }));
    let fastReads = 0;
    let syncStarted!: () => void;
    let release!: () => void;
    const started = new Promise<void>(resolve => { syncStarted = resolve; });
    const discovery = new Promise<void>(resolve => { release = resolve; });
    await page.route('**/api/access/status*', async request => {
      if (new URL(request.request().url()).searchParams.get('sync_memberships') === 'false') {
        fastReads++;
      } else {
        syncStarted();
        await discovery;
      }
      await request.fulfill({ json: { status: 'registered' } }).catch(() => {});
    });
    try {
      await page.goto(route);
      await expect(page.getByTestId(route === '/flows' ? `flow-card-${flowId}` : 'node-story-a')).toBeVisible();
      await started;
      expect(fastReads).toBe(1);
      await expect(page.getByRole('combobox', { name: 'Organization' })).toBeEnabled();
    } finally { release(); }
  });
}

test('unopened waves do not mount story components', async ({ page }) => {
  const core = { ...graph, nodes: Array.from({ length: 80 }, (_, i) => ({
    ...graph.nodes[0], id: `story-${i}`, node_ref: `story-${i}`, wave_ref: `wave-${i}`,
  })), edges: [] };
  await installAuthAndRoutes(page, core);
  await page.goto(`/flows/${flowId}`);
  await expect(page.getByTestId('node-story-0')).toBeVisible();
  await expect(page.locator('[data-container="wave"]')).toHaveCount(80);
  await expect(page.locator('[data-node-kind]')).toHaveCount(1);
  await page.getByRole('button', { name: 'Expand all waves' }).click();
  await expect(page.locator('[data-node-kind]')).toHaveCount(80);
});
