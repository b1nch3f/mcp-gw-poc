// Package server implements BFA's gRPC API (bfa.design.md §5, §6).
//
// BFA trusts the correlation-id and approver-id metadata because Istio allows
// only MCP servers to call it, and only the MCP gateway to call MCP servers
// (bfa.design.md §10.3).
package server

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"regexp"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"

	bfav1 "poc/proto/gen/go/bfa/v1"
)

// RebootStream is the queue reboot jobs are published to. Tests use their own.
var RebootStream = "device.reboot"

var (
	deviceRe      = regexp.MustCompile(`^R[0-9]{1,6}$`)
	correlationRe = regexp.MustCompile(`^ex-[0-9a-f]{32}$`)
)

// Server implements bfav1.AgentBackendServer.
type Server struct {
	bfav1.UnimplementedAgentBackendServer
	DB  *pgxpool.Pool
	Log *slog.Logger
}

func meta(ctx context.Context, key string) string {
	md, _ := metadata.FromIncomingContext(ctx)
	if v := md.Get(key); len(v) == 1 {
		return v[0]
	}
	return ""
}

// GetDevice returns a device's current state.
func (s *Server) GetDevice(ctx context.Context, req *bfav1.GetDeviceRequest) (*bfav1.Device, error) {
	if !deviceRe.MatchString(req.GetDeviceId()) {
		return nil, status.Error(codes.InvalidArgument, "device_id must look like R1")
	}
	var d bfav1.Device
	err := s.DB.QueryRow(ctx, `SELECT device_id, name, site, status FROM devices WHERE device_id = $1`, req.GetDeviceId()).
		Scan(&d.DeviceId, &d.Name, &d.Site, &d.Status)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, status.Error(codes.NotFound, "no such device")
	}
	if err != nil {
		return nil, s.internal("get device", err)
	}
	return &d, nil
}

// RebootDevice records the reboot and queues it, in one transaction. It
// returns PROCESSING immediately; a worker performs the reboot.
func (s *Server) RebootDevice(ctx context.Context, req *bfav1.RebootDeviceRequest) (*bfav1.OperationResult, error) {
	corr, approver, device := meta(ctx, "correlation-id"), meta(ctx, "approver-id"), req.GetDeviceId()
	if !correlationRe.MatchString(corr) {
		return nil, status.Error(codes.InvalidArgument, "missing or invalid correlation-id")
	}
	if !deviceRe.MatchString(device) {
		return nil, status.Error(codes.InvalidArgument, "device_id must look like R1")
	}
	if approver == "" {
		return nil, status.Error(codes.PermissionDenied, "a reboot needs an employee's confirmation")
	}

	// A repeated correlation ID returns the existing operation and never runs
	// the reboot again (bfa.design.md §6).
	if existing, err := s.getOperation(ctx, corr); err == nil {
		return existing, nil
	} else if status.Code(err) != codes.NotFound {
		return nil, err
	}

	var result *bfav1.OperationResult
	err := pgx.BeginFunc(ctx, s.DB, func(tx pgx.Tx) error {
		var allowed bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM device_permissions WHERE person_id = $1 AND device_id = $2)`,
			approver, device).Scan(&allowed); err != nil {
			return err
		}
		if !allowed {
			// Same answer whether or not the device exists, so callers cannot
			// learn which devices exist.
			return status.Error(codes.PermissionDenied, "this employee may not reboot "+device)
		}
		if _, err := tx.Exec(ctx, `INSERT INTO operations (correlation_id, operation, resource_id, approver_id, status, detail)
			VALUES ($1, 'RebootDevice', $2, $3, 'PROCESSING', 'queued')`, corr, device, approver); err != nil {
			return err
		}
		payload, _ := json.Marshal(map[string]string{"correlation_id": corr, "device_id": device, "approver_id": approver})
		if _, err := tx.Exec(ctx, `INSERT INTO outbox (stream, payload) VALUES ($1, $2)`, RebootStream, payload); err != nil {
			return err
		}
		result = &bfav1.OperationResult{CorrelationId: corr, Status: bfav1.OperationResult_STATUS_PROCESSING,
			Operation: "RebootDevice", ResourceId: device, Detail: "queued"}
		return nil
	})
	var pgErr *pgconn.PgError
	switch {
	case err == nil:
		s.Log.Info("reboot queued", "correlation_id", corr, "device_id", device, "approver_id", approver)
		return result, nil
	case errors.As(err, &pgErr) && pgErr.Code == "23505" && pgErr.ConstraintName == "one_active_operation_per_device":
		return nil, status.Error(codes.FailedPrecondition, "device busy: "+device+" already has an operation in progress or awaiting a check")
	case errors.As(err, &pgErr) && pgErr.Code == "23505":
		// The same correlation ID arrived twice at the same moment.
		return s.getOperation(ctx, corr)
	case status.Code(err) != codes.Unknown:
		return nil, err
	default:
		return nil, s.internal("reboot device", err)
	}
}

// GetOperationStatus returns an operation by correlation ID.
func (s *Server) GetOperationStatus(ctx context.Context, req *bfav1.GetOperationStatusRequest) (*bfav1.OperationResult, error) {
	if !correlationRe.MatchString(req.GetCorrelationId()) {
		return nil, status.Error(codes.InvalidArgument, "invalid correlation_id")
	}
	return s.getOperation(ctx, req.GetCorrelationId())
}

func (s *Server) getOperation(ctx context.Context, corr string) (*bfav1.OperationResult, error) {
	var r bfav1.OperationResult
	var st string
	err := s.DB.QueryRow(ctx, `SELECT correlation_id, status, operation, resource_id, detail FROM operations WHERE correlation_id = $1`, corr).
		Scan(&r.CorrelationId, &st, &r.Operation, &r.ResourceId, &r.Detail)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, status.Error(codes.NotFound, "no such operation")
	}
	if err != nil {
		return nil, s.internal("get operation", err)
	}
	r.Status = bfav1.OperationResult_Status(bfav1.OperationResult_Status_value["STATUS_"+st])
	return &r, nil
}

func (s *Server) internal(what string, err error) error {
	s.Log.Error(what, "err", err)
	return status.Error(codes.Internal, "internal error")
}
