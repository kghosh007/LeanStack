// @ts-check
/** @typedef {{host:string, site:number, action:string, workers:number|null, version:string, operation:string}} RequestData */
/** @typedef {{name:string, card:HTMLElement, version:string, scopes:string[], ready:boolean}} Host */
/** @typedef {{host:string, operation:string, proposal?:RequestData, row:HTMLElement, active:boolean, scope?:string}} Entry */

const login = /** @type {HTMLFormElement} */ (document.querySelector("#login"));
const file = /** @type {HTMLInputElement} */ (document.querySelector("#key"));
const names = /** @type {HTMLInputElement} */ (document.querySelector("#names"));
const lookup = /** @type {HTMLFormElement} */ (document.querySelector("#lookup"));
const target = /** @type {HTMLSelectElement} */ (document.querySelector("#target"));
const operation = /** @type {HTMLInputElement} */ (document.querySelector("#operation"));
const refresh = /** @type {HTMLButtonElement} */ (document.querySelector("#refresh"));
const dialog = /** @type {HTMLDialogElement} */ (document.querySelector("dialog"));
const notice = element("#notice");
/** @type {Host[]} */
const hosts = [];
/** @type {Entry[]} */
const entries = [];
let key = "";
let busy = false;
let connected = false;
let timer = 0;

/**
 * Select a required part of the static shell.
 * @param {string} selector CSS selector
 * @param {ParentNode} root document or cloned host card
 * @returns {HTMLElement} matching element
 */
function element(selector, root = document) {
  const node = root.querySelector(selector);
  if (!(node instanceof HTMLElement)) throw Error("Missing control");
  return node;
}

/**
 * Send one authenticated v1 request. Wire retries carry the same operation ID.
 * @param {string} method fixed endpoint name
 * @param {object} body typed request
 * @returns {Promise<Record<string, any>>} versioned response or fixed refusal
 */
