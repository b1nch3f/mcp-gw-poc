// Package worker performs queued reboots (bfa.design.md §6).
//
// Each reboot runs at most once:
//   - A job is started only if its operation is still "queued"; claiming it
//     and starting it is one conditional update.
//   - The driver is called once. "Not sent" means FAILED; anything unclear
//     means UNKNOWN. Nothing is retried.
//   - A job delivered again after it was started (for example after a
//     worker crash) is marked UNKNOWN, never resent.
//   - UNKNOWN keeps the device locked until a person checks it.
package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	Stream     = "device.reboot"
	DeadStream = "device.reboot.dead"
	Group      = "reboot-workers"
)

// Job is one queued reboot.
type Job struct {
	CorrelationID string `json:"correlation_id"`
	DeviceID      string `json:"device_id"`
	ApproverID    string `json:"approver_id"`
}

// Driver performs device actions. See package driver.
type Driver interface {
	Reboot(ctx context.Context, deviceID string) (uptimeBefore float64, err error)
	Uptime(ctx context.Context, deviceID string) (uptime float64, reachable bool)
}

// Errors from Driver.Reboot.
var (
	ErrNotSent = errors.New("reboot not sent")
	ErrUnclear = errors.New("reboot outcome unclear")
)

// Worker consumes reboot jobs.
type Worker struct {
	DB       *pgxpool.Pool
	Redis    *redis.Client
	Driver   Driver
	Consumer string
	Log      *slog.Logger
	// WaitFor is how long to wait for a device to come back (default 5m).
	WaitFor time.Duration
	// PollEvery is how often to check the device while waiting (default 5s).
	PollEvery time.Duration
	// ClaimIdle is how long a job may sit unacknowledged before another
	// worker takes it over (default 2m). Busy workers keep refreshing their
	// claim, so this only catches crashed workers.
	ClaimIdle time.Duration
	// Concurrency limits reboots in progress at once (default 4).
	Concurrency int
}

func (w *Worker) defaults() {
	if w.WaitFor == 0 {
		w.WaitFor = 5 * time.Minute
	}
	if w.PollEvery == 0 {
		w.PollEvery = 5 * time.Second
	}
	if w.ClaimIdle == 0 {
		w.ClaimIdle = 2 * time.Minute
	}
	if w.Concurrency == 0 {
		w.Concurrency = 4
	}
}

// Run consumes jobs until ctx is cancelled.
func (w *Worker) Run(ctx context.Context) error {
	w.defaults()
	if err := w.Redis.XGroupCreateMkStream(ctx, Stream, Group, "0").Err(); err != nil && err.Error() != "BUSYGROUP Consumer Group name already exists" {
		return fmt.Errorf("create consumer group: %w", err)
	}
	slots := make(chan struct{}, w.Concurrency)
	lastReclaim := time.Time{}
	for ctx.Err() == nil {
		if time.Since(lastReclaim) > 30*time.Second {
			w.reclaim(ctx, slots)
			lastReclaim = time.Now()
		}
		res, err := w.Redis.XReadGroup(ctx, &redis.XReadGroupArgs{
			Group: Group, Consumer: w.Consumer, Streams: []string{Stream, ">"}, Count: 1, Block: 5 * time.Second,
		}).Result()
		if errors.Is(err, redis.Nil) || ctx.Err() != nil {
			continue
		}
		if err != nil {
			w.Log.Error("read jobs", "err", err)
			time.Sleep(2 * time.Second)
			continue
		}
		for _, s := range res {
			for _, m := range s.Messages {
				w.dispatch(ctx, slots, m)
			}
		}
	}
	return nil
}

// reclaim takes over jobs left unacknowledged by crashed workers.
func (w *Worker) reclaim(ctx context.Context, slots chan struct{}) {
	msgs, _, err := w.Redis.XAutoClaim(ctx, &redis.XAutoClaimArgs{
		Stream: Stream, Group: Group, Consumer: w.Consumer, MinIdle: w.ClaimIdle, Start: "0-0", Count: 10,
	}).Result()
	if err != nil {
		if !errors.Is(err, redis.Nil) {
			w.Log.Error("reclaim jobs", "err", err)
		}
		return
	}
	for _, m := range msgs {
		w.Log.Warn("took over a job from another worker", "message_id", m.ID)
		w.dispatch(ctx, slots, m)
	}
}

func (w *Worker) dispatch(ctx context.Context, slots chan struct{}, m redis.XMessage) {
	slots <- struct{}{}
	go func() {
		defer func() { <-slots }()
		w.Handle(ctx, m)
	}()
}

