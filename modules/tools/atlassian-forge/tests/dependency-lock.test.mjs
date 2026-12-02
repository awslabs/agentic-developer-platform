import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import test from 'node:test';

test('installed packages match the audited lock, including the CLI tree', () => {
  const lock = JSON.parse(readFileSync('package-lock.json', 'utf8'));
  let checked = 0;
  for (const [path, expected] of Object.entries(lock.packages)) {
    if (!path) continue;
    const manifest = resolve(path, 'package.json');
    if (!existsSync(manifest) && (expected.optional || expected.devOptional)) continue;
    const installed = JSON.parse(readFileSync(manifest, 'utf8'));
    assert.equal(installed.version, expected.version, path);
    checked++;
  }
  assert.ok(checked > 0);
  assert.equal(existsSync('node_modules/@forge/cli/npm-shrinkwrap.json'), false);
});
