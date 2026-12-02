// Chat UI for the MCP gateway PoC (agent_architecture.design.md §4).
//
// Two sign-ins with the same Keycloak session:
//   chat-ui    -> token for the agent backend (chat)
//   gateway-ui -> token for the gateway's UI API (approval cards, passkeys).
//                 This token is never sent to the agent.
// Agent messages are rendered as text. The approval card is drawn only from
// the gateway's stored request.
"use strict";

const CONFIG = {
  keycloak: "http://localhost:8180/realms/poc/protocol/openid-connect",
  agentApi: "http://localhost:18100",
  gatewayUi: "http://localhost:18081",
  redirect: window.location.origin + "/",
};
const CLIENTS = { chat: "chat-ui", gateway: "gateway-ui" };

// ---------- encoding helpers ----------
function b64urlEncode(buf) {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function b64urlDecode(str) {
  const pad = "=".repeat((4 - (str.length % 4)) % 4);
  const bin = atob(str.replace(/-/g, "+").replace(/_/g, "/") + pad);
  return Uint8Array.from(bin, (c) => c.charCodeAt(0)).buffer;
}
function randomString(n = 32) {
  return b64urlEncode(crypto.getRandomValues(new Uint8Array(n)));
}
async function sha256b64url(text) {
  return b64urlEncode(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
}

// ---------- sign-in (authorization code + PKCE) ----------
function loadToken(client) {
  try { return JSON.parse(sessionStorage.getItem("tok:" + client) || "null"); } catch { return null; }
}
function saveToken(client, t) {
  sessionStorage.setItem("tok:" + client, JSON.stringify({
    access_token: t.access_token, refresh_token: t.refresh_token,
    expires_at: Date.now() + (t.expires_in || 60) * 1000,
  }));
}

async function startLogin(client, silent) {
  const verifier = randomString(48);
  const state = randomString(16);
  sessionStorage.setItem("pkce:" + state, JSON.stringify({ client, verifier, silent }));
  const params = new URLSearchParams({
    client_id: CLIENTS[client], response_type: "code", scope: "openid", redirect_uri: CONFIG.redirect,
    state, code_challenge: await sha256b64url(verifier), code_challenge_method: "S256",
  });
  if (silent) params.set("prompt", "none");
  window.location.assign(CONFIG.keycloak + "/auth?" + params);
}

async function tokenRequest(form) {
  const r = await fetch(CONFIG.keycloak + "/token", {
    method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: new URLSearchParams(form),
  });
  if (!r.ok) throw new Error("token request failed: HTTP " + r.status);
  return r.json();
}

// Returns true if this page load was a sign-in callback that was handled.
async function handleCallback() {
  const q = new URLSearchParams(window.location.search);
  const state = q.get("state");
  if (!state) return false;
  const pending = JSON.parse(sessionStorage.getItem("pkce:" + state) || "null");
  sessionStorage.removeItem("pkce:" + state);
  history.replaceState(null, "", "/");
  if (!pending) return false;
  if (q.get("error")) {
    // A silent sign-in can fail (for example, no session yet): sign in normally.
    if (pending.silent) { await startLogin(pending.client, false); return true; }
    throw new Error("sign-in failed: " + q.get("error"));
  }
  const t = await tokenRequest({
    grant_type: "authorization_code", client_id: CLIENTS[pending.client], code: q.get("code"),
    redirect_uri: CONFIG.redirect, code_verifier: pending.verifier,
  });
  saveToken(pending.client, t);
  return false;
}

async function accessToken(client) {
  let t = loadToken(client);
  if (t && t.expires_at - Date.now() > 30_000) return t.access_token;
  if (t && t.refresh_token) {
    try {
      const fresh = await tokenRequest({ grant_type: "refresh_token", client_id: CLIENTS[client], refresh_token: t.refresh_token });
      saveToken(client, fresh);
      return fresh.access_token;
    } catch { /* fall through to sign in again */ }
  }
  await startLogin(client, client === "gateway");
  throw new Error("redirecting to sign in");
}

function claims(token) {
  const part = token.split(".")[1];
  return JSON.parse(new TextDecoder().decode(b64urlDecode(part)));
}

// ---------- API calls ----------
async function api(client, base, path, options = {}) {
  const token = await accessToken(client);
  const r = await fetch(base + path, {
    ...options,
    headers: { "Authorization": "Bearer " + token, ...(options.body ? { "Content-Type": "application/json" } : {}) },
  });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || body.error || "HTTP " + r.status);
  return body;
}
const agent = (path, options) => api("chat", CONFIG.agentApi, path, options);
const gateway = (path, options) => api("gateway", CONFIG.gatewayUi, path, options);

// ---------- WebAuthn (JSON <-> browser objects) ----------
function creationOptions(json) {
  if (window.PublicKeyCredential && PublicKeyCredential.parseCreationOptionsFromJSON) {
    return PublicKeyCredential.parseCreationOptionsFromJSON(json);
  }
  return {
    ...json, challenge: b64urlDecode(json.challenge), user: { ...json.user, id: b64urlDecode(json.user.id) },
    excludeCredentials: (json.excludeCredentials || []).map((c) => ({ ...c, id: b64urlDecode(c.id) })),
  };
}
function requestOptions(json) {
  if (window.PublicKeyCredential && PublicKeyCredential.parseRequestOptionsFromJSON) {
    return PublicKeyCredential.parseRequestOptionsFromJSON(json);
  }
  return {
    ...json, challenge: b64urlDecode(json.challenge),
    allowCredentials: (json.allowCredentials || []).map((c) => ({ ...c, id: b64urlDecode(c.id) })),
  };
}
function credentialJSON(cred) {
  if (typeof cred.toJSON === "function") return cred.toJSON();
  const r = cred.response;
  const response = { clientDataJSON: b64urlEncode(r.clientDataJSON) };
  if (r.attestationObject) {
    response.attestationObject = b64urlEncode(r.attestationObject);
    if (r.getTransports) response.transports = r.getTransports();
  } else {
    response.authenticatorData = b64urlEncode(r.authenticatorData);
    response.signature = b64urlEncode(r.signature);
    if (r.userHandle) response.userHandle = b64urlEncode(r.userHandle);
  }
  return { id: cred.id, rawId: b64urlEncode(cred.rawId), type: cred.type, response,
           authenticatorAttachment: cred.authenticatorAttachment || undefined, clientExtensionResults: {} };
}

// Plain-language messages for the browser's WebAuthn errors.
function passkeyError(e, registering) {
  if (e && e.name === "InvalidStateError" && registering) {
    return "This device already has a passkey for you. You can use it to confirm actions; no new one is needed.";
  }
  if (e && e.name === "NotAllowedError") {
    return "The passkey prompt was cancelled or timed out.";
  }
  return (e && e.message) || String(e);
}

// ---------- UI ----------
const $ = (id) => document.getElementById(id);
let threadId = null;
let pollTimer = null;
let shownCard = null;

function addMessage(cls, text) {
  const div = document.createElement("div");
  div.className = "msg " + cls;
  div.textContent = text; // always text, never HTML
  $("log").appendChild(div);
}

function renderTranscript(view) {
  $("log").replaceChildren();
  for (const e of view.transcript) {
    if (e.role === "user") addMessage("user", e.text);
    else if (e.role === "assistant") addMessage("assistant", e.text);
    else if (e.role === "tool") addMessage("event", "Agent used " + e.name);
    else if (e.role === "approval_required") addMessage("event", "Confirmation requested for " + e.name);
    else if (e.role === "outcome") addMessage("event", "Result: " + e.status);
    else if (e.role === "notice") addMessage("notice", e.text);
  }
  window.scrollTo(0, document.body.scrollHeight);
}

function setStatus(text) {
  $("status").hidden = !text;
  $("status").textContent = text || "";
}

function field(name, value) {
  const dt = document.createElement("dt");
  dt.textContent = name;
  const dd = document.createElement("dd");
  dd.textContent = typeof value === "string" ? value : JSON.stringify(value);
  $("card-fields").append(dt, dd);
}

async function showCard(executionId) {
  if (shownCard && shownCard.execution_id === executionId) return;
  const card = await gateway("/ui/requests/" + encodeURIComponent(executionId));
  shownCard = card;
  $("card-fields").replaceChildren();
  field("Action", card.tool_name);
  for (const [k, v] of Object.entries(card.arguments || {})) field(k, v);
  field("Requested by", card.agent_id);
  field("Expires", new Date(card.expires_at).toLocaleTimeString());
  $("card-id").textContent = card.execution_id;
  $("card-notice").hidden = !card.notice;
  $("card-notice").textContent = card.notice || "";
  const canConfirm = card.state === "PENDING" && !!card.public_key;
  $("confirm").disabled = !canConfirm;
  $("reject").disabled = card.state !== "PENDING";
  $("card").hidden = false;
}

function hideCard() {
  $("card").hidden = true;
  shownCard = null;
}

async function applyView(view) {
  renderTranscript(view);
  const waiting = view.waiting_for;
  if (!waiting) {
    hideCard();
    setStatus("");
    stopPolling();
    $("text").disabled = false;
    return;
  }
  $("text").disabled = true;
  const st = view.action_status;
  if (st && st !== "PENDING") {
    hideCard();
    setStatus(st === "PROCESSING" ? "Working on it… this can take about a minute." : "Status: " + st);
  } else {
    await showCard(waiting.execution_id);
    setStatus("Waiting for your confirmation.");
  }
  startPolling();
}

function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    try { await applyView(await agent("/v1/threads/" + threadId)); }
    catch (e) { setStatus("Could not refresh: " + e.message); }
  }, 3000);
}
function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

