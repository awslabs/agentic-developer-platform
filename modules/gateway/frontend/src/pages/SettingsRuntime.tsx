import { useCrewRuntime, type CrewRuntimeChoice } from '@/hooks/useCrewRuntime';
import CrewHostEnrollment from '@/components/chat/CrewHostEnrollment';

export default function SettingsRuntime() {
  const runtime = useCrewRuntime();
  return <main className="max-w-xl p-6">
    <h1 className="text-2xl font-semibold">Runtime</h1>
    <label className="mt-6 flex flex-col gap-2">Runtime
      <select aria-label="Runtime" disabled={runtime.loading} value={runtime.choice}
        onChange={event => runtime.setChoice(event.target.value as CrewRuntimeChoice)}>
        <option value="adp-assistant">ADP assistant</option>
        {runtime.allowed && <option value="kirocrew-eks">Kiro Crew on EKS</option>}
        {runtime.hostAllowed && <option value="kirocrew-ec2">Kiro Crew on my EC2 box</option>}
      </select>
    </label>
    {runtime.loading && <p role="status">Checking permitted runtimes…</p>}
    {!runtime.loading && runtime.hostAllowed && <CrewHostEnrollment />}
  </main>;
}
