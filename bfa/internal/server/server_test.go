package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"io"
	"log/slog"
	"net"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"

	"poc/bfa/internal/db"
	"poc/bfa/internal/outbox"
	bfav1 "poc/proto/gen/go/bfa/v1"
)

// Needs BFA's PostgreSQL and Valkey:
//
//	kubectl -n bfa port-forward svc/bfa-postgres 56432:5432 &
//	kubectl -n bfa port-forward svc/valkey 56379:6379 &
//	BFA_TEST_DATABASE_URL=postgres://bfa:bfa-dev@localhost:56432/bfa BFA_TEST_REDIS=localhost:56379 go test ./...
type env struct {
	client bfav1.AgentBackendClient
	db     *pgxpool.Pool
	redis  *redis.Client
	alice  string
	bob    string
	dev    [3]string
}

func hexID(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func corr() string { return "ex-" + hexID(16) }

func setup(t *testing.T) *env {
	t.Helper()
	url, raddr := os.Getenv("BFA_TEST_DATABASE_URL"), os.Getenv("BFA_TEST_REDIS")
	if url == "" || raddr == "" {
		t.Skip("BFA_TEST_DATABASE_URL and BFA_TEST_REDIS not set")
	}
	ctx := context.Background()
	pool, err := db.Open(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)

	// Never publish test jobs to the real queue.
	RebootStream = "test.device.reboot"
	e := &env{db: pool, alice: "alice-" + hexID(4), bob: "bob-" + hexID(4)}
	// Unique numeric device IDs per run.
	for i := range e.dev {
		var n int
		_ = pool.QueryRow(ctx, `SELECT 100000 + (random() * 899999)::int`).Scan(&n)
		e.dev[i] = "R" + itoa(n)
		if _, err := pool.Exec(ctx, `INSERT INTO devices (device_id, name, site) VALUES ($1, $1, 'test')`, e.dev[i]); err != nil {
			t.Fatal(err)
		}
		if _, err := pool.Exec(ctx, `INSERT INTO device_permissions (person_id, device_id) VALUES ($1, $2)`, e.alice, e.dev[i]); err != nil {
			t.Fatal(err)
		}
	}

	e.redis = redis.NewClient(&redis.Options{Addr: raddr, Password: "valkey-dev"})
	t.Cleanup(func() { e.redis.Close() })

	lis := bufconn.Listen(1 << 20)
	srv := grpc.NewServer()
	bfav1.RegisterAgentBackendServer(srv, &Server{DB: pool, Log: slog.New(slog.NewTextHandler(io.Discard, nil))})
	go func() { _ = srv.Serve(lis) }()
	t.Cleanup(srv.Stop)
	conn, err := grpc.NewClient("passthrough:///bufnet",
		grpc.WithContextDialer(func(context.Context, string) (net.Conn, error) { return lis.Dial() }),
		grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	e.client = bfav1.NewAgentBackendClient(conn)
	return e
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	s := ""
	for n > 0 {
		s = string(rune('0'+n%10)) + s
		n /= 10
	}
	return s
}

func callCtx(correlation, approver string) context.Context {
	md := metadata.Pairs()
	if correlation != "" {
		md.Set("correlation-id", correlation)
	}
	if approver != "" {
		md.Set("approver-id", approver)
	}
	return metadata.NewOutgoingContext(context.Background(), md)
}

func outboxCount(t *testing.T, e *env, c string) int {
	t.Helper()
	var n int
	if err := e.db.QueryRow(context.Background(), `SELECT count(*) FROM outbox WHERE payload->>'correlation_id' = $1`, c).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestReboot(t *testing.T) {
	e := setup(t)
	c := corr()

	res, err := e.client.RebootDevice(callCtx(c, e.alice), &bfav1.RebootDeviceRequest{DeviceId: e.dev[0]})
	if err != nil {
		t.Fatal(err)
	}
	if res.Status != bfav1.OperationResult_STATUS_PROCESSING || res.CorrelationId != c || res.ResourceId != e.dev[0] {
		t.Fatalf("result = %v", res)
	}
	if n := outboxCount(t, e, c); n != 1 {
		t.Fatalf("outbox jobs = %d", n)
	}

	t.Run("same correlation ID does not queue again", func(t *testing.T) {
		again, err := e.client.RebootDevice(callCtx(c, e.alice), &bfav1.RebootDeviceRequest{DeviceId: e.dev[0]})
		if err != nil || again.Status != bfav1.OperationResult_STATUS_PROCESSING {
			t.Fatalf("again = %v, %v", again, err)
		}
		if n := outboxCount(t, e, c); n != 1 {
			t.Fatalf("outbox jobs = %d, want 1", n)
		}
	})

	t.Run("second reboot of a busy device is rejected", func(t *testing.T) {
		_, err := e.client.RebootDevice(callCtx(corr(), e.alice), &bfav1.RebootDeviceRequest{DeviceId: e.dev[0]})
		if status.Code(err) != codes.FailedPrecondition {
			t.Fatalf("err = %v", err)
		}
	})

	t.Run("status by correlation ID", func(t *testing.T) {
		st, err := e.client.GetOperationStatus(context.Background(), &bfav1.GetOperationStatusRequest{CorrelationId: c})
		if err != nil || st.Status != bfav1.OperationResult_STATUS_PROCESSING {
			t.Fatalf("status = %v, %v", st, err)
		}
	})

	t.Run("UNKNOWN keeps the device locked", func(t *testing.T) {
		if _, err := e.db.Exec(context.Background(), `UPDATE operations SET status = 'UNKNOWN' WHERE correlation_id = $1`, c); err != nil {
			t.Fatal(err)
		}
		_, err := e.client.RebootDevice(callCtx(corr(), e.alice), &bfav1.RebootDeviceRequest{DeviceId: e.dev[0]})
		if status.Code(err) != codes.FailedPrecondition {
			t.Fatalf("err = %v", err)
		}
	})
}

func TestRebootRefusals(t *testing.T) {
	e := setup(t)
	cases := map[string]struct {
		corr, approver, device string
		want                   codes.Code
	}{
		"no approver":            {corr(), "", e.dev[1], codes.PermissionDenied},
		"approver not permitted": {corr(), e.bob, e.dev[1], codes.PermissionDenied},
		"no correlation ID":      {"", e.alice, e.dev[1], codes.InvalidArgument},
		"bad correlation ID":     {"ex-nope", e.alice, e.dev[1], codes.InvalidArgument},
		"bad device ID":          {corr(), e.alice, "R1; R2", codes.InvalidArgument},
		"unknown device":         {corr(), e.alice, "R999999999", codes.InvalidArgument},
		"unknown valid device":   {corr(), e.alice, "R9", codes.PermissionDenied},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := e.client.RebootDevice(callCtx(c.corr, c.approver), &bfav1.RebootDeviceRequest{DeviceId: c.device})
			if status.Code(err) != c.want {
				t.Fatalf("err = %v, want %v", err, c.want)
			}
		})
	}
}

func TestConcurrentRebootsOfOneDevice(t *testing.T) {
	e := setup(t)
	var wg sync.WaitGroup
	var mu sync.Mutex
	ok, busy := 0, 0
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := e.client.RebootDevice(callCtx(corr(), e.alice), &bfav1.RebootDeviceRequest{DeviceId: e.dev[2]})
			mu.Lock()
			defer mu.Unlock()
			switch status.Code(err) {
			case codes.OK:
				ok++
			case codes.FailedPrecondition:
				busy++
			default:
				t.Errorf("unexpected err %v", err)
			}
		}()
	}
	wg.Wait()
	if ok != 1 || busy != 9 {
		t.Fatalf("accepted=%d busy=%d, want 1 and 9", ok, busy)
	}
}

func TestOutboxPublishesToStream(t *testing.T) {
	e := setup(t)
	c := corr()
	if _, err := e.client.RebootDevice(callCtx(c, e.alice), &bfav1.RebootDeviceRequest{DeviceId: e.dev[1]}); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go (&outbox.Relay{DB: e.db, Redis: e.redis, Log: slog.New(slog.NewTextHandler(io.Discard, nil))}).Run(ctx)

	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		msgs, err := e.redis.XRevRangeN(context.Background(), RebootStream, "+", "-", 200).Result()
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range msgs {
			if job, _ := m.Values["job"].(string); job != "" && contains(job, c) {
				var sent bool
				_ = e.db.QueryRow(context.Background(), `SELECT sent_at IS NOT NULL FROM outbox WHERE payload->>'correlation_id' = $1`, c).Scan(&sent)
				if !sent {
					t.Fatal("published but not marked sent")
				}
				return
			}
		}
		time.Sleep(200 * time.Millisecond)
	}
	t.Fatal("job never reached the stream")
}

func contains(s, sub string) bool {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}