async function send(text) {
  if (!threadId) {
    threadId = (await agent("/v1/threads", { method: "POST" })).thread_id;
    sessionStorage.setItem("thread", threadId); // a reload continues this conversation
  }
  addMessage("user", text);
  setStatus("Thinking…");
  const view = await agent("/v1/threads/" + threadId + "/messages", { method: "POST", body: JSON.stringify({ text }) });
  await applyView(view);
}

async function confirmAction() {
  if (!shownCard || !shownCard.public_key) return;
  $("confirm").disabled = true;
  try {
    // The browser asks for your fingerprint, face, PIN or security key.
    const cred = await navigator.credentials.get({ publicKey: requestOptions(shownCard.public_key.publicKey) });
    setStatus("Sending your confirmation…");
    const view = await agent("/v1/threads/" + threadId + "/approval", {
      method: "POST", body: JSON.stringify({ execution_id: shownCard.execution_id, credential: credentialJSON(cred) }),
    });
    hideCard();
    await applyView(view);
  } catch (e) {
    $("confirm").disabled = false;
    setStatus("Not confirmed: " + passkeyError(e, false));
    shownCard = null; // a fresh challenge is needed for another try
  }
}

async function rejectAction() {
  if (!shownCard) return;
  try {
    await gateway("/ui/requests/" + encodeURIComponent(shownCard.execution_id) + "/reject", { method: "POST" });
    hideCard();
    setStatus("Rejected.");
  } catch (e) {
    setStatus("Could not reject: " + e.message);
  }
}

