# Shared AgentCore memory: operator verification handoff

This is a repository test and live-verification handoff for #7210. It does not authorize deployment, select a target, or prove that an AgentCore memory exists. #7217 owns live acceptance; obtain its approved target, two distinct owner fixtures, region, strategy, budgets, cleanup scope and deployment revision privately before running service calls. Do not publish target identifiers, URLs, receipts containing private identities, or customer content here.

## Repository checks

From `modules/gateway`, after `uv sync --extra dev`, run the local mounted-route and emulator tests with **test-only** credentials (they must not target AWS):

```bash
AWS_EC2_METADATA_DISABLED=true AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing AWS_DEFAULT_REGION=us-east-1 \
  uv run --no-sync pytest tests/agentauth/test_agentcore_capture_status.py \
  tests/agentauth/test_agentcore_management_route.py tests/agentauth/test_agentcore_model_route.py \
  tests/agentauth/test_agentcore_migration.py -q
```

These checks use local DynamoDB emulation and mocked AgentCore responses. Passing tests do **not** prove service propagation, cloud pricing or deployed isolation.

## Live observation, only after #7217 approval

All requests below require the authenticated gateway session owned by the test user; callers do not provide AgentCore memory ID, namespace, actor or strategy. Record the deployed revision, time window, selected private target and cleanup receipt in #7217's protected evidence. Use fixture text without personal data.

1. Run an eligible, consented turn through each supported assistant. Keep the gateway capture `receipt_id` from the completion response, not the assistant's prose. Query `GET /chat/sessions/{session_id}/agentcore-memory/captures/{receipt_id}`. `phase: captured` or `event_accepted` is pending; `service_event_id` ties accepted work to the service but is **not** extraction. Only `status: available`, `coverage: verified` and a scoped `record_id` establish readback from a matching service record. Repeat with bounded polling. Record `X-ADP-Memory-Coverage` on both model responses and check that tool calls, streaming and cancellation retain their ordinary protocol.
2. On an owned record obtained from `GET /chat/sessions/{session_id}/agentcore-memory`, submit a correction using its `revision`. Save the returned `receipt_id` and `service_event_id`; query `GET /chat/sessions/{session_id}/agentcore-memory/{record_id}/operations/{receipt_id}`. `service_record_verified` requires matching owner namespace, configured strategy, receipt marker, current epoch and a separate extracted record. `extraction_pending` does not prove service visibility. Assert the old inference no longer wins even while extraction is delayed.
3. Delete the owned record with its current `revision`. Query the same operation-status path with the deletion receipt. `deletion_requested` means the original is still readable; `target_absent` is **partial** readback of that ID, not proof that other extracted records, queued work, checkpoints or unseen Crew-local files were erased. Check gateway recall filtering, known service records, delayed ingestion and the separate managed-checkpoint policy. Keep cleanup pending until the authorized operator independently verifies every required target.
4. Repeat the read, correction, deletion and status requests as the second owner and after revocation. Require indistinguishable non-enumerating denial for foreign and missing receipts/records; do not accept a model-generated statement as the oracle. Inject service failure and verify `unavailable`, never an empty store or a completed write.

Measure added recall latency and gateway model quotes/usage against the same model and turn without recall. The quote includes injected text, but AgentCore-managed extraction and retrieval costs are **separate** and not priced by this gateway response. Report private service billing/usage measurements and any missing attribution as unknown, not zero. Restore any modified test records and disable new admission during rollback; preserve receipt, owner epoch and migration journal so stale events cannot silently reappear. Do not claim full erasure of unseen local files.
