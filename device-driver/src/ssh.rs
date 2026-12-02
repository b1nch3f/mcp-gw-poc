//! Runs one command on a device over SSH, without retries.

use std::{sync::Arc, time::Duration};

use russh::{ChannelMsg, client, keys::PrivateKeyWithHashAlg};
use tracing::info;

pub enum Error {
    /// The command certainly did not run.
    NotSent(String),
    /// The command may have run.
    Unclear(String),
}

struct Client;

impl client::Handler for Client {
    type Error = russh::Error;

    // PoC: routers generate their host keys at first boot, so there is
    // nothing to pin yet. The fingerprint is logged; the connection itself is
    // inside Istio mTLS between the driver and router pods.
    async fn check_server_key(&mut self, key: &russh::keys::PublicKeyOrCertificate) -> Result<bool, Self::Error> {
        match key {
            russh::keys::PublicKeyOrCertificate::PublicKey { key, .. } => {
                info!(fingerprint = %key.fingerprint(Default::default()), "device host key");
            }
            russh::keys::PublicKeyOrCertificate::Certificate(_) => info!("device host certificate"),
        }
        Ok(true)
    }
}

pub async fn run(addr: &str, key: &Arc<russh::keys::PrivateKey>, cmd: &str, timeout: Duration) -> Result<String, Error> {
    let config = Arc::new(client::Config { inactivity_timeout: Some(timeout), ..Default::default() });

    // Everything up to sending the command: failures mean it did not run.
    let mut session = tokio::time::timeout(timeout, client::connect(config, addr, Client))
        .await
        .map_err(|_| Error::NotSent("connect timed out".into()))?
        .map_err(|e| Error::NotSent(format!("connect: {e}")))?;
    let auth = session
        .authenticate_publickey("root", PrivateKeyWithHashAlg::new(key.clone(), None))
        .await
        .map_err(|e| Error::NotSent(format!("authenticate: {e}")))?;
    if !auth.success() {
        return Err(Error::NotSent("key not accepted by device".into()));
    }
    let mut channel = session
        .channel_open_session()
        .await
        .map_err(|e| Error::NotSent(format!("open session: {e}")))?;
    channel.exec(true, cmd).await.map_err(|e| Error::Unclear(format!("exec: {e}")))?;

    // From here on the command may have run.
    let mut out = Vec::new();
    let read = async {
        while let Some(msg) = channel.wait().await {
            match msg {
                ChannelMsg::Data { data } => out.extend_from_slice(&data),
                ChannelMsg::ExitStatus { exit_status } if exit_status != 0 => {
                    return Err(Error::Unclear(format!("command exited with {exit_status}")));
                }
                _ => {}
            }
        }
        Ok(())
    };
    tokio::time::timeout(timeout, read).await.map_err(|_| Error::Unclear("timed out waiting for output".into()))??;
    let _ = session.disconnect(russh::Disconnect::ByApplication, "", "en").await;
    Ok(String::from_utf8_lossy(&out).into_owned())
}
