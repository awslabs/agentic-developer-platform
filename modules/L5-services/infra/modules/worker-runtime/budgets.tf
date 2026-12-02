locals {
  # Operator candidates retain at most 240 seconds from admission. The worker
  # cancels at that original deadline and reserves 30 seconds inside its existing
  # 300-second setup lease to retain failed/uncertain outcomes. This invocation
  # budget also leaves room for startup; it does not extend native authority.
  transform_worker_timeout_seconds = 300
}
