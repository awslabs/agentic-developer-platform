# Chat logging: Amazon Comprehend cost and controls

At the default `standard` scrub level the gateway sends every logged prompt and
response through Comprehend `DetectPiiEntities` (`src/chat_logging/`). In Cost
Explorer this appears as `<region>-DetectPiiEntities` under Amazon Comprehend.
It is a gateway IRSA role call, not a Bedrock model call, so it does not appear
in the gateway usage or budget views.

## What drives cost

- Billing is per 100 characters with a 3 unit (300 character) minimum per
  synchronous request.
- The detector makes one request per string value in the request/response JSON.
- Chat and agent APIs re-send the whole conversation each turn, so the same text
  is scanned every turn.

## Controls in the code

| Control | Behaviour |
|---------|-----------|
| Structural keys skipped | Values of `role`, `type`, `model`, `stop_reason`, `stop_sequence`, `finish_reason`, `object` are not sent to Comprehend. |
| Result cache | Identical text (SHA-256 keyed, per process, bounded to about 16 MB of redacted text) is not re-scanned. Failures are never cached. |
| Per-org daily budget | `BG_CHAT_LOGGING_COMPREHEND_DAILY_CHAR_BUDGET_PER_ORG` (default `0`, unlimited). Counts billed characters (300 minimum per call) per org per UTC day. Over budget, that transcript side is replaced with `[PII:DETECTION_FAILED]` (fail closed, per #5672) and the log is flagged `pii_detection_failed`. |
| Attribution log | Each logged chat emits `Comprehend PII scan billed` with `org_id`, `user_id`, `model`, `comprehend_billed_chars`. |

The budget is held in memory per gateway pod and resets at UTC midnight or on
restart, so the effective org cap is the value multiplied by the replica count.
It is a cost brake, not an exact meter.

## Attributing spend

CloudWatch Logs Insights on the gateway log group:

```
fields org_id, user_id, comprehend_billed_chars
| filter message = "Comprehend PII scan billed"
| stats sum(comprehend_billed_chars) as chars by org_id, user_id
| sort chars desc
```

Cost is about `chars / 100 * $0.0001` (check current Comprehend pricing).

## Other levers

- `/adp/<env>/gateway/chat-logging-scrub-level` = `basic` removes all Comprehend
  calls but no longer redacts names or addresses in stored transcripts.
- `enable_chat_logging = false` stops transcript storage entirely.
- An AWS Budget on Amazon Comprehend is a backstop outside the application.
