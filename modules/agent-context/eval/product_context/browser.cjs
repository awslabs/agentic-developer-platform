// Real served UI, using tokens returned by normal login. No API response mocks.
const fs = require('node:fs');
let stage = 'launch';

async function main() {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const { chromium } = require(input.playwright_module);
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext();
    await context.route(/https:\/\/[^/]*console\.aws\.amazon\.com\//, route => route.abort());
    await context.addInitScript(({ tokens, origin }) => {
      if (location.origin !== origin) return;
      sessionStorage.setItem('cognito_access_token', tokens.access_token);
      sessionStorage.setItem('cognito_id_token', tokens.id_token);
      sessionStorage.setItem('cognito_refresh_token', tokens.refresh_token);
      sessionStorage.setItem('cognito_token_expiry', String(tokens.expires_at * 1000));
    }, { tokens: input.tokens, origin: new URL(input.base_url).origin });
    const page = await context.newPage();
    stage = 'navigation';
    await page.goto(`${input.base_url}/products/${input.product_id}/projects/${input.project_id}/knowledge`);
    stage = 'search_input';
    await page.getByLabel('Search context', { exact: true }).fill(input.query);
    const responsePromise = page.waitForResponse(r =>
      new URL(r.url()).pathname === '/api/agent-context/assets/search' && r.request().method() === 'POST');
    await page.getByRole('button', { name: 'Search', exact: true }).click();
    stage = 'search_response';
    const response = await responsePromise;
    const payload = await response.json();
    const matches = page.getByRole('button').filter({ hasText: input.display_name });
    stage = 'visible_result';
    await matches.first().waitFor();
    const visible = await matches.allTextContents();
    process.stdout.write(JSON.stringify({ status: response.status(), request: response.request().postDataJSON(), payload, visible }));
  } finally {
    await browser.close();
  }
}
main().catch(() => { process.stdout.write(JSON.stringify({ error: 'browser_observation_failed', stage })); process.exitCode = 1; });
