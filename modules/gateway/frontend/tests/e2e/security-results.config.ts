import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: '.', testMatch: 'security-results.spec.ts', workers: 1, retries: 0, timeout: 45_000,
  use: { baseURL: 'http://127.0.0.1:5197', headless: true, browserName: 'chromium' },
  webServer: { command: 'npm run preview -- --host 127.0.0.1 --port 5197 --strictPort', url: 'http://127.0.0.1:5197', reuseExistingServer: false },
});
