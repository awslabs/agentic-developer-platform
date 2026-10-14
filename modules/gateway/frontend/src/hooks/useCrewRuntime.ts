import { useEffect, useState } from 'react';
import { useLocalStorage } from '@/hooks/useLocalStorage';
import { apiClient } from '@/services/api';

export type CrewRuntimeChoice = 'adp-assistant' | 'kirocrew-eks';

export function useCrewRuntime() {
  const [storedChoice, setStoredChoice] = useLocalStorage<CrewRuntimeChoice>('adp_crew_runtime', 'adp-assistant');
  const [allowed, setAllowed] = useState(false);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let current = true;
    apiClient.get<{ allowed_targets: string[] }>('/crew/runtime').then(result => {
      if (current) setAllowed(Array.isArray(result.allowed_targets) && result.allowed_targets.includes('eks-pod'));
    }).catch(() => { if (current) setAllowed(false); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, []);

  const choice = allowed && storedChoice === 'kirocrew-eks' ? storedChoice : 'adp-assistant';
  return { choice, setChoice: setStoredChoice, allowed, loading };
}
