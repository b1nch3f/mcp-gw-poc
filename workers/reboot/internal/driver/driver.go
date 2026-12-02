// Package driver calls the Rust device driver over HTTP, without retries.
package driver

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptrace"
	"strings"
	"sync/atomic"
	"time"

	"poc/workers/reboot/internal/worker"
)

// Client calls the device driver.
type Client struct {
	BaseURL string
	HTTP    *http.Client
}

// Reboot asks the driver to send one reboot command.
func (c *Client) Reboot(ctx context.Context, id string) (float64, error) {
	var written atomic.Bool
	ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{WroteRequest: func(httptrace.WroteRequestInfo) { written.Store(true) }})
	ctx, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/v1/devices/"+id+"/reboot", nil)
	if err != nil {
		return 0, err
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		if !written.Load() {
			return 0, fmt.Errorf("%w: %v", worker.ErrNotSent, err)
		}
		return 0, fmt.Errorf("%w: %v", worker.ErrUnclear, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	// Envoy's own reply when it has no ready endpoint for the driver: the
	// request never left this pod, so the reboot was certainly not sent.
	if resp.StatusCode == http.StatusServiceUnavailable && strings.HasPrefix(string(raw), "no healthy upstream") {
		return 0, fmt.Errorf("%w: no ready device driver", worker.ErrNotSent)
	}
	var body struct {
		Sent         any     `json:"sent"`
		UptimeBefore float64 `json:"uptime_before_seconds"`
		Error        string  `json:"error"`
	}
	if err := json.Unmarshal(raw, &body); err != nil {
		return 0, fmt.Errorf("%w: unreadable driver reply (HTTP %d): %v", worker.ErrUnclear, resp.StatusCode, err)
	}
	switch {
	case resp.StatusCode == http.StatusOK && body.Sent == true:
		return body.UptimeBefore, nil
	case body.Sent == false:
		return 0, fmt.Errorf("%w: %s", worker.ErrNotSent, body.Error)
	default:
		return 0, fmt.Errorf("%w: HTTP %d %s", worker.ErrUnclear, resp.StatusCode, strings.TrimSpace(body.Error))
	}
}

// Uptime reports whether a device is reachable and its uptime.
func (c *Client) Uptime(ctx context.Context, id string) (float64, bool) {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.BaseURL+"/v1/devices/"+id+"/status", nil)
	if err != nil {
		return 0, false
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return 0, false
	}
	defer resp.Body.Close()
	var body struct {
		Reachable bool    `json:"reachable"`
		Uptime    float64 `json:"uptime_seconds"`
	}
	if json.NewDecoder(resp.Body).Decode(&body) != nil || !body.Reachable {
		return 0, false
	}
	return body.Uptime, true
}

// WaitReady blocks until the driver answers its health check.
func (c *Client) WaitReady(ctx context.Context) error {
	for {
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, c.BaseURL+"/healthz", nil)
		if resp, err := c.HTTP.Do(req); err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return nil
			}
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(2 * time.Second):
		}
	}
}
