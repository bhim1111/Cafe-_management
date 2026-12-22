(() => {
  const config = window.cafePOS;
  const cart = new Map();
  let activeCategory = "all";
  let orderType = config.initialOrderType || "takeaway";
  const currency = config.currency;
  const money = (amount) => `${currency} ${Number(amount || 0).toFixed(2)}`;
  const cartNode = document.getElementById("cartItems");
  const discountNode = document.getElementById("discountInput");
  const loyaltyPointsNode = document.getElementById("loyaltyPointsInput");
  const loyaltyRedemptionRow = document.getElementById("loyaltyRedemptionRow");
  const loyaltyPointsHint = document.getElementById("loyaltyPointsHint");
  const loyaltyDiscountRow = document.getElementById("loyaltyDiscountDisplay");
  const loyaltyDiscountText = document.getElementById("loyaltyDiscountText");
  const orderNotesNode = document.getElementById("orderNotes");
  const customerNode = document.getElementById("customerSelect");
  const clearCartButton = document.getElementById("clearCart");
  const confirmOrderButton = document.getElementById("confirmOrderButton");
  const searchNode = document.getElementById("productSearch");
  const searchClearButton = document.getElementById("clearProductSearch");
  const searchCountNode = document.getElementById("productSearchCount");
  const searchEmptyNode = document.getElementById("productSearchEmpty");
  const clearMenuFiltersButton = document.getElementById("clearMenuFilters");
  const productTiles = [...document.querySelectorAll(".product-tile")];
  const tableSelect = document.getElementById("tableSelect");
  const messageNode = document.getElementById("checkoutMessage");
  const mobileCartCount = document.getElementById("mobileCartCount");
  const mobileCartCountLabel = document.getElementById("mobileCartCountLabel");
  const mobileCartTotal = document.getElementById("mobileCartTotal");
  const cartCountLabel = document.getElementById("cartCountLabel");
  const mobileCartBar = document.getElementById("posMobileCartBar");
  const cartPanel = document.getElementById("cartPanel");
  let submittingOrder = false;

  function totals() {
    const subtotal = [...cart.values()].reduce((sum, item) => sum + item.price * item.quantity, 0);
    const discount = Math.min(Math.max(Number(discountNode.value) || 0, 0), subtotal);
    const pointsPerDiscountUnit = Number(config.loyaltyPointsPerCurrencyDiscount) || 100;
    const selectedCustomer = customerNode.selectedOptions[0];
    const availablePoints = Number(selectedCustomer.dataset.loyaltyPoints) || 0;
    const pointsEntered = Math.max(0, Math.floor(Number(loyaltyPointsNode?.value) || 0));
    const maximumRedeemable = Math.floor(Math.max(subtotal - discount, 0) * pointsPerDiscountUnit);
    const loyaltyPointsRedeemed = Math.min(pointsEntered, availablePoints, maximumRedeemable);
    const loyaltyDiscount = Math.round((loyaltyPointsRedeemed / pointsPerDiscountUnit) * 100) / 100;
    const tax = (subtotal - discount - loyaltyDiscount) * Number(config.taxRate) / 100;
    return {
      subtotal,
      discount,
      loyaltyPointsRedeemed,
      loyaltyDiscount,
      tax,
      total: subtotal - discount - loyaltyDiscount + tax,
    };
  }

  function render() {
    const entries = [...cart.values()];
    const totalQuantity = entries.reduce((sum, item) => sum + item.quantity, 0);
    document.getElementById("cartCount").textContent = totalQuantity;
    cartCountLabel.textContent = totalQuantity === 1 ? "item" : "items";
    mobileCartCount.textContent = totalQuantity;
    mobileCartCountLabel.textContent = totalQuantity === 1 ? "item" : "items";
    if (!entries.length) {
      cartNode.innerHTML = '<div class="cart-empty"><i class="fa-solid fa-basket-shopping"></i><strong>Your basket is empty</strong><span>Choose an item from the menu to begin.</span></div>';
    } else {
      cartNode.innerHTML = entries.map((item) => `<div class="cart-row" data-id="${item.id}"><div><div class="cart-product-name">${escapeHtml(item.name)}</div>${item.addons.length ? `<div class="cart-addons">${item.addons.map((addon) => escapeHtml(addon.name)).join(" · ")}</div>` : ""}<div class="cart-product-price">${money(item.price)} each</div><div class="quantity-control mt-2"><button type="button" data-action="minus" aria-label="Decrease quantity">−</button><span>${item.quantity}</span><button type="button" data-action="plus" aria-label="Increase quantity">+</button></div></div><strong class="cart-row-total">${money(item.price * item.quantity)}</strong></div>`).join("");
    }
    const amounts = totals();
    document.getElementById("cartCount").setAttribute("aria-label", `${totalQuantity} ${totalQuantity === 1 ? "item" : "items"}`);
    document.getElementById("subtotalText").textContent = money(amounts.subtotal);
    document.getElementById("taxText").textContent = money(amounts.tax);
    document.getElementById("totalText").textContent = money(amounts.total);
    if (loyaltyRedemptionRow) {
      const selectedCustomer = customerNode.selectedOptions[0];
      const availablePoints = Number(selectedCustomer.dataset.loyaltyPoints) || 0;
      loyaltyRedemptionRow.classList.toggle("d-none", availablePoints === 0);
      loyaltyPointsNode.value = amounts.loyaltyPointsRedeemed;
      loyaltyPointsNode.max = Math.min(
        availablePoints,
        Math.floor(Math.max(amounts.subtotal - amounts.discount, 0) * Number(config.loyaltyPointsPerCurrencyDiscount || 100)),
      );
      loyaltyPointsHint.textContent = `${availablePoints} available · ${money(1)} off per ${config.loyaltyPointsPerCurrencyDiscount} points`;
      loyaltyDiscountRow.classList.toggle("d-none", amounts.loyaltyDiscount === 0);
      loyaltyDiscountText.textContent = `−${money(amounts.loyaltyDiscount)}`;
    }
    mobileCartTotal.textContent = money(amounts.total);
    confirmOrderButton.disabled = !entries.length || submittingOrder;
  }

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (char) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[char]));
  }

  function filterProducts() {
    const query = searchNode.value.trim().toLowerCase();
    let visibleCount = 0;
    productTiles.forEach((tile) => {
      const matchesCategory = activeCategory === "all" || tile.dataset.category === activeCategory;
      const searchableText = `${tile.dataset.name} ${tile.dataset.categoryName}`.toLowerCase();
      const matchesSearch = !query || searchableText.includes(query);
      const isVisible = matchesCategory && matchesSearch;
      tile.classList.toggle("hidden", !isVisible);
      if (isVisible) visibleCount += 1;
    });
    searchClearButton.hidden = !searchNode.value;
    searchCountNode.textContent = query || activeCategory !== "all"
      ? `${visibleCount} of ${productTiles.length} menu items`
      : `${productTiles.length} menu items`;
    if (searchEmptyNode) searchEmptyNode.hidden = productTiles.length === 0 || visibleCount > 0;
  }

  function addTileToCart(tile) {
    const id = tile.dataset.product;
    const selectedAddons = [...tile.querySelectorAll(".addon-choice:checked")].map((choice) => ({
      id: choice.value,
      name: choice.dataset.name,
      price: Number(choice.dataset.price),
    }));
    const addonKey = selectedAddons.map((addon) => addon.id).sort().join("-");
    const cartKey = `${id}${addonKey ? `-${addonKey}` : ""}`;
    const addonExtra = selectedAddons.reduce((sum, addon) => sum + addon.price, 0);
    const item = cart.get(cartKey) || {
      id: cartKey,
      productId: id,
      name: tile.dataset.name,
      addons: selectedAddons,
      price: Number(tile.dataset.price) + addonExtra,
      quantity: 0,
    };
    if (item.quantity < 99) item.quantity += 1;
    cart.set(cartKey, item);
    messageNode.textContent = "";
    render();
  }

  document.querySelectorAll(".product-tile").forEach((tile) => {
    tile.addEventListener("click", (event) => {
      if (event.target.closest(".addon-options")) return;
      addTileToCart(tile);
    });
  });
  document.querySelectorAll(".category-pill").forEach((button) => button.addEventListener("click", () => {
    activeCategory = button.dataset.category;
    document.querySelectorAll(".category-pill").forEach((pill) => {
      const active = pill === button;
      pill.classList.toggle("active", active);
      pill.setAttribute("aria-pressed", String(active));
    });
    filterProducts();
  }));
  searchNode.addEventListener("input", filterProducts);
  searchNode.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && searchNode.value) {
      searchNode.value = "";
      filterProducts();
    }
  });
  searchClearButton.addEventListener("click", () => {
    searchNode.value = "";
    filterProducts();
    searchNode.focus();
  });
  if (clearMenuFiltersButton) {
    clearMenuFiltersButton.addEventListener("click", () => {
      searchNode.value = "";
      activeCategory = "all";
      document.querySelectorAll(".category-pill").forEach((pill) => {
        const active = pill.dataset.category === "all";
        pill.classList.toggle("active", active);
        pill.setAttribute("aria-pressed", String(active));
      });
      filterProducts();
      searchNode.focus();
    });
  }
  filterProducts();
  cartNode.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-action]");
    if (!button) return;
    const row = button.closest(".cart-row");
    const item = cart.get(row.dataset.id);
    item.quantity += button.dataset.action === "plus" ? 1 : -1;
    if (item.quantity <= 0) cart.delete(item.id);
    render();
  });
  clearCartButton.addEventListener("click", () => {
    cart.clear();
    render();
  });
  confirmOrderButton.addEventListener("click", async () => {
    if (submittingOrder) return;
    if (!cart.size) {
      messageNode.textContent = "Choose at least one menu item first.";
      return;
    }
    if (orderType === "dine_in" && !tableSelect.value) {
      messageNode.textContent = "Choose a table before sending this dine-in order.";
      return;
    }
    submittingOrder = true;
    messageNode.textContent = "";
    messageNode.textContent = "Saving order and sending it to the kitchen…";
    render();
    try {
      const amounts = totals();
      const response = await fetch(config.createOrderUrl, {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
        body: JSON.stringify({
          items: [...cart.values()].map(({productId, quantity, addons}) => ({
            product_id: productId,
            quantity,
            addon_ids: addons.map((addon) => addon.id),
          })),
          order_type: orderType,
          table_id: orderType === "dine_in" ? tableSelect.value : null,
          customer_id: customerNode.value || null,
          discount: amounts.discount.toFixed(2),
          loyalty_points_to_redeem: amounts.loyaltyPointsRedeemed,
          notes: orderNotesNode.value,
        }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Order could not be saved.");
      window.location.assign(result.order_url);
    } catch (error) {
      submittingOrder = false;
      messageNode.textContent = error.message || "Order could not be saved. Please try again.";
      render();
    }
  });
  document.querySelectorAll(".order-type").forEach((button) => button.addEventListener("click", () => {
    orderType = button.dataset.type;
    document.querySelectorAll(".order-type").forEach((type) => type.classList.toggle("active", type === button));
    tableSelect.classList.toggle("d-none", orderType !== "dine_in");
    render();
  }));
  document.querySelectorAll(".order-type").forEach((button) => {
    button.classList.toggle("active", button.dataset.type === orderType);
  });
  tableSelect.classList.toggle("d-none", orderType !== "dine_in");
  discountNode.addEventListener("input", render);
  loyaltyPointsNode?.addEventListener("input", render);
  orderNotesNode.addEventListener("input", render);
  customerNode.addEventListener("change", render);
  tableSelect.addEventListener("change", render);

  function csrfToken() {
    // Prefer the token rendered into the page; fall back to the cookie.
    const field = document.querySelector("input[name=csrfmiddlewaretoken]");
    return (field && field.value) || getCookie("csrftoken");
  }

  function getCookie(name) {
    const cookie = document.cookie.split("; ").find((row) => row.startsWith(`${name}=`));
    return cookie ? decodeURIComponent(cookie.split("=")[1]) : "";
  }

  render();
  if ("IntersectionObserver" in window) {
    const cartVisibility = new IntersectionObserver(([entry]) => {
      mobileCartBar.classList.toggle("cart-visible", entry.isIntersecting);
    });
    cartVisibility.observe(cartPanel);
  }
})();
