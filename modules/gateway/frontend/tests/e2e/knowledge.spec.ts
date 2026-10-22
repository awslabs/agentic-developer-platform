/**
 * Playwright E2E smoke tests for the Knowledge management page.
 *
 * Issue #1794 (Story E of E10 #1736).
 *
 * These tests mock the backend API at the network level.
 * They exercise the responsive list/detail layout, indexing status, and dialogs.
 *
 * Usage:
 *   npx playwright test tests/e2e/knowledge.spec.ts
 *
 * Requires:
 *   - Frontend running on localhost (or GATEWAY_URL env var)
 */

import { test, expect, type Page, type Route } from '@playwright/test';

const BASE_URL = process.env.GATEWAY_URL || 'http://localhost:5173';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

async function injectAuth(page: Page) {
  await page.addInitScript(() => {
    const expiry = Date.now() + 3600_000;
    const header = btoa(JSON.stringify({ alg: 'RS256', typ: 'JWT' }));
    const payload = btoa(
      JSON.stringify({
        sub: 'test-user-id',
        email: 'test@example.com',
        'custom:role': 'platform_admin',
        'custom:org_id': 'org-001',
        auth_time: Math.floor(Date.now() / 1000),
        exp: Math.floor(expiry / 1000),
      }),
    );
    const sig = btoa('fake-signature');
    const token = `${header}.${payload}.${sig}`;

    window.sessionStorage.setItem('cognito_access_token', token);
    window.sessionStorage.setItem('cognito_id_token', token);
    window.sessionStorage.setItem('cognito_refresh_token', 'fake-refresh');
    window.sessionStorage.setItem('cognito_token_expiry', String(expiry));
  });
}

const sampleAssets = [
  {
    id: 'asset-001',
    asset_type: 'repo',
    source_ref: 'https://github.com/acme/service-a',
    display_name: 'acme/service-a',
    tags: {},
    metadata: {},
    tenant_id: 'org-001',
    owner_sub: null,
    project_id: null,
    status: 'indexed',
    last_error: null,
    retry_count: 0,
    registered_by: 'test-user-id',
    created_at: '2026-06-20T10:00:00Z',
    updated_at: '2026-06-20T11:00:00Z',
  },
  {
    id: 'asset-002',
    asset_type: 'url',
    source_ref: 'https://docs.example.com/api',
    display_name: 'API Reference',
    tags: {},
    metadata: {},
    tenant_id: 'org-001',
    owner_sub: 'test-user-id',
    project_id: null,
    status: 'failed',
    last_error: 'Crawl timeout',
    retry_count: 2,
    registered_by: 'test-user-id',
    created_at: '2026-06-19T08:00:00Z',
    updated_at: '2026-06-19T09:00:00Z',
  },
];

async function mockAssetsApi(page: Page) {
  await page.route('**/api/access/status', (route) => route.fulfill({ json: { status: 'registered' } }));
  await page.route('**/api/auth/workspaces', (route) => route.fulfill({ json: { items: [] } }));
  await page.route('**/api/auth/workflow-permissions', (route) => route.fulfill({
    json: { org_id: 'org-001', permissions: [] },
  }));
  await page.route('**/api/features', (route) => route.fulfill({ json: { features: {
    knowledge: true, indexing: true, chat: true, connections: true, credentials: true,
    system_dashboard: true, logs: true, new_ui: false,
  } } }));

  await page.route('**/api/agent-context/assets/*/status', (route) => route.fulfill({
    json: {
      asset_id: 'asset-001', source_ref: sampleAssets[0].source_ref, repo_found: true,
      run_id: 'run-001', run_status: 'completed', run_started_at: '2026-06-20T10:00:00Z',
      stages: [{ stage: 'clone', status: 'verified', metrics: { files: 150 }, error: null }],
    },
  }));

  // List endpoint
  await page.route('**/api/agent-context/assets?*', (route: Route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: sampleAssets,
          total: 2,
          page: 1,
          page_size: 20,
          has_more: false,
          quota: {
            repos: { used: 1, limit: 20 },
            urls: { used: 1, limit: 50 },
            docs: { used: 0, limit: 20 },
          },
        }),
      });
    }
    return route.continue();
  });

  // Also match list without query params
  await page.route('**/api/agent-context/assets', (route: Route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: sampleAssets,
          total: 2,
          page: 1,
          page_size: 20,
          has_more: false,
          quota: {
            repos: { used: 1, limit: 20 },
            urls: { used: 1, limit: 50 },
            docs: { used: 0, limit: 20 },
          },
        }),
      });
    }
    if (route.request().method() === 'POST') {
      // Create asset
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'asset-new',
          asset_type: 'url',
          source_ref: 'https://example.com/new',
          display_name: 'New Asset',
          tags: {},
          metadata: {},
          tenant_id: 'org-001',
          owner_sub: null,
          project_id: null,
          status: 'registered',
          last_error: null,
          retry_count: 0,
          registered_by: 'test-user-id',
          created_at: '2026-06-25T12:00:00Z',
          updated_at: null,
        }),
      });
    }
    return route.continue();
  });

  // Detail endpoint
  await page.route('**/api/agent-context/assets/asset-001', (route: Route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(sampleAssets[0]),
      });
    }
    return route.continue();
  });

  await page.route('**/api/agent-context/assets/asset-002', (route: Route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(sampleAssets[1]),
      });
    }
    return route.continue();
  });

  // Repo picker
  await page.route('**/api/agent-context/github/accessible-repos*', (route: Route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        repos: [
          { full_name: 'acme/service-a', private: true, url: 'https://github.com/acme/service-a' },
          { full_name: 'acme/docs', private: false, url: 'https://github.com/acme/docs' },
        ],
        total: 2,
        page: 1,
        has_more: false,
      }),
    });
  });
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