// Handle processes one message and acknowledges it once its outcome is
// recorded.
func (w *Worker) Handle(ctx context.Context, m redis.XMessage) {
	raw, _ := m.Values["job"].(string)
	var job Job
	if err := json.Unmarshal([]byte(raw), &job); err != nil || job.CorrelationID == "" || job.DeviceID == "" {
		w.Log.Error("unreadable job; moving to the dead-letter stream", "message_id", m.ID)
		w.Redis.XAdd(ctx, &redis.XAddArgs{Stream: DeadStream, Values: map[string]any{"job": raw, "from": m.ID}})
		w.ack(ctx, m.ID)
		return
	}
	log := w.Log.With("correlation_id", job.CorrelationID, "device_id", job.DeviceID)

	// Keep this job claimed while it is being worked on, so a long reboot is
	// not mistaken for a crashed worker.
	hbCtx, stopHeartbeat := context.WithCancel(ctx)
	defer stopHeartbeat()
	go w.heartbeat(hbCtx, m.ID, job.CorrelationID)

	if err := w.run(ctx, job, log); err != nil {
		log.Error("job not finished; leaving it for a check", "err", err)
		return // not acknowledged: it will be taken over and marked UNKNOWN
	}
	w.ack(ctx, m.ID)
}

func (w *Worker) run(ctx context.Context, job Job, log *slog.Logger) error {
	// Claim: only a queued operation may start.
	tag, err := w.DB.Exec(ctx, `UPDATE operations SET detail = 'sending reboot', updated_at = now()
		WHERE correlation_id = $1 AND status = 'PROCESSING' AND detail = 'queued'`, job.CorrelationID)
	if err != nil {
		return err
	}
	if tag.RowsAffected() == 0 {
		// Delivered again after it was started, or already finished.
		tag, err := w.DB.Exec(ctx, `UPDATE operations SET status = 'UNKNOWN',
			detail = 'job delivered again after the reboot was started; check the device', updated_at = now()
			WHERE correlation_id = $1 AND status = 'PROCESSING'`, job.CorrelationID)
		if err != nil {
			return err
		}
		if tag.RowsAffected() > 0 {
			log.Warn("job delivered again after it started; marked UNKNOWN, not resent")
		} else {
			log.Info("job already finished; ignoring duplicate")
		}
		return nil
	}

	_, _ = w.DB.Exec(ctx, `UPDATE devices SET status = 'rebooting' WHERE device_id = $1`, job.DeviceID)
	before, err := w.Driver.Reboot(ctx, job.DeviceID)
	switch {
	case errors.Is(err, ErrNotSent):
		log.Warn("reboot not sent", "err", err)
		_, _ = w.DB.Exec(ctx, `UPDATE devices SET status = 'online' WHERE device_id = $1`, job.DeviceID)
		return w.finish(ctx, job, "FAILED", "reboot not sent: "+err.Error())
	case err != nil:
		log.Warn("reboot outcome unclear", "err", err)
		return w.finish(ctx, job, "UNKNOWN", "reboot outcome unclear: "+err.Error())
	}
	log.Info("reboot sent; waiting for the device", "uptime_before", before)
	if _, err := w.DB.Exec(ctx, `UPDATE operations SET detail = 'reboot sent; waiting for the device', updated_at = now()
		WHERE correlation_id = $1 AND status = 'PROCESSING'`, job.CorrelationID); err != nil {
		return err
	}

	start := time.Now()
	deadline := start.Add(w.WaitFor)
	for time.Now().Before(deadline) {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(w.PollEvery):
		}
		// Proof of a restart: reachable again with a lower uptime than before.
		if up, ok := w.Driver.Uptime(ctx, job.DeviceID); ok && up < before {
			_, _ = w.DB.Exec(ctx, `UPDATE devices SET status = 'online' WHERE device_id = $1`, job.DeviceID)
			secs := int(time.Since(start).Seconds())
			log.Info("device rebooted and back online", "seconds", secs)
			return w.finish(ctx, job, "SUCCEEDED", fmt.Sprintf("rebooted; back online after %ds", secs))
		}
	}
	_, _ = w.DB.Exec(ctx, `UPDATE devices SET status = 'offline' WHERE device_id = $1`, job.DeviceID)
	return w.finish(ctx, job, "UNKNOWN", "reboot sent but the device did not come back in time; check it")
}

func (w *Worker) finish(ctx context.Context, job Job, status, detail string) error {
	_, err := w.DB.Exec(ctx, `UPDATE operations SET status = $2, detail = $3, updated_at = now()
		WHERE correlation_id = $1 AND status = 'PROCESSING'`, job.CorrelationID, status, detail)
	return err
}

func (w *Worker) ack(ctx context.Context, id string) {
	if err := w.Redis.XAck(ctx, Stream, Group, id).Err(); err != nil {
		w.Log.Error("acknowledge job", "message_id", id, "err", err)
	}
}

func (w *Worker) heartbeat(ctx context.Context, msgID, corr string) {
	t := time.NewTicker(w.ClaimIdle / 4)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			// Re-claiming a message to ourselves resets its idle time.
			w.Redis.XClaimJustID(ctx, &redis.XClaimArgs{Stream: Stream, Group: Group, Consumer: w.Consumer, MinIdle: 0, Messages: []string{msgID}})
			_, _ = w.DB.Exec(ctx, `UPDATE operations SET updated_at = now() WHERE correlation_id = $1 AND status = 'PROCESSING'`, corr)
		}
	}
}
