import { test, expect, type Page } from '@playwright/test';

type Profile = {
  product_id: string;
  project_id: string;
  revision: number;
  product: { name: string; purpose: string; intended_users: string[]; owner_ref: { kind: string; id: string } };
};

async function installFixture(page: Page) {
  const profiles = new Map<string, Profile>();
  const receipts = new Map<string, Profile>();
  let reads = 0;
  let dropNextResponse = false;
  const createReceipts: string[] = [];
  await page.addInitScript(() => {
    const now = Math.floor(Date.now() / 1000);
    const token = `${btoa(JSON.stringify({ alg: 'RS256', typ: 'JWT' }))}.${btoa(JSON.stringify({
      sub: 'actor-a', email: 'owner@example.test', name: 'Example owner', auth_time: now,
      'custom:role': 'member', 'custom:org_id': 'tenant-a', exp: now + 3600,
    }))}.${btoa('test-signature')}`;
    sessionStorage.setItem('cognito_access_token', token);
    sessionStorage.setItem('cognito_id_token', token);
    sessionStorage.setItem('cognito_token_expiry', String((now + 3600) * 1000));
  });
  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    const respond = (value: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) });
    if (path === '/api/features') return respond({ features: { product_profile: true } });
    if (path === '/api/access/status') return respond({ status: 'registered' });
    if (path === '/api/auth/workspaces') return respond({ items: [{ org_id: 'tenant-a', name: 'Example organization' }] });
    if (path === '/api/v1/products' && method === 'POST') {
      const body = route.request().postDataJSON();
      const receipt = route.request().headers()['idempotency-key'];
      if (!receipt) return respond({ detail: { code: 'validation_error' } }, 422);
      createReceipts.push(receipt);
      let profile = receipts.get(receipt);
      if (!profile) {
        profile = {
          product_id: 'product-1', project_id: 'project-1', revision: 1,
          product: { name: body.name, purpose: body.purpose, intended_users: body.intended_users, owner_ref: { kind: 'user', id: 'actor-a' } },
        };
        profiles.set(profile.product_id, profile);
        receipts.set(receipt, profile);
      }
      if (dropNextResponse) {
        dropNextResponse = false;
        return route.abort('failed');
      }
      return respond(profile, 201);
    }
    if (path === '/api/v1/products' && method === 'GET') {
      return respond({ items: [...profiles.values()].map((profile) => ({
        id: profile.product_id, name: profile.product.name, revision: profile.revision, project_ids: [profile.project_id],
      })), next_cursor: null });
    }
    if (path === '/api/v1/products/product-1/projects/project-1' && method === 'GET') {
      reads += 1;
      return profiles.has('product-1') ? respond(profiles.get('product-1')) : respond({ detail: 'not_found' }, 404);
    }
    return respond({ detail: 'not_found' }, 404);
  });
  return { profiles, receipts, createReceipts, readCount: () => reads, dropNextSaveResponse: () => { dropNextResponse = true; } };
}

test('ui_minimal_save: create from three fields, independently read and reload', async ({ page }) => {
  const api = await installFixture(page);
  await page.goto('/products');
  await expect(page.getByRole('heading', { name: 'Products' })).toBeVisible();
  await page.getByRole('link', { name: 'Create product' }).click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Example Planner');
  await page.getByRole('textbox', { name: 'Purpose' }).fill('Coordinate small releases');
  await page.getByRole('textbox', { name: 'Intended users' }).fill('Maintainers');
  await expect(page.getByRole('combobox', { name: /delivery scope/i })).toHaveCount(0);
  await expect(page.getByRole('textbox', { name: /portfolio|repository|budget/i })).toHaveCount(0);
  await page.getByRole('button', { name: 'Save product' }).click();
  await expect(page.getByRole('heading', { name: 'Example Planner' })).toBeVisible();
  expect(api.readCount()).toBeGreaterThan(0);
  expect(api.receipts.size).toBe(1);
  expect(api.profiles.get('product-1')?.product).toEqual({
    name: 'Example Planner', purpose: 'Coordinate small releases', intended_users: ['Maintainers'],
    owner_ref: { kind: 'user', id: 'actor-a' },
  });
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Example Planner' })).toBeVisible();
  await expect(page.getByText('Saved revision 1')).toBeVisible();
  expect(api.readCount()).toBeGreaterThan(1);
});

for (const width of [390, 1440]) {
  test(`ui_input_recovery at ${width}px: keyboard validation, offline reply and no horizontal overflow`, async ({ page }) => {
    const api = await installFixture(page);
    await page.setViewportSize({ width, height: 900 });
    const assertNoOverflow = async () => {
      const dimensions = await page.evaluate(() => ({ viewport: window.innerWidth, content: document.documentElement.scrollWidth }));
      expect(dimensions.content).toBeLessThanOrEqual(dimensions.viewport);
    };
    await page.goto('/products/new');
    await expect(page.getByRole('heading', { name: 'Create product' })).toBeVisible();
    await assertNoOverflow();
    await page.getByRole('button', { name: 'Save product' }).click();
    await expect(page.getByRole('textbox', { name: 'Name' })).toBeFocused();
    await expect(page.getByRole('alert')).toContainText('Check the highlighted fields');
    await page.getByRole('textbox', { name: 'Name' }).fill('Example Planner');
    await page.getByRole('textbox', { name: 'Purpose' }).fill('Coordinate small releases');
    await page.getByRole('textbox', { name: 'Intended users' }).fill('Maintainers');
    api.dropNextSaveResponse();
    await page.getByRole('button', { name: 'Save product' }).click();
    await expect(page.getByRole('alert')).toContainText("couldn't confirm the save");
    await expect(page.getByRole('textbox', { name: 'Name' })).toHaveValue('Example Planner');
    await assertNoOverflow();
    await page.reload();
    await expect(page.getByRole('textbox', { name: 'Purpose' })).toHaveValue('Coordinate small releases');
    await page.getByRole('button', { name: 'Check save status' }).click();
    await expect(page.getByRole('heading', { name: 'Example Planner' })).toBeVisible();
    expect(api.createReceipts).toHaveLength(2);
    expect(new Set(api.createReceipts).size).toBe(1);
    expect(api.receipts.size).toBe(1);
    expect(api.readCount()).toBeGreaterThan(0);
    await assertNoOverflow();
  });
}
