package worker

import (
	"context"
	"time"
)

// keepLease renews the admitted attempt while local processing is busy. Renewal
// still uses the gateway's existing ownership, authorization and deadline checks.
// stop joins the heartbeat before Finish or publication can change the claim.
func keepLease(parent context.Context, interval time.Duration, renew func(context.Context) error) (context.Context, func() error, func()) {
	work, cancelWork := context.WithCancelCause(parent)
	heartbeat, cancelHeartbeat := context.WithCancel(work)
	done := make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-heartbeat.Done():
				return
			case <-ticker.C:
				if err := renew(heartbeat); err != nil {
					if heartbeat.Err() == nil {
						cancelWork(traceError("lease_renewal", err))
					}
					return
				}
			}
		}
	}()
	stop := func() error {
		cancelHeartbeat()
		<-done
		return context.Cause(work)
	}
	return work, stop, func() {
		_ = stop()
		cancelWork(context.Canceled)
	}
}

func (gateway *Gateway) collectionLease(ctx context.Context) (context.Context, func() error, func()) {
	path, lease := gateway.JobPath+"/renew", gateway.lease()
	return keepLease(ctx, 30*time.Second, func(ctx context.Context) error {
		return gateway.renewLease(ctx, path, lease)
	})
}

func (gateway *Gateway) renewLease(ctx context.Context, path string, lease map[string]any) error {
	gateway.pageLeaseMu.Lock()
	defer gateway.pageLeaseMu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	var renewed map[string]any
	return gateway.call(ctx, "POST", path, lease, &renewed)
}