async function api(method, body) {
  const response = await fetch("/v1/" + method, {
    method: "POST", credentials: "omit", cache: "no-store", redirect: "error",
    mode: "same-origin", signal: AbortSignal.timeout(10000),
    headers: { Authorization: "Bearer " + key, "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
  const data = await response.json();
  if (data?.api !== 1 || response.status >= 500) throw Error("Unavailable");
  if (response.status === 401) throw Error("Unauthorized");
  if (response.status === 403 && data.error === "denied") return { denied: true };
  if (response.status === 409 && ["conflict", "stale", "version_changed"].includes(data.error)) {
    return { refused: data.error };
  }
  if (response.status !== 200 || data.error) throw Error("Invalid response");
  return data;
}

/**
 * Format the two allowed actions without displaying raw server text.
 * @param {number} site host-local registration
 * @param {string} action checked action
 * @param {number|null} workers reviewed worker cap, if set
 * @returns {string} display label
 */
function label(site, action, workers = null) {
  return "Site " + site + " · " + (action === "watcher:status" ? "Check health" :
    workers === null ? "Set PHP worker cap" : "Set PHP worker cap to " + workers);
}

/**
 * Rediscover grants and invalidate a reviewed selection on build or scope drift.
 * @param {Host} host current session host
 * @returns {Promise<void>} updates card in place
 */
async function discover(host) {
  const data = await api("capabilities", { host: host.name });
  const badge = element(".badge", host.card);
  const select = /** @type {HTMLSelectElement} */ (element("select", host.card));
  const contact = element(".contact", host.card);
  if (data.denied) {
    badge.textContent = "No access";
    badge.dataset.tone = "warn";
    contact.textContent = "Check your host and site grants.";
    host.version = "";
    host.scopes = [];
    select.replaceChildren();
    host.ready = false;
    return;
  }
  if (data.host !== host.name || !/^[0-9a-f]{40}$/.test(data.version) ||
      typeof data.stale !== "boolean" || !Number.isSafeInteger(data.contact) ||
      !Array.isArray(data.scopes) || !data.scopes.length || data.scopes.length > 512) throw Error("Invalid host");
  const options = data.scopes.map(({ site, action }) => {
    if (!Number.isSafeInteger(site) || site < 1 || !["watcher:status", "site:pool"].includes(action)) {
      throw Error("Invalid scope");
    }
    return new Option(label(site, action), site + "/" + action);
  });
  const scopes = options.map(option => option.value);
  if (host.version !== data.version || host.scopes.join() !== scopes.join()) {
    host.scopes = scopes;
    host.version = data.version;
    select.replaceChildren(new Option("Choose an action", ""), ...options);
    select.dispatchEvent(new Event("change"));
  }
  host.ready = !data.stale && Date.now() / 1000 - data.contact < 300;
  badge.textContent = host.ready ? "Recent contact" : "Stale";
  badge.dataset.tone = host.ready ? "ok" : "warn";
  contact.textContent = "Build " + host.version.slice(0, 8) + " · Last contact " + new Date(data.contact * 1000).toLocaleString();
}

/**
 * Keep the original ID visible even when the controller reply never arrives.
 * @param {string} host chosen host
 * @param {string} id operation identifier
 * @param {RequestData} [proposal] original user-approved request
 * @returns {Entry} existing or new in-memory audit row
 */
function track(host, id, proposal) {
  const prior = entries.find(item => item.operation === id && item.host === host);
  if (prior) return prior;
  if (entries.length >= 20) {
    const old = entries.findIndex(item => !item.active);
    if (old === -1) throw Error("Too many active requests");
    entries.splice(old, 1)[0].row.remove();
  }
  const row = document.createElement("section");
  const code = document.createElement("code");
  code.textContent = id;
  const title = document.createElement("strong");
  title.textContent = host + (proposal ? " · " + label(proposal.site, proposal.action, proposal.workers) : "");
  const state = document.createElement("span");
  state.className = "badge";
  state.dataset.tone = "warn";
  state.textContent = "Unconfirmed";
  const heading = document.createElement("div");
  heading.className = "line";
  heading.append(title, state);
  row.append(heading, code, document.createElement("p"));
  element("#receipts").prepend(row);
  const entry = { host, operation: id, row, active: true, proposal };
  entries.push(entry);
  return entry;
}

/**
 * Check receipt identity and typed observations before displaying an outcome.
 * @param {Entry} entry request or explicit audit lookup
 * @param {Record<string, any>} data v1 reply
 * @returns {void} updates receipt or throws on mismatched evidence
 */
function receipt(entry, data) {
  const { row, host, operation, proposal } = entry;
  const badge = element(".badge", row);
  const detail = element("p", row);
  if (data.denied || data.refused) {
    element("strong", row).textContent = host;
    badge.dataset.tone = "warn";
    badge.textContent = data.refused ? "Refused" : "Unavailable";
    detail.textContent = data.refused ? "Conflict or stale build. Refresh and review." :
      "Access denied or ID unknown. Check with the controller owner before retrying.";
    entry.active = false;
    delete entry.scope;
    return;
  }
  const { state, observed, action, site, workers, version, updated } = data;
  const pool = action === "site:pool";
  if (data.host !== host || data.operation !== operation ||
      (proposal && Object.entries(proposal).some(([field, value]) => data[field] !== value)) ||
      !Number.isSafeInteger(site) || site < 1 || !Number.isSafeInteger(updated) ||
      !/^[a-f0-9]{40}$/.test(version) || typeof data.stale !== "boolean" ||
      (pool ? !Number.isInteger(workers) || workers < 1 || workers > 999999999 :
        action !== "watcher:status" || workers !== null) ||
      !["pending", "running", "succeeded", "conflict", "failed", "review", "busy", "cancelled"].includes(state) ||
      (state === "succeeded" ? (pool ? observed !== workers : !["ready", "degraded", "unknown"].includes(observed)) :
        observed !== null)) throw Error("Invalid receipt");
  entry.active = state === "pending" || state === "running";
  entry.scope = site + "/" + action;
  element("strong", row).textContent = host + " · " + label(site, action, workers);
  badge.textContent = state;
  badge.dataset.tone = state === "succeeded" && (pool || observed === "ready") ? "ok" : "warn";
  const next = entry.active ? "Waiting for host" : state === "succeeded" ? "Observed " + observed :
    state === "busy" ? "Review before submitting again" : "Review with the controller owner";
  detail.textContent = next + (data.stale ? " · Stale host" : "") + " · " +
    new Date(updated * 1000).toLocaleString() + " · Build " + version;
}

/**
 * Block submissions while offline, checking permissions or waiting for a site.
 * @returns {void} updates form availability
 */
function controls() {
  const online = navigator.onLine && connected;
  refresh.disabled = busy || !navigator.onLine;
  for (const host of hosts) {
    const select = /** @type {HTMLSelectElement} */ (element("select", host.card));
    const pending = entries.some(item => item.host === host.name && item.active);
    const button = /** @type {HTMLButtonElement} */ (element("button", host.card));
    button.disabled = busy || !online || !host.ready || pending || !host.scopes.includes(select.value);
    button.textContent = pending ? "Awaiting receipt" : "Review request";
  }
  for (const form of [lookup, login, element("form", dialog)]) {
    const button = /** @type {HTMLButtonElement} */ (element("button:last-child", form));
    button.disabled = busy || !navigator.onLine || (form !== login && !connected);
  }
  element("#connection").textContent = online ? "Connected · Fleet API v1" :
    "Disconnected · Showing last known results. Requests are paused.";
}

/**
 * Serialize refreshes and submissions. Only status and discovery repeat on reconnect.
 * @param {RequestData} [proposal] one confirmed submission
 * @param {Entry} [lookupEntry] one explicit lookup
 * @returns {Promise<void>} refreshes grants and current receipts
 */
async function sync(proposal, lookupEntry) {
  if (busy || !key || !navigator.onLine) return;
  clearTimeout(timer);
  busy = true;
  controls();
  try {
    if (proposal) {
      const entry = track(proposal.host, proposal.operation, proposal);
      receipt(entry, await api("submit", proposal));
    }
    for (const host of hosts) {
      await discover(host);
      for (const item of entries) {
        if (item.host === host.name && item.scope && !host.scopes.includes(item.scope)) {
          receipt(item, { denied: true });
        }
      }
    }
    for (const item of entries) {
      if (item.active || item === lookupEntry) {
        receipt(item, await api("status", { host: item.host, operation: item.operation }));
      }
    }
    connected = true;
    notice.textContent = "";
  } catch (error) {
    connected = false;
    if (error instanceof Error && error.message === "Unauthorized") {
      key = "";
      notice.textContent = "Key expired or revoked. Save any operation IDs and sign out.";
      for (const entry of entries) receipt(entry, { denied: true });
      for (const host of hosts) host.card.remove();
    } else {
      notice.textContent = "Cannot verify controller response. Keep the original ID. Do not resubmit.";
    }
  } finally {
    busy = false;
    controls();
    if (key && navigator.onLine) {
      timer = window.setTimeout(() => sync(), !connected || entries.some(e => e.active) ? 5000 : 30000);
    }
  }
}

/**
 * Create one independent site/action selector and review step for this host.
 * @param {string} name validated enrolled name
 * @returns {Host} attached host card
 */
function createHost(name) {
  const template = /** @type {HTMLTemplateElement} */ (element("#host"));
  const card = /** @type {HTMLElement} */ (element("article", template.content).cloneNode(true));
  const select = /** @type {HTMLSelectElement} */ (element("select", card));
  const workers = /** @type {HTMLInputElement} */ (element("input", card));
  /** @type {Host} */
  const host = { name, card, version: "", scopes: [], ready: false };
  element("h2", card).textContent = name;
  select.addEventListener("change", () => {
    workers.disabled = !select.value.endsWith("/site:pool");
    element("label + label", card).hidden = workers.disabled;
    workers.value = "";
    controls();
  });
  element("form", card).addEventListener("submit", event => {
    event.preventDefault();
    if (busy || !connected || !host.ready || !host.scopes.includes(select.value)) return;
    const [registration, action] = select.value.split("/");
    const count = action === "site:pool" ? workers.valueAsNumber : null;
    const site = Number(registration);
    const version = host.version;
    element("p", dialog).textContent = name + " · " + label(site, action, count) + " · Build " + version.slice(0, 8);
    dialog.returnValue = "";
    dialog.addEventListener("close", () => {
      if (dialog.returnValue !== "send" || busy || !navigator.onLine || !connected ||
          !host.ready || version !== host.version || select.value !== registration + "/" + action) return;
      select.value = "";
      select.dispatchEvent(new Event("change"));
      void sync({ host: name, site, action, workers: count, version, operation: crypto.randomUUID().replaceAll("-", "") });
    }, { once: true });
    dialog.showModal();
  });
  element("#hosts").append(card);
  target.add(new Option(name, name));
  return host;
}

login.addEventListener("submit", async event => {
  event.preventDefault();
  const list = names.value.split(",").map(name => name.trim());
  const selected = file.files?.[0];
  if (busy || hosts.length || !selected || !navigator.onLine || !window.isSecureContext) return;
  if (list.length > 8 || new Set(list).size !== list.length || list.some(name => !/^[a-z][a-z0-9_-]{0,62}$/.test(name))) {
    notice.textContent = "Use one to eight distinct enrolled host names.";
    return;
  }
  file.value = "";
  busy = true;
  controls();
  const token = selected.size <= 65 ? (await selected.text().catch(() => "")).trim() : "";
  busy = false;
  controls();
  if (!/^[a-f0-9]{64}$/.test(token)) {
    notice.textContent = "Select a valid LeanStack operator key file.";
    return;
  }
  key = token;
  hosts.push(...list.map(createHost));
  element("#welcome").hidden = true;
  element("#workspace").hidden = false;
  element("#lock").hidden = false;
  await sync();
});

lookup.addEventListener("submit", event => {
  event.preventDefault();
  if (busy || !connected || !navigator.onLine) return;
  if (entries.length >= 20 && entries.every(item => item.active)) {
    notice.textContent = "Wait for an active request before looking up another ID.";
    return;
  }
  const entry = track(target.value, operation.value);
  element("#receipts").prepend(entry.row);
  void sync(undefined, entry);
});
refresh.addEventListener("click", () => sync());
element("#lock").addEventListener("click", () => location.reload());
window.addEventListener("offline", () => {
  connected = false;
  if (dialog.open) dialog.close();
  controls();
});
window.addEventListener("online", () => {
  controls();
  void sync();
});
window.addEventListener("pageshow", event => {
  if (event.persisted) location.reload();
});
login.reset();
lookup.reset();
controls();
if (!window.isSecureContext || !("serviceWorker" in navigator)) {
  notice.textContent = "Open this console in a secure browser on the private HTTPS gateway.";
  element("#welcome").hidden = true;
} else {
  navigator.serviceWorker.register("/sw.js").catch(() => {
    notice.textContent = "Offline shell unavailable. Keep this tab open.";
  });
}