test.describe('Knowledge page', () => {
  test('renders the asset list without the unavailable project panel', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);

    await page.goto(`${BASE_URL}/knowledge`);

    // Page title
    await expect(page.getByRole('heading', { name: 'Knowledge', exact: true })).toBeVisible();

    // Asset list shows items
    await expect(page.getByText('acme/service-a', { exact: true })).toBeVisible();
    await expect(page.getByText('API Reference')).toBeVisible();

    // Status badges
    await expect(page.getByText('indexed')).toBeVisible();
    await expect(page.getByText('failed')).toBeVisible();

    await expect(page.getByText('Project Context')).toHaveCount(0);
  });

  test('shows asset detail when item is clicked', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);

    await page.goto(`${BASE_URL}/knowledge`);

    await expect(page.getByText('acme/service-a', { exact: true })).toBeVisible();

    // Click asset
    await page.getByRole('button', { name: /acme\/service-a/ }).click();

    // Detail should show metadata
    await expect(page.getByText('repo', { exact: true })).toBeVisible();
    await expect(page.getByText('Reindex')).toBeVisible();
    await expect(page.getByText('Remove')).toBeVisible();
    await expect(page.getByTestId('stage-chip-clone')).toContainText('verified:');
    await expect(page.getByTestId('stage-metrics-clone')).toContainText('150 files');
    await expect(page.getByText('Not yet indexed')).toHaveCount(0);
  });

  test('add asset dialog opens and shows repo picker', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);

    await page.goto(`${BASE_URL}/knowledge`);

    // Click Add Asset button
    await page.getByText('Add Asset').click();

    // Dialog should be visible
    await expect(page.getByRole('dialog')).toBeVisible();
    await expect(page.getByRole('dialog').getByRole('heading', { name: 'Add Asset' })).toBeVisible();

    // Repo tab active by default — should show repos
    await expect(page.getByRole('dialog').getByText('acme/service-a')).toBeVisible();
    await expect(page.getByRole('dialog').getByText('acme/docs')).toBeVisible();
  });

  test('add asset via URL tab', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);

    await page.goto(`${BASE_URL}/knowledge`);

    // Open dialog
    await page.getByText('Add Asset').click();
    await expect(page.getByRole('dialog')).toBeVisible();

    // Switch to URL tab
    await page.getByRole('tab', { name: 'URL' }).click();

    // Fill URL input
    await page.getByPlaceholder('https://example.com/docs/page').fill('https://example.com/new');

    // Submit
    const addButtons = page.getByRole('button', { name: /Add Asset/ });
    await addButtons.last().click();

    // Dialog should close (submit successful)
    await expect(page.getByRole('dialog')).not.toBeVisible();
  });

  test('registers an S3 document from the Document tab', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);
    await page.goto(`${BASE_URL}/knowledge`);
    await page.getByRole('button', { name: 'Add Asset', exact: true }).click();
    await page.getByRole('tab', { name: 'Document', exact: true }).click();
    await page.getByLabel('S3 document URI').fill('s3://example-documents/manual.pdf');
    await page.getByLabel('Display Name').fill('Technical manual');
    const submission = page.waitForRequest((request) =>
      request.method() === 'POST' && request.url().endsWith('/agent-context/assets'));
    await page.getByRole('dialog').getByRole('button', { name: 'Add Asset', exact: true }).click();
    expect((await submission).postDataJSON()).toMatchObject({
      asset_type: 'doc', source_ref: 's3://example-documents/manual.pdf', display_name: 'Technical manual',
    });
    await expect(page.getByRole('dialog')).toBeHidden();
  });

  test('shows quota info in left rail', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);

    await page.goto(`${BASE_URL}/knowledge`);

    await expect(page.getByText('Repos: 1/20')).toBeVisible();
    await expect(page.getByText('URLs: 1/50')).toBeVisible();
  });

  test('scope tabs filter the list', async ({ page }) => {
    await injectAuth(page);
    await mockAssetsApi(page);

    await page.goto(`${BASE_URL}/knowledge`);

    // "All" tab is active by default
    await expect(page.getByRole('tab', { name: 'All' })).toHaveAttribute(
      'aria-selected',
      'true',
    );

    // Click "Personal" tab
    await page.getByRole('tab', { name: 'Personal' }).click();

    // Verify the tab became active
    await expect(page.getByRole('tab', { name: 'Personal' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
  });

  test('desktop cards stay compact instead of stretching to the sidebar height', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 1000 });
    await injectAuth(page);
    await mockAssetsApi(page);
    await page.goto(`${BASE_URL}/knowledge`);
    await expect(page.getByText('2 assets')).toBeVisible();

    const assets = page.getByRole('region', { name: 'Assets', exact: true });
    const details = page.getByRole('region', { name: 'Asset details' });
    const listBox = (await assets.boundingBox())!;
    const detailBox = (await details.boundingBox())!;
    expect(listBox.height).toBeLessThan(500);
    expect(detailBox.height).toBeLessThan(500);
    expect(detailBox.x).toBeGreaterThan(listBox.x + listBox.width);
    expect(Math.abs(detailBox.y - listBox.y)).toBeLessThan(2);
    await expect(assets.locator(':scope > div')).toHaveCSS('background-color', 'rgb(255, 255, 255)');
  });

  test('a long asset list scrolls inside its card', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 1000 });
    await injectAuth(page);
    await mockAssetsApi(page);
    const items = Array.from({ length: 20 }, (_, i) => ({
      ...sampleAssets[0], id: `asset-${i}`, display_name: `service-${i}`,
    }));
    await page.route('**/api/agent-context/assets?*', (route) => route.fulfill({
      json: { items, total: 20, page: 1, page_size: 20, has_more: false, quota: null },
    }));
    await page.goto(`${BASE_URL}/knowledge`);
    await expect(page.getByText('20 assets')).toBeVisible();
    const assets = page.getByRole('region', { name: 'Assets', exact: true });
    expect((await assets.boundingBox())!.height).toBeLessThan(800);
    const scrollsInsideCard = await assets.getByRole('button').first().evaluate((button) => {
      const list = button.parentElement!;
      return list.scrollHeight > list.clientHeight && getComputedStyle(list).overflowY === 'auto';
    });
    expect(scrollsInsideCard).toBe(true);
    await assets.getByRole('button', { name: /^service-19 / }).scrollIntoViewIfNeeded();
    await expect(assets.getByRole('button', { name: /^service-19 / })).toBeInViewport();
  });

  for (const width of [390, 768, 1024]) {
    test(`list and details fit at ${width}px with keyboard focus restored on return`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await injectAuth(page);
      await mockAssetsApi(page);
      await page.route('**/api/agent-context/assets/asset-001', (route) => route.fulfill({ json: {
        ...sampleAssets[0], source_ref: `https://example.com/${'long-path-segment-'.repeat(20)}`,
      } }));
      await page.goto(`${BASE_URL}/knowledge`);
      const assets = page.getByRole('region', { name: 'Assets', exact: true });
      const details = page.getByRole('region', { name: 'Asset details' });
      await expect(assets).toBeVisible();
      await expect(details).toBeHidden();
      const listBox = (await assets.boundingBox())!;
      for (const tab of await assets.getByRole('tab').all()) {
        const box = (await tab.boundingBox())!;
        expect(box.x).toBeGreaterThanOrEqual(listBox.x);
        expect(box.x + box.width).toBeLessThanOrEqual(listBox.x + listBox.width);
      }

      await assets.getByRole('button', { name: /acme\/service-a/ }).click();
      await expect(details.getByRole('heading', { name: 'acme/service-a' })).toBeFocused();
      await expect(assets).toBeHidden();
      await expect(page.getByTestId('stage-chip-clone')).toBeVisible();
      expect(await details.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
      const detailBox = (await details.boundingBox())!;
      expect(detailBox.x).toBeGreaterThanOrEqual(0);
      expect(detailBox.x + detailBox.width).toBeLessThanOrEqual(width);
      await expect(details.getByRole('button', { name: 'Reindex' })).toBeVisible();
      await expect(details.getByRole('button', { name: 'Remove' })).toBeVisible();

      await page.getByRole('button', { name: 'Back to assets' }).click();
      await expect(details).toBeHidden();
      await expect(assets.getByRole('button', { name: /acme\/service-a/ })).toBeFocused();
    });
  }
});
