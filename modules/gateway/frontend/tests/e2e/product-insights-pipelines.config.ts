import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: '.', testMatch: 'product-insights-pipelines.spec.ts', workers: 1, retries: 0, timeout: 45_000,
  use: { baseURL: 'http://127.0.0.1:5198', headless: true, browserName: 'chromium' },
  webServer: { command: 'npm run dev -- --host 127.0.0.1 --port 5198 --strictPort',
    url: 'http://127.0.0.1:5198', reuseExistingServer: false, timeout: 120_000 },
});
