// Command bfa runs the PoC's Backend for Agents.
//
//	BFA_LISTEN        gRPC address (default :9090)
//	BFA_DATABASE_URL  PostgreSQL connection URL
//	BFA_REDIS_ADDR    Redis address, for example valkey.bfa.svc.cluster.local:6379
//	BFA_REDIS_PASSWORD
package main

import (
	"context"
	"errors"
	"log/slog"
	"net"
	"os"
	"os/signal"
	"syscall"

	"github.com/redis/go-redis/v9"
	"google.golang.org/grpc"
	"google.golang.org/grpc/health"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"

	"poc/bfa/internal/db"
	"poc/bfa/internal/outbox"
	"poc/bfa/internal/server"
	bfav1 "poc/proto/gen/go/bfa/v1"
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	if err := run(log); err != nil {
		log.Error("bfa stopped", "err", err)
		os.Exit(1)
	}
}

func run(log *slog.Logger) error {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	url := os.Getenv("BFA_DATABASE_URL")
	if url == "" {
		return errors.New("BFA_DATABASE_URL is required")
	}
	pool, err := db.Open(ctx, url)
	if err != nil {
		return err
	}
	defer pool.Close()

	rdb := redis.NewClient(&redis.Options{Addr: os.Getenv("BFA_REDIS_ADDR"), Password: os.Getenv("BFA_REDIS_PASSWORD"), MaxRetries: -1}) // no automatic retries
	defer rdb.Close()
	go (&outbox.Relay{DB: pool, Redis: rdb, Log: log}).Run(ctx)

	addr := os.Getenv("BFA_LISTEN")
	if addr == "" {
		addr = ":9090"
	}
	lis, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	srv := grpc.NewServer()
	bfav1.RegisterAgentBackendServer(srv, &server.Server{DB: pool, Log: log})
	hs := health.NewServer()
	healthpb.RegisterHealthServer(srv, hs)

	go func() {
		<-ctx.Done()
		srv.GracefulStop()
	}()
	log.Info("bfa listening", "addr", addr)
	return srv.Serve(lis)
}
