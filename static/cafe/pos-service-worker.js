const OFFLINE_PAGE = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#003bdd">
  <title>Connection needed · Bmestro POS</title>
  <style>
    body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:#f5f7fb;color:#0f1729;font:16px system-ui,sans-serif}
    main{max-width:420px;padding:32px 24px;border:1px solid #dde4f3;border-radius:20px;background:#ffffff;text-align:center;box-shadow:0 12px 35px #2221}
    .mark{width:58px;height:58px;margin:0 auto 18px;border-radius:17px;background:#003bdd;color:#ffffff;display:grid;place-items:center;font-size:30px}
    h1{margin:0 0 10px;font-size:22px}
    p{margin:0;color:#5b6478;line-height:1.55}
    button{margin-top:22px;padding:12px 18px;border:0;border-radius:10px;background:#003bdd;color:#ffffff;font:600 15px system-ui,sans-serif}
  </style>
</head>
<body>
  <main>
    <div class="mark" aria-hidden="true"><svg width="26" viewBox="467 317 999 1303" fill="currentColor" aria-hidden="true" focusable="false"><circle cx="602" cy="452" r="135"/><path fill-rule="evenodd" d="M737 620H966A500 500 0 1 1 467 1120V888H737ZM737 891H966A229 229 0 1 1 737 1120Z"/></svg></div>
    <h1>Connection needed</h1>
    <p>Bmestro POS needs an internet connection. If you were saving an order or payment, check whether it completed before trying again.</p>
    <button type="button" onclick="location.reload()">Try again</button>
  </main>
</body>
</html>`;

// Static files (CSS, JS, icons, fonts) are cached so the app opens fast even on
// a slow connection. Pages and data are always fetched fresh from the server.
const STATIC_CACHE = "cafe-pos-static-v1";
const CDN_HOSTS = ["cdn.jsdelivr.net", "cdnjs.cloudflare.com"];

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter((name) => name.startsWith("cafe-pos-static-") && name !== STATIC_CACHE).map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

function isCacheableAsset(url) {
  if (url.origin === self.location.origin) {
    // Hashed file names (app.1a2b3c4d5e6f.css) never change, so they are safe to keep.
    return url.pathname.startsWith("/static/") && /\.[0-9a-f]{12}\.[a-z0-9]+$/i.test(url.pathname);
  }
  return CDN_HOSTS.includes(url.hostname);
}

async function cacheFirst(request) {
  const cache = await caches.open(STATIC_CACHE);
  const hit = await cache.match(request);
  if (hit) return hit;
  const response = await fetch(request);
  if (response && (response.ok || response.type === "opaque")) cache.put(request, response.clone());
  return response;
}

self.addEventListener("fetch", (event) => {
  const {request} = event;
  if (request.method === "GET" && request.mode !== "navigate") {
    const url = new URL(request.url);
    if (isCacheableAsset(url)) event.respondWith(cacheFirst(request));
    return;
  }
  if (request.method !== "GET" && request.method !== "POST") return;
  if (request.mode !== "navigate") return;

  event.respondWith(
    fetch(request).catch(() => new Response(OFFLINE_PAGE, {
      status: 503,
      headers: {"Content-Type": "text/html; charset=utf-8"},
    })),
  );
});
