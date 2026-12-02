package worker

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

// Needs BFA's PostgreSQL (with its schema) and Valkey:
//
//	kubectl -n bfa port-forward svc/bfa-postgres 56432:5432 &
//	kubectl -n bfa port-forward svc/valkey 56379:6379 &
//	BFA_TEST_DATABASE_URL=postgres://bfa:bfa-dev@localhost:56432/bfa BFA_TEST_REDIS=localhost:56379 go test ./...

type fakeDriver struct {
	mu        sync.Mutex
	reboots   int
	rebootErr error
	before    float64
	after     float64
	reachable bool
}

func (f *fakeDriver) Reboot(context.Context, string) (float64, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.reboots++
	return f.before, f.rebootErr
}

func (f *fakeDriver) Uptime(context.Context, string) (float64, bool) {
	return f.after, f.reachable
}

type env struct {
	db *pgxpool.Pool
	w  *Worker
}

func setup(t *testing.T, d *fakeDriver) *env {
	t.Helper()
	url, raddr := os.Getenv("BFA_TEST_DATABASE_URL"), os.Getenv("BFA_TEST_REDIS")
	if url == "" || raddr == "" {
		t.Skip("BFA_TEST_DATABASE_URL and BFA_TEST_REDIS not set")
	}
	pool, err := pgxpool.New(context.Background(), url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	rdb := redis.NewClient(&redis.Options{Addr: raddr, Password: "valkey-dev"})
	t.Cleanup(func() { rdb.Close() })
	w := &Worker{DB: pool, Redis: rdb, Driver: d, Consumer: "test", Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		WaitFor: 600 * time.Millisecond, PollEvery: 50 * time.Millisecond, ClaimIdle: 2 * time.Minute}
	w.defaults()
	return &env{db: pool, w: w}
}

func (e *env) queued(t *testing.T) (Job, string) {
	t.Helper()
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	var n int
	_ = e.db.QueryRow(context.Background(), `SELECT 100000 + (random() * 899999)::int`).Scan(&n)
	job := Job{CorrelationID: "ex-" + hex.EncodeToString(b), DeviceID: fmt.Sprintf("R%d", n), ApproverID: "alice"}
	ctx := context.Background()
	if _, err := e.db.Exec(ctx, `INSERT INTO devices (device_id, name, site) VALUES ($1, $1, 'test')`, job.DeviceID); err != nil {
		t.Fatal(err)
	}
	if _, err := e.db.Exec(ctx, `INSERT INTO operations (correlation_id, operation, resource_id, approver_id, status, detail)
		VALUES ($1, 'RebootDevice', $2, 'alice', 'PROCESSING', 'queued')`, job.CorrelationID, job.DeviceID); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(job)
	return job, string(raw)
}

func (e *env) state(t *testing.T, job Job) (string, string, string) {
	t.Helper()
	var st, detail, dev string
	if err := e.db.QueryRow(context.Background(), `SELECT o.status, o.detail, d.status FROM operations o
		JOIN devices d ON d.device_id = o.resource_id WHERE o.correlation_id = $1`, job.CorrelationID).Scan(&st, &detail, &dev); err != nil {
		t.Fatal(err)
	}
	return st, detail, dev
}

func msg(raw string) redis.XMessage {
	return redis.XMessage{ID: "0-1", Values: map[string]any{"job": raw}}
}

func TestOutcomes(t *testing.T) {
	cases := []struct {
		name       string
		driver     *fakeDriver
		wantStatus string
		wantDevice string
	}{
		{"rebooted and back", &fakeDriver{before: 500, after: 12, reachable: true}, "SUCCEEDED", "online"},
		{"not sent", &fakeDriver{rebootErr: fmt.Errorf("%w: connection refused", ErrNotSent)}, "FAILED", "online"},
		{"unclear", &fakeDriver{rebootErr: fmt.Errorf("%w: timeout", ErrUnclear)}, "UNKNOWN", "rebooting"},
		{"never comes back", &fakeDriver{before: 500, reachable: false}, "UNKNOWN", "offline"},
		{"reachable but never restarted", &fakeDriver{before: 500, after: 501, reachable: true}, "UNKNOWN", "offline"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			d := c.driver
			e := setup(t, d)
			job, raw := e.queued(t)
			e.w.Handle(context.Background(), msg(raw))
			st, detail, dev := e.state(t, job)
			if st != c.wantStatus || dev != c.wantDevice {
				t.Fatalf("status=%s device=%s detail=%q, want %s/%s", st, dev, detail, c.wantStatus, c.wantDevice)
			}
			if d.reboots != 1 {
				t.Fatalf("driver called %d times, want 1", d.reboots)
			}
		})
	}
}

func TestRedeliveryNeverReboots(t *testing.T) {
	t.Run("after it finished", func(t *testing.T) {
		d := &fakeDriver{before: 500, after: 10, reachable: true}
		e := setup(t, d)
		job, raw := e.queued(t)
		e.w.Handle(context.Background(), msg(raw))
		e.w.Handle(context.Background(), msg(raw))
		if st, _, _ := e.state(t, job); st != "SUCCEEDED" || d.reboots != 1 {
			t.Fatalf("status=%s reboots=%d", st, d.reboots)
		}
	})
	t.Run("after it started (worker crashed)", func(t *testing.T) {
		d := &fakeDriver{before: 500, after: 10, reachable: true}
		e := setup(t, d)
		job, raw := e.queued(t)
		if _, err := e.db.Exec(context.Background(), `UPDATE operations SET detail = 'reboot sent; waiting for the device' WHERE correlation_id = $1`, job.CorrelationID); err != nil {
			t.Fatal(err)
		}
		e.w.Handle(context.Background(), msg(raw))
		if st, _, _ := e.state(t, job); st != "UNKNOWN" || d.reboots != 0 {
			t.Fatalf("status=%s reboots=%d, want UNKNOWN and 0", st, d.reboots)
		}
	})
}

func TestUnreadableJobGoesToDeadLetters(t *testing.T) {
	d := &fakeDriver{}
	e := setup(t, d)
	before, _ := e.w.Redis.XLen(context.Background(), DeadStream).Result()
	e.w.Handle(context.Background(), msg("{not json"))
	after, _ := e.w.Redis.XLen(context.Background(), DeadStream).Result()
	if after != before+1 || d.reboots != 0 {
		t.Fatalf("dead letters %d -> %d, reboots %d", before, after, d.reboots)
	}
}
