/* Splitdumb Service Worker
 * - Same-origin app shell & Python modules: Network-first (3.5s timeout) -> cache fallback
 *   so GitHub Pages deploys auto-update immediately when online, and cold-boot offline.
 * - Pinned PyScript 2026.7.2 CDN assets: Cache-first (immutable versioned release).
 * - Other CDN assets (Pico.css, Supabase JS): Stale-while-revalidate.
 * - Supabase API & Frankfurter FX requests: NEVER intercepted (pass straight through).
 */

const SHELL_CACHE = "splitdumb-shell-v2";
const CDN_CACHE = "splitdumb-cdn-v1";
const NETWORK_TIMEOUT_MS = 3500;

const LOCAL_ASSETS = [
    "./",
    "./index.html",
    "./style.css",
    "./manifest.json",
    "./apple-touch-icon.png",
    "./icon-512.png",
    "./pyscript.json",
    "./config.py",
    "./core.py",
    "./fx.py",
    "./backend.py",
    "./app.py",
];

const CDN_ASSETS = [
    "https://cdn.jsdelivr.net/npm/@picocss/pico@2/css/pico.min.css",
    "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2",
    "https://pyscript.net/releases/2026.7.2/core.css",
    "https://pyscript.net/releases/2026.7.2/core.js",
];

const ALLOWED_CDN_HOSTS = new Set(["pyscript.net", "cdn.jsdelivr.net"]);

self.addEventListener("install", (event) => {
    event.waitUntil(
        (async () => {
            const shell = await caches.open(SHELL_CACHE);
            await Promise.allSettled(
                LOCAL_ASSETS.map((asset) => shell.add(new Request(asset, { cache: "reload" })))
            );
            const cdn = await caches.open(CDN_CACHE);
            await Promise.allSettled(CDN_ASSETS.map((url) => cdn.add(url)));
            await self.skipWaiting();
        })()
    );
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        (async () => {
            const keys = await caches.keys();
            await Promise.all(
                keys
                    .filter((key) => key !== SHELL_CACHE && key !== CDN_CACHE)
                    .map((key) => caches.delete(key))
            );
            await self.clients.claim();
        })()
    );
});

self.addEventListener("message", (event) => {
    const data = event.data;
    if (!data || data.type !== "WARM_RESOURCES" || !Array.isArray(data.urls)) {
        return;
    }
    event.waitUntil(
        (async () => {
            const cdn = await caches.open(CDN_CACHE);
            const unique = Array.from(new Set(data.urls));
            await Promise.allSettled(
                unique.map(async (rawUrl) => {
                    let parsed;
                    try {
                        parsed = new URL(rawUrl);
                    } catch {
                        return;
                    }
                    if (!ALLOWED_CDN_HOSTS.has(parsed.hostname)) {
                        return;
                    }
                    const existing = await cdn.match(rawUrl);
                    if (existing) {
                        return;
                    }
                    const resp = await fetch(rawUrl);
                    if (resp && (resp.ok || resp.type === "opaque")) {
                        await cdn.put(rawUrl, resp);
                    }
                })
            );
        })()
    );
});

async function fetchWithTimeout(request, timeoutMs) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        return await fetch(request, { cache: "no-cache", signal: controller.signal });
    } finally {
        clearTimeout(timer);
    }
}

async function handleSameOrigin(request) {
    const cache = await caches.open(SHELL_CACHE);
    const isNav = request.mode === "navigate";
    const cached =
        (await cache.match(request)) ||
        (isNav ? (await cache.match("./index.html")) || (await cache.match("./")) : null);

    try {
        const networkResp = cached
            ? await fetchWithTimeout(request, NETWORK_TIMEOUT_MS)
            : await fetch(request);
        if (networkResp && networkResp.ok) {
            const putKey = isNav ? "./index.html" : request;
            cache.put(putKey, networkResp.clone()).catch(() => {});
        }
        return networkResp;
    } catch {
        if (cached) {
            return cached;
        }
        throw new Error("Offline and resource not cached");
    }
}

async function handleCdn(request, url) {
    const cache = await caches.open(CDN_CACHE);
    const cached = await cache.match(request);
    const isImmutablePyscript =
        url.hostname === "pyscript.net" && url.pathname.startsWith("/releases/2026.7.2/");

    if (cached && isImmutablePyscript) {
        return cached;
    }

    const fetchPromise = fetch(request)
        .then((resp) => {
            if (resp && (resp.ok || resp.type === "opaque")) {
                cache.put(request, resp.clone()).catch(() => {});
            }
            return resp;
        })
        .catch(() => null);

    if (cached) {
        return cached;
    }
    const fresh = await fetchPromise;
    if (fresh) {
        return fresh;
    }
    throw new Error("Offline and CDN asset not cached");
}

self.addEventListener("fetch", (event) => {
    const request = event.request;
    if (request.method !== "GET") {
        return;
    }
    const url = new URL(request.url);

    // Same-origin static assets & navigations (never intercept non-HTTP schemes)
    if (url.origin === self.location.origin) {
        event.respondWith(handleSameOrigin(request));
        return;
    }

    // Pinned CDN dependencies only; leave Supabase & Frankfurter API calls untouched
    if (ALLOWED_CDN_HOSTS.has(url.hostname)) {
        event.respondWith(handleCdn(request, url));
    }
});
