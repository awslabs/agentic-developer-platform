import { useCrewRuntime } from '@/hooks/useCrewRuntime';
import OpenMyCrew from './OpenMyCrew';

export default function CrewRuntimeAction({ handoffUrl }: { handoffUrl: string }) {
  const runtime = useCrewRuntime();
  if (runtime.loading || !runtime.allowed || runtime.choice !== 'kirocrew-eks') return null;
  return <OpenMyCrew handoffUrl={handoffUrl} />;
}
