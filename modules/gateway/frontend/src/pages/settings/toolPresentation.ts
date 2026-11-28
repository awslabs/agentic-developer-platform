import type { ToolAccessReport } from '@/services/toolEntitlements';

export type ToolAccess = ToolAccessReport['tools'][number];
export type ToolStatus = 'available' | 'off' | 'restricted' | 'connection' | 'unavailable';

const families: Record<string, { title: string; description: string; connection?: string }> = {
  websearch: { title: 'Web', description: 'Research the public web and find cited answers.' },
  browser: { title: 'Browser', description: 'Open websites and interact with pages.' },
  code_interpreter: { title: 'Code execution', description: 'Run code and work with files in a sandbox.' },
  knowledge: { title: 'Code & context', description: 'Explore code, dependencies and shared project knowledge.' },
  door: { title: 'Code & context', description: 'Explore code, dependencies and shared project knowledge.' },
  atlassian: { title: 'Jira & Confluence', description: 'Work with issues, projects and documentation.', connection: 'atlassian' },
  jira: { title: 'Jira & Confluence', description: 'Work with issues, projects and documentation.', connection: 'atlassian' },
  github: { title: 'GitHub', description: 'Work with connected repositories.', connection: 'github' },
  slack: { title: 'Slack', description: 'Work with your connected Slack workspace.', connection: 'slack' },
  credentials: { title: 'Connected accounts', description: 'Use access you have configured for your agents.' },
  platform: { title: 'ADP workspace', description: 'Check your work, agents, delivery flows and budget.' },
};

const tools: Record<string, [string, string]> = {
  'websearch.search': ['Web Search', 'Find relevant web pages and source links.'],
  'websearch.answer': ['Web Answer', 'Get an answer grounded in public web sources, with citations.'],
  'browser.start': ['Open browser', 'Open a website and capture its initial view.'],
  'browser.inspect': ['Inspect page', 'Read the latest captured page view and available actions.'],
  'browser.step': ['Interact with page', 'Follow links, navigate, scroll or wait for content, then capture a new view.'],
  'browser.close': ['Close browser', 'Finish a browser session and release its resources.'],
  'code_interpreter.start': ['Start sandbox', 'Create an isolated environment for running code.'],
  'code_interpreter.execute': ['Run code', 'Execute code inside an existing sandbox.'],
  'code_interpreter.file': ['Sandbox files', 'Read and write files in a sandbox.'],
  'code_interpreter.result': ['Code results', 'Retrieve the output of a code execution.'],
  'code_interpreter.close': ['Close sandbox', 'Finish a sandbox session and release its resources.'],
  'knowledge.search': ['Search code & knowledge', 'Find relevant code and project knowledge.'],
  'knowledge.browse': ['Browse code', 'Explore indexed repositories and files.'],
  'knowledge.understand': ['Understand code', 'Explain how a codebase or component works.'],
  'knowledge.impact': ['Assess change impact', 'Explore dependencies affected by a code change.'],
  'knowledge.secure': ['Review code security', 'Examine code for security concerns.'],
  'knowledge.experience': ['Find past experience', 'Retrieve lessons from previous work.'],
  'knowledge.remember': ['Save project knowledge', 'Keep useful findings for future work.'],
  'atlassian.search_jira': ['Search Jira issues', 'Find issues using a Jira query.'],
  'atlassian.get_jira_issue': ['Read Jira issue', 'Read an issue and its details.'],
  'jira.get_issue': ['Read Jira issue', 'Read an issue and its details.'],
  'credentials.assume_role': ['Use connected AWS role', 'Give an agent temporary access through a connected AWS role.'],
  'credentials.materialize': ['Use connected credentials', 'Make an authorized connection available to an agent.'],
  'platform.my_agent_runs': ['My agent runs', 'View the status of your agent runs.'],
  'platform.my_budget': ['My budget', 'Check your available budget and spending.'],
  'platform.my_flows': ['My delivery flows', 'Check progress on your delivery flows.'],
  'platform.my_work_items': ['My work items', 'View work assigned to you.'],
};

function words(value: string): string {
  return value.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_./-]+/g, ' ')
    .replace(/\b(jira|github|slack|aws|api|url|id|adp)\b/gi, word => ({
      jira: 'Jira', github: 'GitHub', slack: 'Slack', aws: 'AWS', api: 'API', url: 'URL', id: 'ID', adp: 'ADP',
    })[word.toLowerCase()] ?? word)
    .replace(/^./, letter => letter.toUpperCase());
}

export function presentTool(name: string) {
  const [family, ...rest] = name.split('.');
  const group = families[family] ?? { title: words(family), description: 'Tools provided by this connected service.' };
  const [title, description] = tools[name] ?? [words(rest.join('.') || name), `Use this ${group.title} capability from your ADP agents.`];
  return { family, group: group.title, groupDescription: group.description, connection: group.connection, title, description };
}

export function toolStatus(tool: ToolAccess): { kind: ToolStatus; label: string; explanation: string } {
  switch (tool.reason) {
    case 'tenant_disabled':
    case 'team_disabled':
    case 'not_allowed':
      return { kind: 'restricted', label: 'Restricted by organization', explanation: 'Your organization or team has not enabled this tool for you.' };
    case 'cost_policy_missing':
      return { kind: 'restricted', label: 'Admin setup needed', explanation: 'An administrator needs to configure a usage limit for this tool.' };
    case 'not_consented':
      return { kind: 'off', label: 'Disabled by you', explanation: 'Enable this tool to let your agents use it.' };
    case 'disconnected':
    case 'missing_scope':
    case 'jira_connection_unqualified':
      return { kind: 'connection', label: 'Connection needed', explanation: 'Connect or verify your account with the required permissions.' };
  }
  // Policy ready is insufficient when discovery is stale. Unknown reasons never become green.
  if (tool.ready && !tool.reason && !tool.discovery_reason) {
    return { kind: 'available', label: 'Available', explanation: 'Enabled for your agents. Usage limits and service availability still apply.' };
  }
  return { kind: 'unavailable', label: 'Unavailable', explanation: tool.discovery_reason
    ? 'The tool listing needs to refresh. If this persists, contact your administrator.'
    : 'ADP cannot currently make this tool available. Refresh to check again.' };
}
