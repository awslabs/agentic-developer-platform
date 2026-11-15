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
    if (input.mode === 'chat') {
      let sessionId;
      const sessions = [];
      const recordSession = (id, complete = false) => {
        if (id && !/^[A-Za-z0-9_-]{1,160}$/.test(id)) throw new Error('invalid_chat_session_id');
        if (id && !sessions.includes(id)) sessions.push(id);
        const temporary = `${input.session_journal}.${process.pid}.tmp`;
        fs.writeFileSync(temporary, JSON.stringify({ run_id: input.run_id, product_id: input.product_id,
          project_id: input.project_id, sessions, complete }), { mode: 0o600, flag: 'wx' });
        fs.renameSync(temporary, input.session_journal);
      };
      const pending = new Set();
      page.on('websocket', socket => {
        socket.on('framesent', frame => {
          try {
            const value = JSON.parse(frame.payload);
            if (value.action === 'create-session' && value.request_id) pending.add(value.request_id);
          } catch {}
        });
        socket.on('framereceived', frame => {
          let value;
          try {
            value = JSON.parse(frame.payload);
          } catch { return; }
          if (pending.has(value.request_id) && value.session_id) {
            sessionId = value.session_id;
            recordSession(sessionId);
          }
        });
      });
      try {
        stage = 'chat_navigation';
        const binding = page.waitForResponse(response =>
          /^\/api\/chat\/sessions\/[^/]+\/project$/.test(new URL(response.url()).pathname)
          && response.request().method() === 'PUT');
        await page.goto(`${input.base_url}/chat?${new URLSearchParams({ product: input.product_id, project: input.project_id })}`);
        const bound = await binding;
        stage = 'chat_binding';
        sessionId = decodeURIComponent(new URL(bound.url()).pathname.split('/')[4]);
        recordSession(sessionId);
        const scope = await bound.json();
        if (bound.status() !== 200 || scope.product_id !== input.product_id || scope.project_id !== input.project_id) {
          throw new Error('chat_scope_not_bound');
        }
        stage = 'chat_persistent_mode';
        const mode = await page.evaluate(async ({ id, token }) => {
          const response = await fetch(`/api/chat/sessions/${encodeURIComponent(id)}/mode`, {
            method: 'PUT', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: 'persistent' })
          });
          return { status: response.status, body: await response.json() };
        }, { id: sessionId, token: input.tokens.access_token });
        if (mode.status !== 200 || mode.body.mode !== 'persistent') throw new Error('chat_mode_not_persistent');
        stage = 'chat_send';
        const text = page.getByRole('textbox', { name: 'Message input' });
        await text.fill(input.query);
        await text.press('Enter');
        stage = 'chat_answer';
        await page.getByRole('log', { name: 'Chat messages' }).getByText(input.fact, { exact: false }).first().waitFor({ timeout: 90000 });
        recordSession(sessionId, true);
        process.stdout.write(JSON.stringify({ session_id: sessionId }));
        return;
      } catch {
        process.stdout.write(JSON.stringify({ error: 'chat_observation_failed', stage, session_id: sessionId }));
        process.exitCode = 1;
        return;
      }
    }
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
