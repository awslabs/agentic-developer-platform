import type { CodexOptions } from '@openai/codex-sdk';

/** The gateway owns the model deadline and usage settlement. A disconnected
 * stream may already be charged: neither the SDK nor our host may replay it.
 * Leave pre-admission HTTP retries intact (including budget_check_unavailable).
 * https://developers.openai.com/codex/config-sample
 */
export function meteredModelConfig(instructions: string, baseUrl = 'http://127.0.0.1:9090/openai/v1'): CodexOptions['config'] {
  return {
    developer_instructions: instructions,
    model_provider: 'adp-gateway',
    model_providers: { 'adp-gateway': {
      name: 'ADP Gateway', base_url: baseUrl, wire_api: 'responses', env_key: 'CODEX_API_KEY',
      stream_max_retries: 0,
      // Exceed the gateway's maximum 1440s operation window plus finalization.
      // SSE comments keep sockets alive but do not reset the SDK event timer.
      stream_idle_timeout_ms: 1500000,
    } },
  };
}
