// Package outbox publishes saved jobs to Redis Streams (bfa.design.md §6).
//
// A job is saved in the same transaction as its operation, then published
// here. If publishing succeeds but marking it sent fails, it is published
// again; workers check the correlation ID before acting, so a duplicate never
// runs a reboot twice.
package outbox

import (
	"context"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

// Relay publishes unsent jobs.
type Relay struct {
	DB    *pgxpool.Pool
	Redis *redis.Client
	Log   *slog.Logger
}

// Run publishes jobs until ctx is cancelled.
func (r *Relay) Run(ctx context.Context) {
	t := time.NewTicker(500 * time.Millisecond)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		if err := r.publishBatch(ctx); err != nil && ctx.Err() == nil {
			r.Log.Error("publish outbox", "err", err)
		}
	}
}

func (r *Relay) publishBatch(ctx context.Context) error {
	return pgx.BeginFunc(ctx, r.DB, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx, `SELECT id, stream, payload::text FROM outbox
			WHERE sent_at IS NULL ORDER BY id LIMIT 50 FOR UPDATE SKIP LOCKED`)
		if err != nil {
			return err
		}
		type job struct {
			id      int64
			stream  string
			payload string
		}
		var jobs []job
		for rows.Next() {
			var j job
			if err := rows.Scan(&j.id, &j.stream, &j.payload); err != nil {
				rows.Close()
				return err
			}
			jobs = append(jobs, j)
		}
		rows.Close()
		for _, j := range jobs {
			if err := r.Redis.XAdd(ctx, &redis.XAddArgs{Stream: j.stream, Values: map[string]any{"job": j.payload}}).Err(); err != nil {
				return err
			}
			if _, err := tx.Exec(ctx, `UPDATE outbox SET sent_at = now() WHERE id = $1`, j.id); err != nil {
				return err
			}
			r.Log.Info("job published", "stream", j.stream, "outbox_id", j.id)
		}
		return nil
	})
}
