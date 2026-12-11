const OFFLINE_PAGE = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#630132">
  <title>Connection needed · Cafe POS</title>
  <style>
    body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:#fbfaef;color:#2b1d24;font:16px system-ui,sans-serif}
    main{max-width:420px;padding:32px 24px;border:1px solid #e7dfcf;border-radius:20px;background:#fffef7;text-align:center;box-shadow:0 12px 35px #2221}
    .mark{width:58px;height:58px;margin:0 auto 18px;border-radius:17px;background:#f5f5db;color:#630132;display:grid;place-items:center;font-size:30px}
    h1{margin:0 0 10px;font-size:22px}
    p{margin:0;color:#82727a;line-height:1.55}
    button{margin-top:22px;padding:12px 18px;border:0;border-radius:10px;background:#630132;color:#fffef7;font:600 15px system-ui,sans-serif}
  </style>
</head>
<body>
  <main>
    <div class="mark" aria-hidden="true">☕</div>
    <h1>Connection needed</h1>
    <p>Cafe POS needs an internet connection. If you were saving an order or payment, check whether it completed before trying again.</p>
    <button type="button" onclick="location.reload()">Try again</button>
  </main>
</body>
</html>`;

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  const {request} = event;
  if (request.method !== "GET" && request.method !== "POST") return;
  if (request.mode !== "navigate") return;

  event.respondWith(
    fetch(request).catch(() => new Response(OFFLINE_PAGE, {
      status: 503,
      headers: {"Content-Type": "text/html; charset=utf-8"},
    })),
  );
});
