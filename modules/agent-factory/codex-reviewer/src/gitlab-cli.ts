/** Small project-bound CLI: no token or arbitrary host arguments. */
import { readFile } from 'node:fs/promises';
import { createGitlabStory, gitlabApi, gitlabIssue, gitlabMergeRequests } from './gitlab.js';

async function main() {
  const [resource, operation, ...args] = process.argv.slice(2);
  const value = (key: string) => { const i = args.indexOf(key); return i < 0 ? undefined : args[i + 1]; };
  if (resource === 'issue' && operation === 'view' && /^\d+$/.test(args[0] ?? '')) {
    console.log(JSON.stringify(await gitlabIssue(Number(args[0])))); return;
  }
  if (resource === 'issue' && operation === 'create') {
    const parent = Number(value('--parent')), key = value('--key'), title = value('--title'), file = value('--body-file');
    if (!key || !title || !file) throw new Error('Provide --parent, --key, --title and --body-file');
    console.log(JSON.stringify(await createGitlabStory(parent, key, title, await readFile(file, 'utf8')))); return;
  }
  if (resource !== 'mr' || !['create', 'list', 'update'].includes(operation ?? '')) throw new Error('Use adp-gitlab issue view IID or mr create|list|update');
  const branch = value('--source-branch');
  if (!branch?.startsWith('agent/')) throw new Error('--source-branch must be the assigned agent branch');
  const existing = await gitlabMergeRequests(branch);
  if (operation === 'list') { console.log(JSON.stringify(existing)); return; }
  const title = value('--title'), target = value('--target-branch'), file = value('--body-file');
  if (!title || !target || !file) throw new Error('Provide --title, --target-branch and --body-file');
  const description = await readFile(file, 'utf8');
  const body = { title, description, target_branch: target, source_branch: branch, remove_source_branch: true };
  const result = existing[0]
    ? await gitlabApi(`/merge_requests/${existing[0].iid}`, 'PUT', body)
    : await gitlabApi('/merge_requests', 'POST', body);
  console.log(result.web_url);
}
main().catch(error => { console.error(error instanceof Error ? error.message : 'GitLab operation failed'); process.exitCode = 1; });
