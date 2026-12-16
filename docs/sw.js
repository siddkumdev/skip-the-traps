// Keeps the trip page usable with no signal: the page and its map code come from this cache when the network fails.
// The plan itself lives in the link, so a page opened once keeps working offline. Map tiles and photos need the network.
const CACHE = "trip-v1";
self.addEventListener("install", e => e.waitUntil(caches.open(CACHE).then(c => c.addAll(["./", "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js", "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"])).then(() => self.skipWaiting())));
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  const mine = url.origin === location.origin || url.host === "unpkg.com" || url.host.endsWith("gstatic.com") || url.host === "fonts.googleapis.com";
  if (e.request.method !== "GET" || !mine) return;
  // Network first so a new page version shows at once; the cache answers only when offline.
  e.respondWith(fetch(e.request).then(r => { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); return r; })
    .catch(() => caches.match(e.request, { ignoreSearch: true }).then(r => r || caches.match("./"))));
});
