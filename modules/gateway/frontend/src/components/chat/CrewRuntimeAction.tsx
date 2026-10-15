import { useCrewRuntime } from '@/hooks/useCrewRuntime';
import OpenMyCrew from './OpenMyCrew';
import OpenMyCrewBox from './OpenMyCrewBox';

export default function CrewRuntimeAction({ handoffUrl }: { handoffUrl: string }) {
  const runtime = useCrewRuntime();
  if (runtime.loading) return null;
  if (runtime.allowed && runtime.choice === 'kirocrew-eks') return <OpenMyCrew handoffUrl={handoffUrl} />;
  if (runtime.hostAllowed && runtime.choice === 'kirocrew-ec2') return <OpenMyCrewBox handoffUrl={handoffUrl} />;
  return null;
}
