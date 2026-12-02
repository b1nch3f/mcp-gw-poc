//! Device driver: reboots OpenWrt routers over SSH.
//!
//! Only the reboot worker may call it (Istio). It never retries: a reboot
//! command is sent at most once per request, and the response says whether
//! it was certainly sent, certainly not sent, or unclear.
//!
//!   POST /v1/devices/{id}/reboot   -> {"sent": true, "uptime_before_seconds": 123.4}
//!   GET  /v1/devices/{id}/status   -> {"reachable": true, "uptime_seconds": 12.3}
//!
//! Environment:
//!   DRIVER_LISTEN   address to listen on (default 0.0.0.0:8090)
//!   DRIVER_SSH_KEY  path to the driver's private key
//!   DRIVER_DEVICES  R1=host:port,R2=host:port,...

mod ssh;

use std::{collections::HashMap, net::SocketAddr, sync::Arc, time::Duration};

use axum::{
    Json, Router,
    extract::{Path, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde_json::json;
use tracing::{info, warn};

#[derive(Clone)]
struct AppState {
    devices: Arc<HashMap<String, String>>,
    key: Arc<russh::keys::PrivateKey>,
}

fn parse_devices(spec: &str) -> HashMap<String, String> {
    spec.split(',')
        .filter_map(|pair| pair.split_once('='))
        .map(|(id, addr)| (id.trim().to_string(), addr.trim().to_string()))
        .filter(|(id, addr)| !id.is_empty() && !addr.is_empty())
        .collect()
}

fn error(status: StatusCode, body: serde_json::Value) -> Response {
    (status, Json(body)).into_response()
}

/// Uptime is read before the reboot so the worker can tell, later, that the
/// device really restarted (its uptime drops).
const REBOOT_CMD: &str = "cut -d' ' -f1 /proc/uptime; (sleep 1; reboot) >/dev/null 2>&1 </dev/null &";
const UPTIME_CMD: &str = "cut -d' ' -f1 /proc/uptime";

async fn reboot(State(st): State<AppState>, Path(id): Path<String>) -> Response {
    let Some(addr) = st.devices.get(&id) else {
        return error(StatusCode::NOT_FOUND, json!({"error": "unknown device", "sent": false}));
    };
    match ssh::run(addr, &st.key, REBOOT_CMD, Duration::from_secs(20)).await {
        Ok(out) => match out.trim().parse::<f64>() {
            Ok(uptime) => {
                info!(device = %id, uptime_before = uptime, "reboot command sent");
                Json(json!({"device_id": id, "sent": true, "uptime_before_seconds": uptime})).into_response()
            }
            Err(_) => error(StatusCode::BAD_GATEWAY,
                json!({"error": "unexpected output from device", "sent": "unknown"})),
        },
        Err(ssh::Error::NotSent(e)) => {
            warn!(device = %id, error = %e, "reboot not sent");
            error(StatusCode::SERVICE_UNAVAILABLE, json!({"error": e, "sent": false}))
        }
        Err(ssh::Error::Unclear(e)) => {
            warn!(device = %id, error = %e, "reboot outcome unclear");
            error(StatusCode::BAD_GATEWAY, json!({"error": e, "sent": "unknown"}))
        }
    }
}

async fn status(State(st): State<AppState>, Path(id): Path<String>) -> Response {
    let Some(addr) = st.devices.get(&id) else {
        return error(StatusCode::NOT_FOUND, json!({"error": "unknown device"}));
    };
    match ssh::run(addr, &st.key, UPTIME_CMD, Duration::from_secs(15)).await {
        Ok(out) => match out.trim().parse::<f64>() {
            Ok(uptime) => Json(json!({"device_id": id, "reachable": true, "uptime_seconds": uptime})).into_response(),
            Err(_) => Json(json!({"device_id": id, "reachable": false})).into_response(),
        },
        Err(_) => Json(json!({"device_id": id, "reachable": false})).into_response(),
    }
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt().json().init();

    let key_path = std::env::var("DRIVER_SSH_KEY").expect("DRIVER_SSH_KEY is required");
    let key = russh::keys::load_secret_key(&key_path, None).expect("cannot read the SSH key");
    let devices = parse_devices(&std::env::var("DRIVER_DEVICES").unwrap_or_default());
    info!(devices = ?devices.keys().collect::<Vec<_>>(), "device driver configured");

    let state = AppState { devices: Arc::new(devices), key: Arc::new(key) };
    let app = Router::new()
        .route("/v1/devices/{id}/reboot", post(reboot))
        .route("/v1/devices/{id}/status", get(status))
        .route("/healthz", get(|| async { "ok" }))
        .with_state(state);

    let addr: SocketAddr = std::env::var("DRIVER_LISTEN").unwrap_or_else(|_| "0.0.0.0:8090".into())
        .parse().expect("invalid DRIVER_LISTEN");
    let listener = tokio::net::TcpListener::bind(addr).await.expect("cannot listen");
    info!(%addr, "device driver listening");
    axum::serve(listener, app)
        .with_graceful_shutdown(async { let _ = tokio::signal::ctrl_c().await; })
        .await
        .expect("server failed");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_device_map() {
        let d = parse_devices("R1=router-0.router:2222, R2 = router-1.router:2222,bad,=x");
        assert_eq!(d.len(), 2);
        assert_eq!(d["R1"], "router-0.router:2222");
        assert_eq!(d["R2"], "router-1.router:2222");
    }
}
