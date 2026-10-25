import { useQuery } from '@tanstack/react-query';
import { getFlowTimeline } from '@/services/orchestration';

export function useFlowTimeline(flowId: string, offset: number, enabled: boolean) {
  return useQuery({
    queryKey: ['orchestration', 'flow-timeline', flowId, offset],
    queryFn: ({ signal }) => getFlowTimeline(flowId, offset, signal),
    enabled, refetchInterval: enabled ? 30_000 : false, refetchOnWindowFocus: enabled ? 'always' : false,
  });
}
