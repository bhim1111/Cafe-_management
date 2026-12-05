(() => {
  const toggle = document.getElementById("menuToggle");
  const sidebar = document.getElementById("sidebar");
  const backdrop = document.getElementById("sidebarBackdrop");
  if (!toggle || !sidebar || !backdrop) return;

  function setMenuOpen(isOpen) {
    sidebar.classList.toggle("open", isOpen);
    backdrop.hidden = !isOpen;
    toggle.setAttribute("aria-expanded", String(isOpen));
    document.body.classList.toggle("nav-open", isOpen);
  }

  toggle.addEventListener("click", () => {
    setMenuOpen(!sidebar.classList.contains("open"));
  });
  backdrop.addEventListener("click", () => setMenuOpen(false));
  sidebar.querySelectorAll("a").forEach((link) => {
    link.addEventListener("click", () => setMenuOpen(false));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && sidebar.classList.contains("open")) {
      setMenuOpen(false);
      toggle.focus();
    }
  });
  window.addEventListener("resize", () => {
    if (window.innerWidth > 900 && sidebar.classList.contains("open")) {
      setMenuOpen(false);
    }
  });
})();

(() => {
  const form = document.getElementById("guestOrderForm");
  if (!form) return;

  const cards = [...form.querySelectorAll(".guest-product")];
  const cartPayload = document.getElementById("guestCartPayload");
  const countDisplay = document.getElementById("guestItemCount");
  const totalDisplay = document.getElementById("guestTotal");
  const submitButton = document.getElementById("guestSubmit");
  const currency = window.guestOrderConfig.currency;
  const taxRate = Number(window.guestOrderConfig.taxRate) || 0;

  function setQuantity(card, nextValue) {
    const quantity = card.querySelector(".guest-quantity");
    quantity.value = String(Math.max(0, Math.min(99, Number.parseInt(nextValue, 10) || 0)));
  }

  function getCart() {
    return cards.flatMap((card) => {
      const quantity = Number.parseInt(card.querySelector(".guest-quantity").value, 10) || 0;
      if (quantity < 1) return [];
      const addonIds = [...card.querySelectorAll(".guest-addon:checked")].map((addon) => addon.value);
      return [{
        product_id: card.dataset.productId,
        quantity,
        addon_ids: addonIds
      }];
    });
  }

  function updateSummary() {
    let subtotal = 0;
    let itemCount = 0;
    cards.forEach((card) => {
      const quantity = Number.parseInt(card.querySelector(".guest-quantity").value, 10) || 0;
      const addons = [...card.querySelectorAll(".guest-addon:checked")]
        .reduce((sum, addon) => sum + Number(addon.dataset.price), 0);
      subtotal += (Number(card.dataset.price) + addons) * quantity;
      itemCount += quantity;
    });
    const total = subtotal * (1 + taxRate / 100);
    countDisplay.textContent = String(itemCount);
    totalDisplay.textContent = `${currency} ${total.toFixed(2)}`;
    submitButton.disabled = itemCount === 0;
  }

  cards.forEach((card) => {
    card.querySelectorAll(".guest-quantity-step").forEach((button) => {
      button.addEventListener("click", () => {
        const quantity = card.querySelector(".guest-quantity");
        setQuantity(card, Number(quantity.value) + Number(button.dataset.step));
        updateSummary();
      });
    });
    card.querySelector(".guest-quantity").addEventListener("input", (event) => {
      setQuantity(card, event.target.value);
      updateSummary();
    });
    card.querySelectorAll(".guest-addon").forEach((addon) => {
      addon.addEventListener("change", updateSummary);
    });
  });

  try {
    const initialCart = JSON.parse(document.getElementById("guest-initial-cart").textContent);
    initialCart.forEach((item) => {
      const card = cards.find((candidate) => candidate.dataset.productId === String(item.product_id));
      if (!card) return;
      setQuantity(card, item.quantity);
      (item.addon_ids || []).forEach((addonId) => {
        const checkbox = [...card.querySelectorAll(".guest-addon")]
          .find((addon) => addon.value === String(addonId));
        if (checkbox) checkbox.checked = true;
      });
    });
  } catch (error) {
    console.error("Could not restore the guest order basket.", error);
  }
  updateSummary();

  form.addEventListener("submit", (event) => {
    const cart = getCart();
    if (!cart.length) {
      event.preventDefault();
      return;
    }
    cartPayload.value = JSON.stringify(cart);
    submitButton.disabled = true;
    submitButton.innerHTML = 'Sending order <i class="fa-solid fa-spinner fa-spin"></i>';
  });
})();
