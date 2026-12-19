// Deploy this shell on a dedicated origin. Bump the cache name with every shell change.
// Only a service worker can handle shell installation and intercept fetches.
if (!(self instanceof ServiceWorkerGlobalScope)) throw new Error("Service worker required");
/** @type {ServiceWorkerGlobalScope} */
const worker = self;
const current = "leanstack-fleet-2";
const shell = ["/", "/fleet.css", "/fleet.js", "/app.webmanifest", "/icon-192.png", "/icon-512.png"];

worker.addEventListener("install", event => {
  event.waitUntil(caches.open(current).then(cache => cache.addAll(
    shell.map(path => new Request(path, { cache: "reload", credentials: "omit", redirect: "error" }))
  )));
});

worker.addEventListener("activate", event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(key => key.startsWith("leanstack-fleet-") && key !== current).map(key => caches.delete(key))
  )).then(() => worker.clients.claim()));
});

worker.addEventListener("fetch", event => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== location.origin || url.search ||
      request.headers.has("Authorization") || !shell.includes(url.pathname)) return;
  event.respondWith(caches.open(current).then(async cache =>
    await cache.match(request) || fetch(request)
  ));
});
