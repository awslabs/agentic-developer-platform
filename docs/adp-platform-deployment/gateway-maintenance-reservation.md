# Reserve Gateway for external maintenance

Gateway Release Reservation shares the `gateway-release-dev` queue with Gateway,
webhook, worker-image and chat deployments. Chat deployment also updates Gateway's
ConfigMap and restarts its pods, so it participates even when the Gateway image
does not change. Pending releases remain queued and running work is not cancelled.

Prepare the maintenance plan and its required authority before reserving the lane.
The default window is 20 minutes. For operations with lengthy native qualification,
execution and teardown, select the bounded 45-minute window:

```bash
gh workflow run gateway-release-reservation.yml --repo aws-e/adp --ref main \
  -f duration_minutes=45
```

Record the resulting run ID and wait until its reservation job is running. Count
the window from that job's start time; queue time provides no reservation. Keep
the operation's own authorization and teardown deadlines within the usable window.
The workflow holds only the release queue and grants no cloud or native authority.
Direct maintenance outside Actions must coordinate with this same reservation.

Release the exact owned reservation when maintenance finishes:

```bash
gh run cancel <reservation-run-id> --repo aws-e/adp
```
