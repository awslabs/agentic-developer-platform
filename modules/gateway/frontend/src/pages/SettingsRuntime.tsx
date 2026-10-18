import { useCrewRuntime, type CrewRuntimeChoice } from '@/hooks/useCrewRuntime';
import CrewHostEnrollment from '@/components/chat/CrewHostEnrollment';

export default function SettingsRuntime() {
  const runtime = useCrewRuntime();
  return <main className="max-w-xl p-6">
    <h1 className="text-2xl font-semibold">Runtime</h1>
    <label className="mt-6 flex flex-col gap-2">Runtime
      <select aria-label="Runtime" disabled={runtime.loading} value={runtime.choice}
        onChange={event => runtime.setChoice(event.target.value as CrewRuntimeChoice)}>
        {runtime.options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    </label>
    <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
      The default for your next conversation. Claude Code and Kiro Crew on EKS make the conversation
      persistent and are stored on the session itself; change a running conversation from the chat header.
    </p>
    {runtime.loading && <p role="status">Checking permitted runtimes…</p>}
    {!runtime.loading && runtime.hostAllowed && <details className="mt-6">
      <summary className="cursor-pointer font-medium">Advanced: enroll my Crew box manually</summary>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
        Normally unnecessary: <a href="/settings/dev-box" className="underline">Open my Dev Box</a> enrolls the host automatically.
      </p>
      <CrewHostEnrollment />
    </details>}
  </main>;
}
