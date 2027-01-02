/* Live search, used by every list in the POS.
 *
 * 1. [data-live-search="<css selector>"] filters rows or cards already on the page.
 * 2. form[data-live-results="#id"] is for lists split into pages: it asks the server
 *    while you type, so it searches every record, and swaps only that part of the page.
 */
(() => {
  const clean = (text) => text.normalize("NFC").toLowerCase().replace(/\s+/g, " ");

  // ----- 1. Filter what is on the page -----
  const SKIP = "form, button, select, script, template, .btn";
  const readText = (node) => {
    const parts = [];
    const walk = (parent) => parent.childNodes.forEach((child) => {
      if (child.nodeType === 3) parts.push(child.data);
      else if (child.nodeType === 1 && !child.matches(SKIP)) walk(child);
    });
    walk(node);
    return clean(parts.join(" "));
  };
  const reloaded = window.performance?.getEntriesByType?.("navigation")[0]?.type === "reload";

  document.querySelectorAll("[data-live-search]").forEach((box) => {
    const input = box.querySelector("input");
    const status = box.querySelector("[role=status]");
    const items = [...document.querySelectorAll(box.dataset.liveSearch)]
      .filter((item) => !item.matches(".empty-state") && !item.querySelector(".empty-state"));
    if (!items.length) { box.hidden = true; return; }
    const texts = new Map();
    const apply = () => {
      const words = clean(input.value).split(" ").filter(Boolean);
      let shown = 0;
      items.forEach((item) => {
        if (!texts.has(item)) texts.set(item, readText(item));
        const match = words.every((word) => texts.get(item).includes(word));
        item.classList.toggle("live-hidden", !match);
        if (match) shown += 1;
      });
      status.hidden = !words.length;
      status.textContent = shown ? `Showing ${shown} of ${items.length}` : `Nothing matches “${input.value.trim()}”.`;
    };
    input.addEventListener("input", apply);
    // Enter must not send a form around the list (Combine sizes).
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); input.blur(); } });

    // Pages that refresh themselves (kitchen, reward claims) keep the search across the refresh only.
    const key = `live-search:${window.location.pathname}:${box.dataset.liveSearch}`;
    try {
      const saved = JSON.parse(window.sessionStorage.getItem(key) || "null");
      window.sessionStorage.removeItem(key);
      if (saved && reloaded && Date.now() - saved.time < 20000) {
        input.value = saved.text;
        if (saved.focus) input.focus({preventScroll: true});
      }
      window.addEventListener("pagehide", () => {
        if (!input.value.trim()) return;
        window.sessionStorage.setItem(key, JSON.stringify({
          text: input.value, focus: document.activeElement === input, time: Date.now(),
        }));
      });
    } catch (error) { /* storage is blocked: the search still works */ }
    window.addEventListener("pageshow", apply);
    apply();
  });

  // ----- 2. Ask the server while typing -----
  document.querySelectorAll("form[data-live-results]").forEach((form) => {
    const results = document.querySelector(form.dataset.liveResults);
    const input = form.querySelector("[name=q]");
    if (!results || !input || !window.fetch || !window.DOMParser) return;
    const clear = form.querySelector("[data-live-clear]");
    form.classList.add("is-live");
    let timer;
    let request;
    const address = () => {
      const params = new URLSearchParams();
      new FormData(form).forEach((value, name) => { if (String(value).trim()) params.append(name, value); });
      // Keep the open bill open while searching the order list beside it.
      const keep = form.dataset.liveKeep;
      const kept = keep && new URLSearchParams(window.location.search).get(keep);
      if (kept) params.set(keep, kept);
      const query = params.toString();
      return window.location.pathname + (query ? `?${query}` : "");
    };
    const run = async () => {
      clearTimeout(timer);
      request?.abort();
      const mine = request = new AbortController();
      const url = address();
      if (clear) clear.hidden = !input.value;
      results.setAttribute("aria-busy", "true");
      try {
        const response = await fetch(url, {signal: mine.signal, credentials: "same-origin"});
        // Signed out, or an error: let the browser show that page normally.
        if (!response.ok || response.redirected) { window.location.assign(url); return; }
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const fresh = page.querySelector(form.dataset.liveResults);
        if (mine !== request) return;
        if (!fresh) { window.location.assign(url); return; }
        results.replaceChildren(...document.importNode(fresh, true).childNodes);
        results.removeAttribute("aria-busy");
        window.history.replaceState(window.history.state, "", url);
        document.dispatchEvent(new CustomEvent("live:updated", {detail: {root: results}}));
      } catch (error) {
        if (error.name === "AbortError") return;
        results.removeAttribute("aria-busy");
        results.querySelector(".live-error")?.remove();
        const note = document.createElement("p");
        note.className = "live-error text-danger";
        note.setAttribute("role", "alert");
        note.textContent = "Could not search. Check the internet connection and try again.";
        results.prepend(note);
      }
    };
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, 300); });
    form.addEventListener("change", (event) => { if (event.target !== input) run(); });
    form.addEventListener("submit", (event) => { event.preventDefault(); input.blur(); run(); });
    clear?.addEventListener("click", (event) => { event.preventDefault(); input.value = ""; input.focus(); run(); });
  });
})();
