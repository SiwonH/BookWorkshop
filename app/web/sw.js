/* BookWorkshop PWA App Shell Service Worker (Network-First, API Network-Only) */
"use strict";

const CACHE_NAME = "bw-shell-__ASSET_VER__";
const SHELL_URLS = [
  "./",
  "index.html",
  "manifest.webmanifest",
  "icon.svg",
  "styles/themes.css",
  "styles/layout.css",
  "js/bridge.js",
  "js/offline_outbox.js",
  "js/macros.js",
  "js/tree.js",
  "js/editor.js",
  "js/inspector.js",
  "js/replay.js",
  "js/publish.js",
  "js/backup.js",
  "js/app.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_URLS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => k.startsWith("bw-shell-") && k !== CACHE_NAME)
            .map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  let url;
  try {
    url = new URL(req.url);
  } catch (_err) {
    return;
  }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname === "/login") {
    return;
  }

  const isNav = req.mode === "navigate" || url.pathname === "/" || url.pathname.endsWith(".html");
  event.respondWith(
    fetch(isNav ? new Request(req.url, { cache: "no-store", credentials: "same-origin" }) : req)
      .then((resp) => {
        if (resp && resp.ok && resp.type === "basic") {
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy).catch(() => {}));
        }
        return resp;
      })
      .catch(async () => {
        const cached = await caches.match(req, { ignoreSearch: isNav });
        if (cached) return cached;
        if (isNav) {
          return (
            (await caches.match("index.html", { ignoreSearch: true })) ||
            (await caches.match("./", { ignoreSearch: true })) ||
            Response.error()
          );
        }
        return Response.error();
      })
  );
});
