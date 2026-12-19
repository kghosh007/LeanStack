// Deploy this shell on a dedicated origin. Bump the cache name with every shell change.
const current = "leanstack-fleet-1";
const shell = ["/", "/fleet.css", "/fleet.js", "/app.webmanifest", "/icon-192.png", "/icon-512.png"];

self.addEventListener("install", event => {
  event.waitUntil(caches.open(current).then(cache => cache.addAll(
    shell.map(path => new Request(path, { cache: "reload", credentials: "omit", redirect: "error" }))
  )));
});

self.addEventListener("activate", event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(key => key.startsWith("leanstack-fleet-") && key !== current).map(key => caches.delete(key))
  )).then(() => self.clients.claim()));
});

self.addEventListener("fetch", event => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== location.origin || url.search ||
      request.headers.has("Authorization") || !shell.includes(url.pathname)) return;
  event.respondWith(caches.open(current).then(async cache =>
    await cache.match(request) || fetch(request)
  ));
});
