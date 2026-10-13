export function crewToolsServer(adapter: { baseUrl: string; secret: string }, runId: string | undefined) {
  if (!/^http:\/\/127\.0\.0\.1:[0-9]{1,5}$/.test(adapter.baseUrl) || !/^[a-f0-9]{64}$/.test(adapter.secret) ||
      !runId || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(runId)) {
    throw new Error('Scoped Crew tools adapter unavailable');
  }
  return { command: 'adp', args: ['mcp'], env: {
    ADP_CREW_TOOLS_URL: adapter.baseUrl, ADP_CREW_TOOLS_TOKEN: adapter.secret, ADP_CREW_RUN_ID: runId,
  } };
}
