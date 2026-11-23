import { DEVELOPMENT_TIMEOUT_MS } from "./timeouts.js";
import { runDeveloper, type DeveloperTask } from "./developer.js";
import { withGitHubTokenRenewal } from "./token-lifecycle.js";
import { parseDeveloperNodeScope } from "./developer-scope.js";

async function main() {
  const embedded = process.argv.includes("--embedded");
  const value = (flag: string) => { const i = process.argv.indexOf(flag); return i >= 0 ? process.argv[i + 1] : undefined; };
  const task: DeveloperTask = {
    provider: process.env.ADP_REPOSITORY_PROVIDER === "gitlab" ? "gitlab" : "github",
    persona: process.env.AGENT_TYPE === "agent-codex-architect" ? "architect" : "developer",
    repository: value("--repo") ?? process.env.TARGET_REPO ?? "",
    baseBranch: value("--base"),
    defaultBranch: process.env.ADP_GITLAB_DEFAULT_BRANCH,
    issue: Number(value("--issue") ?? process.env.ISSUE_NUMBER),
    workspace: value("--workspace") ?? process.cwd(),
    model: process.env.ADP_MODEL_RESOLVED ?? (process.env.AGENT_TYPE === "agent-codex-architect"
      ? process.env.CODEX_ARCHITECT_MODEL ?? "openai.gpt-6-astra"
      : process.env.CODEX_DEVELOPER_MODEL ?? "openai.gpt-6-sol"),
    baseUrl: embedded ? `http://127.0.0.1:${process.env.SIGV4_PROXY_PORT ?? "9090"}/openai/v1` : process.env.OPENAI_BASE_URL,
    apiKey: embedded ? "sigv4-proxy-placeholder" : process.env.OPENAI_API_KEY,
    // The developer owns most of the story's model time; the reviewer finishes.
    // Same env family as CODEX_REVIEWER_TURN_TIMEOUT_MS on the ScaledJob.
    timeoutMs: Number(process.env.CODEX_DEVELOPER_TURN_TIMEOUT_MS ??
      (process.env.AGENT_TYPE === "agent-codex-architect" ? 180 * 60 * 1000 : DEVELOPMENT_TIMEOUT_MS)),
    maxTurns: process.env.CODEX_DEVELOPER_MAX_TURNS === undefined
      ? undefined : Number(process.env.CODEX_DEVELOPER_MAX_TURNS),
  };
  if (embedded && task.persona === "developer") {
    task.nodeScope = parseDeveloperNodeScope(process.env.ADP_DEVELOPER_NODE_CONTEXT, {
      repository: task.repository, issue: task.issue,
      flowId: process.env.ADP_BOARD_FLOW_ID, nodeAddress: process.env.ADP_BOARD_NODE_ADDRESS,
    });
  }
  if (embedded && process.env.ADP_REPOSITORY_CONTEXT) {
    const moduleUrl = new URL("../../dist/repository-context.js", import.meta.url).href;
    const loaded = await import(moduleUrl);
    task.repositoryContext = (loaded.default ?? loaded).repositoryContextPrompt(
      process.env.ADP_REPOSITORY_CONTEXT,
      { provider: task.provider, repository: task.repository, issue: task.issue,
        ...(task.provider === "gitlab" ? { repositoryId: process.env.ADP_GITLAB_PROJECT_ID, instance: process.env.ADP_GITLAB_INSTANCE } : {}) },
      process.env.AGENT_TYPE ?? "",
    );
  }
  if (!embedded && !value("--workspace")) throw new Error("Standalone execution requires --workspace pointing to a new clone directory");
  // Use the same broker/token-file renewal already used by the Codex reviewer.
  // Mediated credentials require their typed tools; do not silently bypass them.
  if (process.env.ADP_TOKEN_MODE === "mediated") throw new Error("Codex shell developer requires the shared worker's scoped GitHub token mode");
  const withCredentials = task.provider === "gitlab" ? async <T>(work: () => Promise<T>) => work() : withGitHubTokenRenewal;
  const result = embedded
    ? await withCredentials(async () => {
        const moduleUrl = new URL("../../dist/codex-developer-reporting.js", import.meta.url).href;
        const shared = await import(moduleUrl);
        const reporter = await (shared.default ?? shared).createCodexDeveloperReporter({ ...task, persona: `agent-codex-${task.persona}` });
        try {
          const result = await runDeveloper(task, true, reporter);
          await reporter.finish(result);
          return result;
        } catch (error) {
          await reporter.fail(error);
          throw error;
        }
      })
    : await runDeveloper(task);
  console.log(JSON.stringify(result));
}
main().catch(error => { console.error("Codex developer failed:", error); process.exitCode = 1; });
