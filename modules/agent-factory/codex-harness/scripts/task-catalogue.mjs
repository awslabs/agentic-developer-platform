/** Keep Task developer tools separate from the pinned GitHub report catalogue. */
import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { taskTools } from './task-tools.mjs';

const path = relative => fileURLToPath(new URL(relative, import.meta.url));
const reports = JSON.parse(readFileSync(path('../../../gateway/src/agentauth/codex-github-catalogue.json')));
const developer = JSON.parse(execFileSync(process.execPath, [path('./catalogue.mjs'), path('../personas/developer.json')]));
const setup = JSON.parse(execFileSync(process.execPath, [path('./catalogue.mjs'), '--skills', path('../../task-agents/investigator/skills'), path('../personas/l5-service-setup.json')]));
const output = Buffer.from(JSON.stringify({ schemaVersion: 1, snapshots: [...reports.snapshots, ...developer.snapshots, ...setup.snapshots], tools: taskTools }) + '\n');
const target = path('../../../gateway/src/agentauth/codex-task-catalogue.json');
if (process.argv.includes('--check')) {
  if (!output.equals(readFileSync(target))) throw new Error('Regenerate Task catalogue: node scripts/task-catalogue.mjs');
} else writeFileSync(target, output);