async function enrol(code) {
  const msg = $("enrol-msg");
  msg.hidden = false;
  try {
    msg.textContent = "Checking code…";
    const begin = await gateway("/ui/enrolment/begin", { method: "POST", body: JSON.stringify({ code }) });
    msg.textContent = "Follow your browser's prompt to create the passkey…";
    const cred = await navigator.credentials.create({ publicKey: creationOptions(begin.options.publicKey) });
    await gateway("/ui/enrolment/finish", {
      method: "POST", body: JSON.stringify({ session_id: begin.session_id, credential: credentialJSON(cred) }),
    });
    msg.textContent = "Passkey registered. You can close this.";
  } catch (e) {
    msg.textContent = passkeyError(e, true).startsWith("This device already")
      ? passkeyError(e, true)
      : "Not registered: " + passkeyError(e, true);
  }
}

// Start a fresh conversation. An action still waiting for confirmation is left
// to expire at the gateway (it never runs unless confirmed).
function newChat() {
  if (shownCard && !confirm("An action is still waiting for your confirmation. Leave it? It will expire without running.")) return;
  stopPolling();
  hideCard();
  setStatus("");
  threadId = null;
  sessionStorage.removeItem("thread");
  $("log").replaceChildren();
  $("text").disabled = false;
  $("text").focus();
}

function signOut() {
  sessionStorage.clear();
  const params = new URLSearchParams({ client_id: CLIENTS.chat, post_logout_redirect_uri: CONFIG.redirect });
  window.location.assign(CONFIG.keycloak + "/logout?" + params);
}

async function main() {
  if (!window.isSecureContext || !window.PublicKeyCredential) {
    setStatus("This browser cannot use passkeys here. Open http://localhost:8080 in a current browser.");
  }
  if (await handleCallback()) return;
  if (!loadToken("chat")) return startLogin("chat", false);
  if (!loadToken("gateway")) return startLogin("gateway", true);

  const me = claims(await accessToken("chat"));
  $("who").textContent = "Signed in as " + (me.preferred_username || me.sub);

  // Continue the conversation from before a reload, including a waiting card.
  const saved = sessionStorage.getItem("thread");
  if (saved) {
    try {
      threadId = saved;
      await applyView(await agent("/v1/threads/" + saved));
    } catch {
      threadId = null; // gone (for example, the agent restarted)
      sessionStorage.removeItem("thread");
    }
  }

  $("composer").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = $("text").value.trim();
    if (!text) return;
    $("text").value = "";
    try { await send(text); } catch (e) { setStatus("Error: " + e.message); }
  });
  $("confirm").addEventListener("click", confirmAction);
  $("reject").addEventListener("click", rejectAction);
  $("signout").addEventListener("click", signOut);
  $("new-chat").addEventListener("click", newChat);
  $("enrol-open").addEventListener("click", () => { $("enrol-msg").hidden = true; $("enrol").showModal(); });
  $("enrol-close").addEventListener("click", () => $("enrol").close());
  $("enrol-form").addEventListener("submit", (ev) => { ev.preventDefault(); enrol($("enrol-code").value.trim()); });
}

main().catch((e) => setStatus("Error: " + e.message));
