import { getInsightEvents, type InsightEvent } from '@/services/insightsEvents';
import { listSourceBindings, pipelineEnvironment, type SharedProductProfile } from '@/services/products';

export type DeploymentEvidence = { rows: Record<string, InsightEvent | null>; limited: boolean; start: string; end: string };
export async function loadProductDeploymentEvidence(productId: string, profile: SharedProductProfile): Promise<DeploymentEvidence> {
  const end = new Date().toISOString();
  const start = new Date(Date.parse(end) - 29 * 86400000).toISOString();
  const pipelines = (profile.delivery?.pipelines ?? []).filter(pipeline => pipeline.purpose === 'deployment' && pipelineEnvironment(profile, pipeline));
  const repositories = profile.resources.filter(repo => pipelines.some(pipeline => pipeline.repository_id === repo.id));
  const projects = [...new Set(repositories.flatMap(repo => repo.bindings.map(binding => binding.project_id)))];
  const rows: Record<string, InsightEvent | null> = Object.fromEntries(pipelines.map(pipeline => [pipeline.id, null]));
  let limited = projects.length > 20;
  // Bound a user-requested evidence read. A partial result is explicitly labelled.
  for (const projectId of projects.slice(0, 20)) {
    try {
      const bindings = await listSourceBindings(productId, projectId);
      let cursor: string | undefined;
      const seen = new Set<string>();
      for (let page = 0; page < 10; page++) {
        const result = await getInsightEvents(productId, projectId, start, end, undefined, 'deployment_attempt', cursor);
        for (const pipeline of pipelines) {
          const repo = repositories.find(item => item.id === pipeline.repository_id)!;
          const connections = bindings.items.filter(binding => repo.bindings.some(item => item.id === binding.id)
            && binding.selection?.provider === repo.provider && binding.selection.native_id === repo.native_id).map(binding => binding.selection?.connection_ref?.id);
          for (const event of result.items) {
            if (event.stage !== 'admitted' || event.event_type !== 'deployment_attempt' || event.source_system !== repo.provider
              || event.source_scope !== repo.native_id || !connections.includes(event.source_connection_id) || event.environment !== pipelineEnvironment(profile, pipeline)) continue;
            const old = rows[pipeline.id];
            const time = Date.parse(event.event_time ?? event.received_at);
            if (!Number.isFinite(time)) continue;
            if (!old || time > Date.parse(old.event_time ?? old.received_at)) rows[pipeline.id] = event;
          }
        }
        if (!result.next_cursor) break;
        if (seen.has(result.next_cursor) || page === 9) { limited = true; break; }
        seen.add(result.next_cursor); cursor = result.next_cursor;
      }
    } catch { limited = true; }
  }
  return { rows, limited, start, end };
}
