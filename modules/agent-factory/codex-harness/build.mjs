/** Package shared Task contracts explicitly; no runtime imports into a checkout. */
import { copyFile, mkdir } from 'node:fs/promises';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
const root = dirname(fileURLToPath(import.meta.url));
const contracts = process.env.ADP_TASK_CONTRACTS_SOURCE || resolve(root, '../task-agents/investigator/dist');
const sdk = process.env.ADP_TASK_SDK_SOURCE || resolve(root, '../../tools/task-sdk');
await mkdir(resolve(root, 'dist/task-contracts'), { recursive: true });
await mkdir(resolve(root, 'dist/task-sdk'), { recursive: true });
for (const file of ['protocol.js', 'artifact-transfer.js', 'setup-contract.js', 'report.js']) await copyFile(resolve(contracts, file), resolve(root, 'dist/task-contracts', file));
for (const file of ['protocol.mjs', 'execution-failure.mjs']) await copyFile(resolve(sdk, file), resolve(root, 'dist/task-sdk', file));
await copyFile(resolve(root, 'src/task-entry.mjs'), resolve(root, 'dist/task-entry.mjs'));
await copyFile(resolve(root, 'src/task-setup.mjs'), resolve(root, 'dist/task-setup.mjs'));
await copyFile(resolve(root, 'src/product-evidence.mjs'), resolve(root, 'dist/product-evidence.mjs'));
await copyFile(resolve(root, 'src/github-entry.mjs'), resolve(root, 'dist/github-entry.mjs'));
