// Touch and hover effects. Visual only: no handler here prevents or changes a click.
(() => {
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");
  if (reduce.matches) return;
  const canHover = window.matchMedia("(hover: hover) and (pointer: fine)");

  // 1. Ripple where the finger or mouse presses
  const RIPPLE = ".btn, .product-tile, .category-pill, .side-nav a, .tabbar a, .tabbar button, .order-type, " +
    ".filter-tabs a, .billing-payment-tabs a, .metric-link, .queue-card, .guest-quantity-step, .guest-submit, " +
    ".pos-mobile-cart-bar > a, .pos-mobile-cart-bar > button, .portal-submit, .owner-action";
  document.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    const el = e.target.closest(RIPPLE);
    if (!el || el.disabled || el.classList.contains("disabled")) return;
    const r = el.getBoundingClientRect();
    const size = Math.max(r.width, r.height) * 2.2;
    const wave = document.createElement("span");
    wave.className = "fx-ripple";
    wave.style.width = wave.style.height = size + "px";
    wave.style.left = (e.clientX - r.left - size / 2) + "px";
    wave.style.top = (e.clientY - r.top - size / 2) + "px";
    if (getComputedStyle(el).position === "static") el.classList.add("fx-host");
    const box = document.createElement("span");
    box.className = "fx-ripple-box";
    box.setAttribute("aria-hidden", "true");
    box.appendChild(wave);
    el.appendChild(box);
    const done = () => box.remove();
    wave.addEventListener("animationend", done);
    setTimeout(done, 900);
  }, { passive: true });

  // 2. Light that follows the mouse, and a gentle 3D tilt
  const GLOW = ".metric-card, .product-tile, .panel-card, .form-card, .cart-panel, .queue-card, .ticket-card, .guest-product, .owner-stat, .pe-card";
  const TILT = ".product-tile, .metric-link, .metric-card";
  let tilted = null;
  let frame = 0;
  const untilt = () => {
    if (!tilted) return;
    tilted.style.transform = "";
    tilted.classList.remove("fx-tilting");
    tilted = null;
  };
  document.addEventListener("pointermove", (e) => {
    if (e.pointerType !== "mouse" || !canHover.matches) return;
    if (frame) cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      frame = 0;
      const card = e.target.closest(GLOW);
      if (card) {
        const r = card.getBoundingClientRect();
        card.style.setProperty("--mx", (e.clientX - r.left) + "px");
        card.style.setProperty("--my", (e.clientY - r.top) + "px");
        card.classList.add("fx-lit");
      }
      const tile = e.target.closest(TILT);
      if (tile !== tilted) untilt();
      if (tile) {
        const r = tile.getBoundingClientRect();
        const x = (e.clientX - r.left) / r.width - 0.5;
        const y = (e.clientY - r.top) / r.height - 0.5;
        tile.classList.add("fx-tilting");
        tile.style.transform = `perspective(700px) rotateX(${(-y * 5).toFixed(2)}deg) rotateY(${(x * 5).toFixed(2)}deg) translateY(-3px)`;
        tilted = tile;
      }
    });
  }, { passive: true });
  document.addEventListener("pointerout", (e) => {
    const card = e.target.closest && e.target.closest(GLOW);
    if (card && !card.contains(e.relatedTarget)) card.classList.remove("fx-lit");
    if (tilted && !tilted.contains(e.relatedTarget)) untilt();
  }, { passive: true });
  window.addEventListener("blur", untilt);

  // 3. A tiny buzz on Android when adding an item (ignored where unsupported)
  document.addEventListener("click", (e) => {
    if (navigator.vibrate && e.target.closest(".add-product, .guest-quantity-step, .pos-picker-add")) {
      try { navigator.vibrate(8); } catch (err) { /* not allowed: ignore */ }
    }
  }, { passive: true });
})();
