// Live reward-claim alerts for staff: badge, pop-up and a short chime.
(() => {
  const root = document.getElementById("claimAlerts");
  if (!root) return;
  const feedUrl = root.dataset.feed;
  const listUrl = root.dataset.list;
  const SEEN_KEY = "cafe.seenClaims";
  const FAST = 12000;
  const SLOW = 45000;
  const baseTitle = document.title.replace(/^\(\d+\) 🎁 /, "");
  let seen;
  try { seen = new Set(JSON.parse(localStorage.getItem(SEEN_KEY) || "[]")); } catch (error) { seen = new Set(); }
  let timer = null;
  let audio = null;

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));

  // Browsers only allow sound after the person has touched the page once.
  const unlockAudio = () => {
    try {
      audio = audio || new (window.AudioContext || window.webkitAudioContext)();
      if (audio.state === "suspended") audio.resume();
    } catch (error) { audio = null; }
  };
  document.addEventListener("pointerdown", unlockAudio, {once: true, passive: true});
  document.addEventListener("keydown", unlockAudio, {once: true});

  function chime() {
    if (!audio || audio.state !== "running") return;
    const start = audio.currentTime;
    [[880, 0], [1175, 0.14], [1568, 0.28]].forEach(([frequency, delay]) => {
      const osc = audio.createOscillator();
      const gain = audio.createGain();
      osc.type = "sine";
      osc.frequency.value = frequency;
      gain.gain.setValueAtTime(0.0001, start + delay);
      gain.gain.exponentialRampToValueAtTime(0.22, start + delay + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + delay + 0.5);
      osc.connect(gain).connect(audio.destination);
      osc.start(start + delay);
      osc.stop(start + delay + 0.55);
    });
  }

  function dismiss(node) {
    node.classList.add("leaving");
    setTimeout(() => node.remove(), 260);
  }

  function showAlert(claim) {
    const node = document.createElement("div");
    node.className = "claim-alert";
    node.setAttribute("role", "alert");
    node.dataset.claimId = claim.id;
    node.innerHTML = `
      <span class="claim-alert-icon" aria-hidden="true"><i class="fa-solid fa-gift"></i></span>
      <div class="claim-alert-body">
        <small>New reward claim · code <b>${esc(claim.code)}</b></small>
        <strong>${esc(claim.customer)} wants ${esc(claim.reward)}</strong>
        <span>Free ${esc(claim.product)}${claim.note ? ` · <i class="fa-solid fa-location-dot"></i> ${esc(claim.note)}` : ""}</span>
        <div class="claim-alert-actions">
          <a class="btn btn-sm btn-coffee" href="${esc(claim.serve_url)}"><i class="fa-solid fa-cash-register me-1"></i> Serve at POS</a>
          <a class="btn btn-sm btn-light" href="${esc(listUrl)}">All claims</a>
        </div>
      </div>
      <button type="button" class="claim-alert-close" aria-label="Hide this alert"><i class="fa-solid fa-xmark"></i></button>`;
    node.querySelector(".claim-alert-close").addEventListener("click", () => dismiss(node));
    root.prepend(node);
    while (root.children.length > 3) root.lastElementChild.remove();
  }

  function update(data) {
    const count = Number(data.pending) || 0;
    document.querySelectorAll("[data-claim-badge]").forEach((badge) => {
      badge.textContent = count;
      badge.hidden = count === 0;
    });
    document.querySelectorAll("[data-claim-count]").forEach((badge) => { badge.textContent = count; });
    const bell = document.getElementById("claimBell");
    if (bell) {
      bell.hidden = count === 0;
      bell.setAttribute("aria-label", `${count} reward claim${count === 1 ? "" : "s"} waiting`);
    }
    document.title = count ? `(${count}) 🎁 ${baseTitle}` : baseTitle;

    const waitingIds = new Set(data.claims.map((claim) => claim.id));
    // Alerts for claims that were handled somewhere else go away by themselves.
    root.querySelectorAll(".claim-alert").forEach((node) => {
      if (!waitingIds.has(Number(node.dataset.claimId))) dismiss(node);
    });
    const fresh = data.claims.filter((claim) => !seen.has(claim.id));
    if (fresh.length) {
      fresh.forEach((claim) => { showAlert(claim); seen.add(claim.id); });
      chime();
      if (navigator.vibrate) { try { navigator.vibrate([60, 40, 60]); } catch (error) { /* ignore */ } }
      try { localStorage.setItem(SEEN_KEY, JSON.stringify([...seen].slice(-200))); } catch (error) { /* private mode */ }
      if (bell) { bell.classList.remove("ring"); void bell.offsetWidth; bell.classList.add("ring"); }
    }
    document.dispatchEvent(new CustomEvent("cafe:claims", {detail: data}));
  }

  async function poll() {
    clearTimeout(timer);
    try {
      const response = await fetch(feedUrl, {headers: {Accept: "application/json"}, credentials: "same-origin", cache: "no-store"});
      if (response.ok && (response.headers.get("content-type") || "").includes("json")) update(await response.json());
    } catch (error) {
      // Offline or the server is waking up: try again on the next round.
    }
    timer = setTimeout(poll, document.hidden ? SLOW : FAST);
  }

  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  window.addEventListener("online", poll);
  poll();
})();
