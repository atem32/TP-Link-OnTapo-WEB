/* Interface build __BUILD__ */
const cacheName = "tapo-bridge-public";
const offlinePage = "/static/offline.html";
const offlineStyle = "/static/offline.css";

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(cacheName);
    await cache.addAll([offlinePage, offlineStyle].map((path) =>
      new Request(path, {credentials: "omit", cache: "reload", redirect: "error"})));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  if (request.mode === "navigate" && url.pathname === "/") {
    event.respondWith(fetch(request).catch(async () =>
      (await caches.match(offlinePage, {cacheName})) || Response.error()));
  } else if (url.pathname === offlineStyle && request.destination === "style" && !url.search) {
    event.respondWith((async () =>
      (await caches.match(offlineStyle, {cacheName})) || fetch(request))());
  }
});
