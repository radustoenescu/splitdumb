/* Splitdumb Service Worker
 * - Pre-caches the entire local app shell + all 13 pinned CDN runtime files
 *   (Pico.css, Supabase JS, PyScript 2026.7.2 chunks, MicroPython 1.28.0-6 .mjs + .wasm)
 *   during install so cold-starting offline works even after a single online run + force-close.
 * - Same-origin files: Network-first (1.8s timeout + fast-fail circuit breaker) -> cache fallback
 *   so GitHub Pages deploys update immediately when online while booting instantly offline.
 * - Pinned CDN files: Cache-first (immutable releases) / stale-while-revalidate.
 * - Supabase API & Frankfurter FX requests: NEVER intercepted.
 */

const SHELL_CACHE = "splitdumb-shell-v4";
const CDN_CACHE = "splitdumb-cdn-v2";
const NETWORK_TIMEOUT_MS = 1800;
const OFFLINE_COOLDOWN_MS = 5000;

let offlineUntil = 0;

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
    "https://pyscript.net/releases/2026.7.2/core-Ze80f4LS.js",
    "https://pyscript.net/releases/2026.7.2/deprecations-manager-BKMZjhaL.js",
    "https://pyscript.net/releases/2026.7.2/donkey-C_Uxdfr8.js",
    "https://pyscript.net/releases/2026.7.2/error-BQWK5Wkw.js",
    "https://pyscript.net/releases/2026.7.2/py-editor-CJghpysI.js",
    "https://pyscript.net/releases/2026.7.2/py-game-CAcsfHPF.js",
    "https://pyscript.net/releases/2026.7.2/py-terminal-D05dSP7E.js",
    "https://cdn.jsdelivr.net/npm/@micropython/micropython-webassembly-pyscript@1.28.0-6/micropython.mjs",
    "https://cdn.jsdelivr.net/npm/@micropython/micropython-webassembly-pyscript@1.28.0-6/micropython.wasm",
];

const ALLOWED_CDN_HOSTS = new Set(["pyscript.net", "cdn.jsdelivr.net"]);

function resolveScopeUrl(relPath) {
    return new URL(relPath, self.registration.scope).href;
}

async function putCleanResponse(cache, keyUrl, resp) {
    if (!resp || (!resp.ok && resp.type !== "opaque")) {
        throw new Error(`Bad response caching ${keyUrl}`);
    }
    // Safari/WebKit rejects cached Responses with redirected=true on subresource/nav loads
    if (resp.redirected && resp.type !== "opaque") {
        const body = await resp.clone().arrayBuffer();
        const clean = new Response(body, {
            status: resp.status,
            statusText: resp.statusText,
            headers: resp.headers,
        });
        await cache.put(keyUrl, clean);
        return;
    }
    await cache.put(keyUrl, resp.clone());
}

self.addEventListener("install", (event) => {
    event.waitUntil(
        (async () => {
            const shell = await caches.open(SHELL_CACHE);
            await Promise.all(
                LOCAL_ASSETS.map(async (asset) => {
                    const targetUrl = resolveScopeUrl(asset);
                    const resp = await fetch(new Request(targetUrl, { cache: "reload" }));
                    await putCleanResponse(shell, targetUrl, resp);
                })
            );

            const cdn = await caches.open(CDN_CACHE);
            await Promise.all(
                CDN_ASSETS.map(async (url) => {
                    const existing = await cdn.match(url, { ignoreVary: true });
                    if (existing) {
                        return;
                    }
                    const resp = await fetch(url, { mode: "cors", credentials: "omit" });
                    await putCleanResponse(cdn, url, resp);
                })
            );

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
                    const existing = await cdn.match(rawUrl, { ignoreVary: true });
                    if (existing) {
                        return;
                    }
                    const resp = await fetch(rawUrl, { mode: "cors", credentials: "omit" });
                    await putCleanResponse(cdn, rawUrl, resp);
                })
            );
        })()
    );
});

async function fetchWithTimeout(request, timeoutMs) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        return await fetch(request.url, { cache: "no-cache", signal: controller.signal });
    } finally {
        clearTimeout(timer);
    }
}

function isDefinitelyOffline() {
    if (self.navigator && self.navigator.onLine === false) {
        return true;
    }
    return Date.now() < offlineUntil;
}

async function matchSameOriginCache(cache, request, url) {
    const exact = await cache.match(request.url, { ignoreVary: true });
    if (exact) {
        return exact;
    }
    const cleanUrl = `${url.origin}${url.pathname}`;
    const withoutQuery = await cache.match(cleanUrl, { ignoreVary: true });
    if (withoutQuery) {
        return withoutQuery;
    }
    if (request.mode === "navigate" || url.pathname.endsWith("/")) {
        return (
            (await cache.match(resolveScopeUrl("./index.html"), { ignoreVary: true })) ||
            (await cache.match(resolveScopeUrl("./"), { ignoreVary: true }))
        );
    }
    return null;
}

async function handleSameOrigin(request, url) {
    const cache = await caches.open(SHELL_CACHE);
    const isNav = request.mode === "navigate";
    const cached = await matchSameOriginCache(cache, request, url);

    if (cached && isDefinitelyOffline()) {
        return cached;
    }

    try {
        const networkResp = cached
            ? await fetchWithTimeout(request, NETWORK_TIMEOUT_MS)
            : await fetch(request);
        if (networkResp && networkResp.ok) {
            offlineUntil = 0;
            const putKey = isNav ? resolveScopeUrl("./index.html") : `${url.origin}${url.pathname}`;
            putCleanResponse(cache, putKey, networkResp).catch(() => {});
        }
        return networkResp;
    } catch {
        offlineUntil = Date.now() + OFFLINE_COOLDOWN_MS;
        if (cached) {
            return cached;
        }
        throw new Error("Offline and resource not cached");
    }
}

async function handleCdn(request, url) {
    const cache = await caches.open(CDN_CACHE);
    const cached = await cache.match(request.url, { ignoreVary: true });
    const isImmutableRelease =
        (url.hostname === "pyscript.net" && url.pathname.startsWith("/releases/2026.7.2/")) ||
        (url.hostname === "cdn.jsdelivr.net" &&
            url.pathname.includes("@micropython/micropython-webassembly-pyscript@1.28.0-6/"));

    if (cached && (isImmutableRelease || isDefinitelyOffline())) {
        return cached;
    }

    const fetchPromise = fetch(request.url, { mode: "cors", credentials: "omit" })
        .then(async (resp) => {
            if (resp && resp.ok) {
                await putCleanResponse(cache, request.url, resp);
                return await cache.match(request.url, { ignoreVary: true });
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

    if (url.origin === self.location.origin) {
        event.respondWith(handleSameOrigin(request, url));
        return;
    }

    if (ALLOWED_CDN_HOSTS.has(url.hostname)) {
        event.respondWith(handleCdn(request, url));
    }
});
