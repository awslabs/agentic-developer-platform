import { useEffect, useState } from 'react';
import { useLocalStorage } from '@/hooks/useLocalStorage';
import { apiClient } from '@/services/api';

export type CrewRuntimeChoice = 'adp-assistant' | 'kirocrew-eks' | 'kirocrew-ec2';

export function useCrewRuntime() {
  const [storedChoice, setStoredChoice] = useLocalStorage<CrewRuntimeChoice>('adp_crew_runtime', 'adp-assistant');
  const [allowed, setAllowed] = useState(false);
  const [hostAllowed, setHostAllowed] = useState(false);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let current = true;
    apiClient.get<{ allowed_targets: string[] }>('/crew/runtime').then(result => {
      if (current) {
        const targets = Array.isArray(result.allowed_targets) ? result.allowed_targets : [];
        setAllowed(targets.includes('eks-pod'));
        setHostAllowed(targets.includes('ec2-instance'));
      }
    }).catch(() => { if (current) { setAllowed(false); setHostAllowed(false); } })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, []);

  const choice = (allowed && storedChoice === 'kirocrew-eks') || (hostAllowed && storedChoice === 'kirocrew-ec2')
    ? storedChoice : 'adp-assistant';
  return { choice, setChoice: setStoredChoice, allowed, hostAllowed, loading };
}
