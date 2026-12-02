// Command reboot-worker performs queued reboots.
//
//	WORKER_DATABASE_URL  BFA's PostgreSQL
//	WORKER_REDIS_ADDR    Valkey address
//	WORKER_REDIS_PASSWORD
//	WORKER_DRIVER_URL    device driver, for example http://device-driver.bfa.svc.cluster.local:8090
//	WORKER_NAME          consumer name (default: host name)
package main

import (
	"context"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"

	"poc/workers/reboot/internal/driver"
	"poc/workers/reboot/internal/worker"
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	pool, err := pgxpool.New(ctx, os.Getenv("WORKER_DATABASE_URL"))
	if err != nil {
		log.Error("database", "err", err)
		os.Exit(1)
	}
	defer pool.Close()
	rdb := redis.NewClient(&redis.Options{Addr: os.Getenv("WORKER_REDIS_ADDR"), Password: os.Getenv("WORKER_REDIS_PASSWORD"), MaxRetries: -1})
	defer rdb.Close()

	name := os.Getenv("WORKER_NAME")
	if name == "" {
		name, _ = os.Hostname()
	}
	drv := &driver.Client{BaseURL: os.Getenv("WORKER_DRIVER_URL"), HTTP: &http.Client{}}
	log.Info("waiting for the device driver")
	if err := drv.WaitReady(ctx); err != nil {
		os.Exit(1)
	}
	w := &worker.Worker{DB: pool, Redis: rdb, Consumer: name, Log: log, Driver: drv}
	log.Info("reboot worker started", "consumer", name)
	if err := w.Run(ctx); err != nil {
		log.Error("worker stopped", "err", err)
		os.Exit(1)
	}
}
