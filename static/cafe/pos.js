(() => {
  const config = window.cafePOS;
  const cart = new Map();
  let activeCategory = "all";
  let activeMain = "all"; // Food, Drinks...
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
  const rewardDiscountRow = document.getElementById("rewardDiscountDisplay");
  const rewardDiscountLabel = document.getElementById("rewardDiscountLabel");
  const rewardDiscountText = document.getElementById("rewardDiscountText");
  const loyaltyMaxButton = document.getElementById("loyaltyMaxButton");
  const customerSearchNode = document.getElementById("customerSearch");
  const customerResultsNode = document.getElementById("customerResults");
  const customerCardNode = document.getElementById("customerCard");
  const customerSearchBox = document.getElementById("customerSearchBox");
  const customerNewForm = document.getElementById("customerNewForm");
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
  const tableError = document.getElementById("tableError");
  const messageNode = document.getElementById("checkoutMessage");
  const mobileCartCount = document.getElementById("mobileCartCount");
  const mobileCartCountLabel = document.getElementById("mobileCartCountLabel");
  const mobileCartTotal = document.getElementById("mobileCartTotal");
  const cartCountLabel = document.getElementById("cartCountLabel");
  const mobileCartBar = document.getElementById("posMobileCartBar");
  const cartPanel = document.getElementById("cartPanel");
  let submittingOrder = false;

  const loyaltyRules = config.loyalty || {};
  const menuNode = document.getElementById("posMenu");
  const menu = menuNode ? JSON.parse(menuNode.textContent) : {};
  const productPrices = new Map(
    [...document.querySelectorAll(".product-tile")].map((tile) => [tile.dataset.product, {name: tile.dataset.name, price: Number(tile.dataset.price)}]),
  );

  // A reward makes one unit free. Same rule as the server: the cheapest
  // base price of that product in the cart, never more than its smallest size.
  function rewardValueFor(productId) {
    const lines = [...cart.values()].filter((item) => item.productId === String(productId));
    if (!lines.length) return 0;
    const sizes = menu[productId]?.sizes || [];
    let value = Math.min(...lines.map((item) => item.basePrice));
    if (sizes.length) value = Math.min(value, ...sizes.map((size) => Number(size.price)));
    return value;
  }
  let selectedCustomer = null;
  let selectedReward = null;

  // Adding to an order that is already open: one opened with "Add order", or
  // the order of a busy table chosen in the table list.
  const openOrders = JSON.parse(document.getElementById("posOpenOrders").textContent);
  function addTarget() {
    if (openOrders.fixed) return openOrders.fixed;
    return orderType === "dine_in" && openOrders.tables[tableSelect.value] || null;
  }

  function renderAdding(target, added) {
    cartPanel.classList.toggle("is-adding", Boolean(target));
    document.getElementById("addingBox").hidden = !target;
    document.getElementById("cartTitle").textContent = target ? "Add order" : "Current order";
    document.getElementById("totalLabel").textContent = target ? "Adds to the bill" : "Total due";
    document.getElementById("confirmLabel").textContent = target ? "Add order" : "Send order to kitchen";
    document.getElementById("newTotalRow").classList.toggle("d-none", !target || !added);
    if (!target) return;
    const count = target.items.reduce((sum, item) => sum + item.quantity, 0);
    document.getElementById("addingName").textContent = target.name;
    document.getElementById("addingMeta").textContent = `Order #${target.number} · ${count} ${count === 1 ? "item" : "items"} · ${money(target.total)}`;
    document.getElementById("addingItems").innerHTML = target.items.map((item) => `<li><b>${item.quantity}×</b><span>${escapeHtml(item.name)}</span><em>${money(item.total)}</em></li>`).join("");
    document.getElementById("newTotalText").textContent = money(Number(target.total) + added);
  }

  function pointsDiscount(points) {
    const redeemPoints = Number(loyaltyRules.redeemPoints) || 100;
    const redeemValue = Number(loyaltyRules.redeemValue) || 1;
    return Math.floor((points * redeemValue / redeemPoints) * 100 + 1e-9) / 100;
  }

  function maxPointsFor(amount) {
    const redeemPoints = Number(loyaltyRules.redeemPoints) || 100;
    const redeemValue = Number(loyaltyRules.redeemValue) || 1;
    let points = Math.floor(amount * redeemPoints / redeemValue + 1e-9);
    while (points > 0 && pointsDiscount(points) > amount + 1e-9) points -= 1;
    return Math.max(points, 0);
  }

  function cartHasProduct(productId) {
    return [...cart.values()].some((item) => item.productId === String(productId));
  }

  function totals() {
    const subtotal = [...cart.values()].reduce((sum, item) => sum + item.price * item.quantity, 0);
    if (addTarget()) {
      // Discounts, points and rewards belong to the whole bill, not to added items.
      const tax = subtotal * Number(config.taxRate) / 100;
      return {subtotal, discount: 0, rewardDiscount: 0, loyaltyPointsRedeemed: 0, loyaltyDiscount: 0, maximumRedeemable: 0, belowMinimum: false, tax, total: subtotal + tax};
    }
    const discount = Math.min(Math.max(Number(discountNode.value) || 0, 0), subtotal);
    if (selectedReward && !cartHasProduct(selectedReward.productId)) selectedReward = null;
    if (selectedReward) selectedReward.value = rewardValueFor(selectedReward.productId);
    const rewardDiscount = selectedReward ? Math.min(selectedReward.value, Math.max(subtotal - discount, 0)) : 0;
    const availablePoints = selectedCustomer && loyaltyRules.enabled ? selectedCustomer.points : 0;
    const pointsEntered = Math.max(0, Math.floor(Number(loyaltyPointsNode?.value) || 0));
    const maximumRedeemable = Math.min(availablePoints, maxPointsFor(Math.max(subtotal - discount - rewardDiscount, 0)));
    let loyaltyPointsRedeemed = Math.min(pointsEntered, maximumRedeemable);
    const belowMinimum = loyaltyPointsRedeemed > 0 && loyaltyPointsRedeemed < (Number(loyaltyRules.minRedeemPoints) || 1);
    if (belowMinimum) loyaltyPointsRedeemed = 0;
    const loyaltyDiscount = pointsDiscount(loyaltyPointsRedeemed);
    const net = subtotal - discount - rewardDiscount - loyaltyDiscount;
    const tax = net * Number(config.taxRate) / 100;
    return {
      subtotal,
      discount,
      rewardDiscount,
      loyaltyPointsRedeemed,
      loyaltyDiscount,
      maximumRedeemable,
      belowMinimum,
      tax,
      total: net + tax,
    };
  }

  function render() {
    const entries = [...cart.values()];
    const totalQuantity = entries.reduce((sum, item) => sum + item.quantity, 0);
    document.getElementById("cartCount").textContent = totalQuantity;
    cartCountLabel.textContent = totalQuantity === 1 ? "item" : "items";
    mobileCartCount.textContent = totalQuantity;
    mobileCartCountLabel.textContent = totalQuantity === 1 ? "item" : "items";
    mobileCartBar.classList.toggle("is-empty", totalQuantity === 0);
    if (!entries.length) {
      cartNode.innerHTML = '<div class="cart-empty"><i class="fa-solid fa-basket-shopping"></i><strong>Your basket is empty</strong><span>Choose an item from the menu to begin.</span></div>';
    } else {
      cartNode.innerHTML = entries.map((item) => `<div class="cart-row" data-id="${item.id}"><div><div class="cart-product-name">${escapeHtml(item.name)}${item.sizeName ? ` <span class="cart-size">${escapeHtml(item.sizeName)}</span>` : ""}</div>${item.addons.length ? `<div class="cart-addons">${item.addons.map((addon) => escapeHtml(addon.name)).join(" · ")}</div>` : ""}<div class="cart-product-price">${money(item.price)} each</div><div class="quantity-control mt-2"><button type="button" data-action="minus" aria-label="Decrease quantity">−</button><span>${item.quantity}</span><button type="button" data-action="plus" aria-label="Increase quantity">+</button></div></div><strong class="cart-row-total">${money(item.price * item.quantity)}</strong></div>`).join("");
    }
    const amounts = totals();
    renderAdding(addTarget(), amounts.total);
    document.getElementById("cartCount").setAttribute("aria-label", `${totalQuantity} ${totalQuantity === 1 ? "item" : "items"}`);
    document.getElementById("subtotalText").textContent = money(amounts.subtotal);
    document.getElementById("taxText").textContent = money(amounts.tax);
    document.getElementById("totalText").textContent = money(amounts.total);
    if (loyaltyRedemptionRow) {
      const availablePoints = selectedCustomer && loyaltyRules.enabled ? selectedCustomer.points : 0;
      loyaltyRedemptionRow.classList.toggle("d-none", availablePoints === 0);
      if (document.activeElement !== loyaltyPointsNode) loyaltyPointsNode.value = amounts.loyaltyPointsRedeemed;
      loyaltyPointsNode.max = amounts.maximumRedeemable;
      loyaltyPointsHint.textContent = amounts.belowMinimum
        ? `Minimum ${loyaltyRules.minRedeemPoints} points`
        : `${availablePoints} available · ${loyaltyRules.redeemPoints} pts = ${money(loyaltyRules.redeemValue)}`;
      loyaltyDiscountRow.classList.toggle("d-none", amounts.loyaltyDiscount === 0);
      loyaltyDiscountText.textContent = `−${money(amounts.loyaltyDiscount)}`;
    }
    if (rewardDiscountRow) {
      rewardDiscountRow.classList.toggle("d-none", amounts.rewardDiscount === 0);
      rewardDiscountLabel.textContent = selectedReward ? `Free ${selectedReward.productName} (${selectedReward.name})` : "Free item";
      rewardDiscountText.textContent = `−${money(amounts.rewardDiscount)}`;
    }
    renderCustomerCard();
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
      const matchesCategory = (activeMain === "all" || tile.dataset.main === activeMain)
        && (activeCategory === "all" || tile.dataset.category === activeCategory);
      const searchableText = `${tile.dataset.name} ${tile.dataset.categoryName} ${tile.dataset.main}`.toLowerCase();
      const matchesSearch = !query || searchableText.includes(query);
      const isVisible = matchesCategory && matchesSearch;
      tile.classList.toggle("hidden", !isVisible);
      if (isVisible) visibleCount += 1;
    });
    searchClearButton.hidden = !searchNode.value;
    searchCountNode.textContent = query || activeCategory !== "all" || activeMain !== "all"
      ? `${visibleCount} of ${productTiles.length} menu items`
      : `${productTiles.length} menu items`;
    if (searchEmptyNode) searchEmptyNode.hidden = productTiles.length === 0 || visibleCount > 0;
  }

  function defaultSize(product) {
    const sizes = product?.sizes || [];
    return sizes.find((size) => size.default) || sizes[0] || null;
  }

  function addToCart(productId, {size = null, addons = [], quantity = 1} = {}) {
    const product = menu[productId] || {name: productPrices.get(productId)?.name || "Item", price: productPrices.get(productId)?.price || 0};
    const addonKey = addons.map((addon) => addon.id).sort((a, b) => a - b).join("-");
    const cartKey = [productId, size ? `s${size.id}` : "", addonKey].filter(Boolean).join("-");
    const basePrice = Number(size ? size.price : product.price);
    const addonExtra = addons.reduce((sum, addon) => sum + Number(addon.price), 0);
    const item = cart.get(cartKey) || {
      id: cartKey,
      productId: String(productId),
      variantId: size ? size.id : null,
      sizeName: size ? size.name : "",
      name: product.name,
      addons: addons.map((addon) => ({id: String(addon.id), name: addon.name, price: Number(addon.price)})),
      basePrice,
      price: basePrice + addonExtra,
      quantity: 0,
    };
    item.quantity = Math.min(item.quantity + quantity, 99);
    cart.set(cartKey, item);
    messageNode.textContent = "";
    render();
    mobileCartBar.classList.remove("bump");
    void mobileCartBar.offsetWidth;
    mobileCartBar.classList.add("bump");
    if (navigator.vibrate && window.matchMedia("(pointer: coarse)").matches) navigator.vibrate(8);
    const tile = document.querySelector(`.product-tile[data-product="${productId}"]`);
    if (tile) {
      tile.classList.remove("just-added");
      void tile.offsetWidth;
      tile.classList.add("just-added");
    }
  }

  // ----- item picker: size, extras and quantity -----
  const picker = document.getElementById("posPicker");
  const pickerState = {productId: null, size: null, addons: new Set(), quantity: 1, opener: null};

  function pickerTotal() {
    const product = menu[pickerState.productId];
    if (!product) return 0;
    const base = Number(pickerState.size ? pickerState.size.price : product.price);
    const extras = product.addons.filter((addon) => pickerState.addons.has(addon.id)).reduce((sum, addon) => sum + Number(addon.price), 0);
    return (base + extras) * pickerState.quantity;
  }

  function renderPicker() {
    const product = menu[pickerState.productId];
    document.getElementById("pickerSizes").querySelectorAll("[data-size]").forEach((button) => {
      const active = pickerState.size && Number(button.dataset.size) === pickerState.size.id;
      button.classList.toggle("active", Boolean(active));
      button.setAttribute("aria-checked", String(Boolean(active)));
      button.tabIndex = active || (!pickerState.size && button === button.parentNode.firstElementChild) ? 0 : -1;
    });
    document.getElementById("pickerAddons").querySelectorAll("[data-addon]").forEach((button) => {
      const active = pickerState.addons.has(Number(button.dataset.addon));
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    document.getElementById("pickerQty").textContent = pickerState.quantity;
    picker.querySelector('[data-picker-qty="-1"]').disabled = pickerState.quantity <= 1;
    const needsSize = product.sizes.length && !pickerState.size;
    const addButton = document.getElementById("pickerAdd");
    addButton.disabled = Boolean(needsSize);
    addButton.querySelector("span").textContent = needsSize ? "Choose a size" : `Add ${pickerState.quantity > 1 ? pickerState.quantity + " " : ""}to order`;
    document.getElementById("pickerTotal").textContent = needsSize ? "" : money(pickerTotal());
  }

  function openPicker(productId, opener) {
    const product = menu[productId];
    if (!product || !picker) return addToCart(productId);
    Object.assign(pickerState, {productId, size: defaultSize(product), addons: new Set(), quantity: 1, opener});
    document.getElementById("pickerName").textContent = product.name;
    document.getElementById("pickerCategory").textContent = product.category;
    const description = document.getElementById("pickerDescription");
    description.textContent = product.description || "";
    description.hidden = !product.description;
    document.getElementById("pickerPhoto").innerHTML = product.image
      ? `<img src="${escapeHtml(product.image)}" alt="">`
      : '<i class="fa-solid fa-mug-hot" aria-hidden="true"></i>';
    const lowest = product.sizes.length ? Math.min(...product.sizes.map((size) => Number(size.price))) : 0;
    document.getElementById("pickerSizesSection").hidden = !product.sizes.length;
    document.getElementById("pickerSizes").innerHTML = product.sizes.map((size) => {
      const extra = Number(size.price) - lowest;
      return `<button type="button" role="radio" class="pos-picker-size" data-size="${size.id}"><span class="pos-picker-size-check" aria-hidden="true"><i class="fa-solid fa-check"></i></span><b>${escapeHtml(size.name)}</b><strong>${money(size.price)}</strong>${extra > 0 ? `<small>+${money(extra)}</small>` : size.default ? "<small>Most popular</small>" : "<small>&nbsp;</small>"}</button>`;
    }).join("");
    document.getElementById("pickerAddonsSection").hidden = !product.addons.length;
    document.getElementById("pickerAddons").innerHTML = product.addons.map((addon) => `<button type="button" class="pos-picker-addon" data-addon="${addon.id}" aria-pressed="false"><i class="fa-solid fa-plus" aria-hidden="true"></i>${escapeHtml(addon.name)}<small>+${money(addon.price)}</small></button>`).join("");
    renderPicker();
    picker.hidden = false;
    document.body.classList.add("pos-picker-open");
    requestAnimationFrame(() => picker.classList.add("is-open"));
    const focusTarget = picker.querySelector(".pos-picker-size.active") || document.getElementById("pickerAdd");
    setTimeout(() => focusTarget.focus({preventScroll: true}), 60);
  }

  function closePicker() {
    if (!picker || picker.hidden) return;
    picker.classList.remove("is-open");
    document.body.classList.remove("pos-picker-open");
    const panel = picker.querySelector(".pos-picker-panel");
    panel.style.transform = "";
    setTimeout(() => { picker.hidden = true; }, 220);
    pickerState.opener?.focus({preventScroll: true});
  }

  if (picker) {
    picker.addEventListener("click", (event) => {
      if (event.target.closest("[data-picker-close]")) return closePicker();
      const sizeButton = event.target.closest("[data-size]");
      if (sizeButton) {
        pickerState.size = menu[pickerState.productId].sizes.find((size) => size.id === Number(sizeButton.dataset.size));
        return renderPicker();
      }
      const addonButton = event.target.closest("[data-addon]");
      if (addonButton) {
        const id = Number(addonButton.dataset.addon);
        if (pickerState.addons.has(id)) pickerState.addons.delete(id); else pickerState.addons.add(id);
        return renderPicker();
      }
      const qtyButton = event.target.closest("[data-picker-qty]");
      if (qtyButton) {
        pickerState.quantity = Math.min(Math.max(pickerState.quantity + Number(qtyButton.dataset.pickerQty), 1), 99);
        return renderPicker();
      }
    });
    document.getElementById("pickerAdd").addEventListener("click", () => {
      const product = menu[pickerState.productId];
      if (product.sizes.length && !pickerState.size) return;
      addToCart(pickerState.productId, {
        size: pickerState.size,
        addons: product.addons.filter((addon) => pickerState.addons.has(addon.id)),
        quantity: pickerState.quantity,
      });
      closePicker();
    });
    picker.addEventListener("keydown", (event) => {
      if (event.key === "Escape") return closePicker();
      const sizeButton = event.target.closest("[data-size]");
      if (sizeButton && ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"].includes(event.key)) {
        event.preventDefault();
        const buttons = [...picker.querySelectorAll("[data-size]")];
        const step = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1 : -1;
        const next = buttons[(buttons.indexOf(sizeButton) + step + buttons.length) % buttons.length];
        next.focus();
        next.click();
        return;
      }
      if (/^[1-9]$/.test(event.key) && !event.target.matches("input, textarea")) {
        const buttons = [...picker.querySelectorAll("[data-size]")];
        const button = buttons[Number(event.key) - 1];
        if (button) { button.click(); button.focus(); }
        return;
      }
      if (event.key === "Tab") {
        const focusable = [...picker.querySelectorAll("button:not([disabled]):not([tabindex='-1'])")].filter((node) => node.offsetParent);
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    });
    // Swipe the sheet down to close it on phones.
    const panel = picker.querySelector(".pos-picker-panel");
    let dragStart = null;
    panel.addEventListener("touchstart", (event) => {
      if (panel.scrollTop > 0 || !event.target.closest(".pos-picker-grip, .pos-picker-head")) return;
      dragStart = event.touches[0].clientY;
    }, {passive: true});
    panel.addEventListener("touchmove", (event) => {
      if (dragStart === null) return;
      const distance = Math.max(event.touches[0].clientY - dragStart, 0);
      panel.style.transform = `translateY(${distance}px)`;
    }, {passive: true});
    panel.addEventListener("touchend", (event) => {
      if (dragStart === null) return;
      const distance = event.changedTouches[0].clientY - dragStart;
      dragStart = null;
      if (distance > 90) closePicker(); else panel.style.transform = "";
    });
  }

  document.querySelectorAll(".product-tile").forEach((tile) => {
    const productId = tile.dataset.product;
    const quickAdd = () => {
      const product = menu[productId];
      addToCart(productId, {size: defaultSize(product)});
    };
    tile.addEventListener("click", (event) => {
      if (event.target.closest(".add-product")) return quickAdd();
      if (tile.dataset.picker) openPicker(productId, tile); else quickAdd();
    });
    tile.addEventListener("keydown", (event) => {
      if (event.target !== tile || (event.key !== "Enter" && event.key !== " ")) return;
      event.preventDefault();
      tile.click();
    });
  });
  const press = (selector, isActive) => document.querySelectorAll(selector).forEach((chip) => {
    chip.classList.toggle("active", isActive(chip));
    chip.setAttribute("aria-pressed", String(isActive(chip)));
  });
  function chooseCategory(category) {
    activeCategory = category;
    press(".category-pill", (pill) => pill.dataset.category === category);
  }
  // A main category shows only its own categories and items.
  function chooseMain(main) {
    activeMain = main;
    press(".main-cat", (chip) => chip.dataset.main === main);
    document.querySelectorAll(".category-pill[data-main]").forEach((pill) => {
      pill.hidden = main !== "all" && pill.dataset.main !== main;
    });
    document.querySelector(".category-pill[data-category=all]").textContent = main === "all" ? "All items" : `All ${main}`;
    document.querySelector(".category-pills").scrollLeft = 0;
    chooseCategory("all");
  }
  document.querySelectorAll(".category-pill").forEach((button) => button.addEventListener("click", () => {
    chooseCategory(button.dataset.category);
    filterProducts();
  }));
  document.querySelectorAll(".main-cat").forEach((button) => button.addEventListener("click", () => {
    chooseMain(button.dataset.main);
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
      chooseMain("all");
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
    const target = addTarget();
    if (!target && orderType === "dine_in" && !tableSelect.value) {
      messageNode.textContent = "Not sent: choose a table first.";
      showTableError(true);
      return;
    }
    if (target && (selectedReward || Number(loyaltyPointsNode?.value) > 0)) {
      messageNode.textContent = "Not sent: a reward or points cannot be used while adding to an open order. Choose a free table to change them.";
      return;
    }
    submittingOrder = true;
    messageNode.textContent = "";
    messageNode.textContent = target ? "Adding the items and sending them to the kitchen…" : "Saving order and sending it to the kitchen…";
    render();
    try {
      const amounts = totals();
      const items = [...cart.values()].map(({productId, variantId, quantity, addons}) => ({
        product_id: productId,
        variant_id: variantId,
        quantity,
        addon_ids: addons.map((addon) => addon.id),
      }));
      if (target) {
        const added = await fetch(target.url, {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
          body: JSON.stringify({items, notes: orderNotesNode.value}),
        });
        const addedResult = await readReply(added, "The items could not be added.");
        window.location.assign(addedResult.order_url);
        return;
      }
      const response = await fetch(config.createOrderUrl, {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
        body: JSON.stringify({
          items: [...cart.values()].map(({productId, variantId, quantity, addons}) => ({
            product_id: productId,
            variant_id: variantId,
            quantity,
            addon_ids: addons.map((addon) => addon.id),
          })),
          order_type: orderType,
          table_id: orderType === "dine_in" ? tableSelect.value : null,
          customer_id: customerNode.value || null,
          discount: amounts.discount.toFixed(2),
          loyalty_points_to_redeem: amounts.loyaltyPointsRedeemed,
          stamp_reward: selectedReward && amounts.rewardDiscount > 0 ? {reward_id: selectedReward.id, product_id: selectedReward.productId, claim_id: selectedReward.claimId || null} : null,
          notes: orderNotesNode.value,
        }),
      });
      const result = await readReply(response, "Order could not be saved.");
      window.location.assign(result.order_url);
    } catch (error) {
      submittingOrder = false;
      messageNode.textContent = error instanceof TypeError
        ? "No connection. Check the internet, then look in Orders & Billing before sending again."
        : `Not sent: ${error.message}`;
      render();
    }
  });
  document.querySelectorAll(".order-type").forEach((button) => button.addEventListener("click", () => {
    orderType = button.dataset.type;
    document.querySelectorAll(".order-type").forEach((type) => type.classList.toggle("active", type === button));
    tableSelect.classList.toggle("d-none", orderType !== "dine_in");
    showTableError(false);
    render();
  }));
  document.querySelectorAll(".order-type").forEach((button) => {
    button.classList.toggle("active", button.dataset.type === orderType);
  });
  tableSelect.classList.toggle("d-none", orderType !== "dine_in");
  discountNode.addEventListener("input", render);
  loyaltyPointsNode?.addEventListener("input", render);
  loyaltyPointsNode?.addEventListener("blur", render);
  loyaltyMaxButton?.addEventListener("click", () => {
    loyaltyPointsNode.value = totals().maximumRedeemable;
    render();
  });
  orderNotesNode.addEventListener("input", render);

  // ----- customer lookup, quick registration and loyalty card -----
  function customerMeta(customer) {
    const pin = loyaltyRules.portalPin ? (customer.has_pin ? "PIN set" : "no portal PIN") : "";
    return [customer.mobile, customer.tier, pin].filter(Boolean).join(" · ");
  }

  function selectCustomer(customer) {
    selectedCustomer = customer;
    const ready = customer && loyaltyRules.stampsEnabled ? (customer.rewards || []).filter((reward) => reward.unlocked) : [];
    if (ready.length && messageNode) messageNode.textContent = `${customer.name} has a reward ready: ${ready.map((reward) => reward.name).join(", ")}.`;
    selectedReward = null;
    customerNode.value = customer ? customer.id : "";
    if (loyaltyPointsNode) loyaltyPointsNode.value = 0;
    if (customerSearchBox) customerSearchBox.hidden = Boolean(customer);
    if (customerResultsNode) customerResultsNode.hidden = true;
    if (customerNewForm) customerNewForm.hidden = true;
    if (customerSearchNode) customerSearchNode.value = "";
    const pinForm = document.getElementById("customerPinForm");
    if (pinForm) pinForm.hidden = true;
    render();
  }

  function renderCustomerCard() {
    if (!customerCardNode) return;
    customerCardNode.hidden = !selectedCustomer;
    if (!selectedCustomer) return;
    const c = selectedCustomer;
    document.getElementById("customerCardName").textContent = c.name;
    document.getElementById("customerCardMeta").textContent = customerMeta(c);
    const pinToggle = document.getElementById("customerPinToggle");
    if (pinToggle) pinToggle.textContent = c.has_pin ? "Reset PIN" : "Set PIN";
    document.getElementById("customerPoints").textContent = c.points;
    document.getElementById("customerPointsValue").textContent = loyaltyRules.enabled ? ` = ${money(c.points_value)}` : " (programme off)";
    const stampsWrap = document.getElementById("customerStampsWrap");
    stampsWrap.hidden = !loyaltyRules.stampsEnabled;
    document.getElementById("customerStamps").textContent = c.stamps;
    const next = (c.rewards || []).find((reward) => !reward.enough_stamps);
    document.getElementById("customerStampsHint").textContent = next ? ` · ${next.stamps_required - c.stamps} to ${next.name}` : "";
    const rewardsNode = document.getElementById("customerRewards");
    const unlocked = (c.rewards || []).filter((reward) => reward.unlocked);
    const alertHtml = unlocked.length && !selectedReward
      ? `<div class="pos-reward-alert" role="status"><i class="fa-solid fa-bell"></i><span><strong>Reward ready!</strong> Tell ${escapeHtml(c.name)}: ${unlocked.map((reward) => escapeHtml(reward.name)).join(", ")} can be claimed on this order.</span></div>`
      : "";
    const onHold = (c.rewards || []).filter((reward) => reward.enough_stamps && !reward.unlocked);
    const holdHtml = onHold.map((reward) => `<div class="pos-reward-alert pos-reward-alert-hold" role="status"><i class="fa-solid fa-triangle-exclamation"></i><span><strong>${escapeHtml(c.name)} has enough stamps for ${escapeHtml(reward.name)}</strong>, but it can't be claimed: none of its free items are on the menu. An admin must open Loyalty → Rewards → ${escapeHtml(reward.name)} and tick a product that is on sale.</span></div>`).join("");
    rewardsNode.innerHTML = alertHtml + holdHtml + unlocked.map((reward) => {
      const eligible = [...new Set([...cart.values()].map((item) => item.productId))].filter((id) => reward.product_ids.includes(Number(id)));
      const applied = selectedReward && selectedReward.id === reward.id;
      if (applied) {
        return `<div class="pos-reward applied"><span><i class="fa-solid fa-gift"></i> ${escapeHtml(reward.name)}: free ${escapeHtml(selectedReward.productName)}</span><button type="button" class="text-button" data-reward-remove>Remove</button></div>`;
      }
      if (!eligible.length) {
        const items = (reward.item_names || []).join(" or ");
        return `<div class="pos-reward"><span><i class="fa-solid fa-gift"></i> ${escapeHtml(reward.name)} ready</span><small>Add ${items ? escapeHtml(items) : "a qualifying item"} to the order, then tap Use</small></div>`;
      }
      const options = eligible.map((id) => `<option value="${id}">${escapeHtml(productPrices.get(id)?.name || "Item")} (${money(rewardValueFor(id))})</option>`).join("");
      return `<div class="pos-reward"><span><i class="fa-solid fa-gift"></i> ${escapeHtml(reward.name)}</span><span class="pos-reward-apply">${eligible.length > 1 ? `<select class="form-select form-select-sm" data-reward-product="${reward.id}" aria-label="Free item">${options}</select>` : `<input type="hidden" data-reward-product="${reward.id}" value="${eligible[0]}">`}<button type="button" class="btn btn-sm btn-coffee" data-reward-apply="${reward.id}" ${selectedReward ? "disabled" : ""}>Use${eligible.length === 1 ? ` on ${escapeHtml(productPrices.get(eligible[0])?.name || "item")}` : ""}</button></span></div>`;
    }).join("");
  }

  if (customerCardNode) {
    customerCardNode.addEventListener("click", (event) => {
      if (event.target.closest("#customerClear")) {
        selectCustomer(null);
        customerSearchNode.focus();
        return;
      }
      if (event.target.closest("#customerPinToggle")) {
        const pinForm = document.getElementById("customerPinForm");
        pinForm.hidden = !pinForm.hidden;
        document.getElementById("customerPinError").textContent = "";
        document.getElementById("customerPinInput").value = "";
        if (!pinForm.hidden) document.getElementById("customerPinInput").focus();
        return;
      }
      if (event.target.closest("#customerPinCancel")) {
        document.getElementById("customerPinForm").hidden = true;
        return;
      }
      if (event.target.closest("[data-reward-remove]")) {
        selectedReward = null;
        render();
        return;
      }
      const apply = event.target.closest("[data-reward-apply]");
      if (apply) {
        const reward = selectedCustomer.rewards.find((item) => item.id === Number(apply.dataset.rewardApply));
        const productId = customerCardNode.querySelector(`[data-reward-product="${reward.id}"]`).value;
        selectedReward = {id: reward.id, name: reward.name, productId, productName: productPrices.get(productId)?.name || "item", value: rewardValueFor(productId)};
        render();
      }
    });
  }

  const customerPinForm = document.getElementById("customerPinForm");
  if (customerPinForm) {
    customerPinForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!selectedCustomer) return;
      const errorNode = document.getElementById("customerPinError");
      const button = customerPinForm.querySelector("button[type=submit]");
      button.disabled = true;
      errorNode.textContent = "";
      try {
        const response = await fetch(config.customerPinUrl.replace("/0/", `/${selectedCustomer.id}/`), {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
          body: JSON.stringify({pin: document.getElementById("customerPinInput").value}),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || "Could not save the PIN.");
        selectedCustomer = {...selectedCustomer, ...data.customer};
        customerPinForm.hidden = true;
        messageNode.textContent = `Portal PIN saved for ${selectedCustomer.name}.`;
        render();
      } catch (error) {
        errorNode.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  }

  let searchTimer = null;
  let searchSequence = 0;
  async function searchCustomers() {
    const query = customerSearchNode.value.trim();
    const sequence = ++searchSequence;
    if (query.length < 2) {
      customerResultsNode.hidden = true;
      return;
    }
    customerResultsNode.hidden = false;
    customerResultsNode.innerHTML = '<div class="pos-customer-note">Searching…</div>';
    try {
      const response = await fetch(`${config.customerSearchUrl}?q=${encodeURIComponent(query)}`, {headers: {Accept: "application/json"}});
      const data = await response.json();
      if (sequence !== searchSequence) return;
      const digits = query.replace(/\D/g, "");
      const results = data.results || [];
      customerResultsNode.innerHTML = results.map((customer, index) => `<button type="button" class="pos-customer-result" role="option" data-index="${index}"><strong>${escapeHtml(customer.name)}</strong><small>${escapeHtml(customer.mobile || "")} · ${customer.points} pts${loyaltyRules.stampsEnabled ? ` · ${customer.stamps} stamps` : ""}</small></button>`).join("")
        + (results.length ? "" : '<div class="pos-customer-note">No customer found.</div>')
        + `<button type="button" class="pos-customer-result pos-customer-register" data-register="1"><i class="fa-solid fa-user-plus"></i> Register ${digits.length >= 10 ? escapeHtml(digits) : "a new customer"}</button>`;
      customerResultsNode.querySelectorAll("[data-index]").forEach((button) => button.addEventListener("click", () => selectCustomer(results[Number(button.dataset.index)])));
      customerResultsNode.querySelector("[data-register]").addEventListener("click", () => openRegister(query));
    } catch (error) {
      customerResultsNode.innerHTML = '<div class="pos-customer-note text-danger">Search failed. Check the connection.</div>';
    }
  }

  function openRegister(query = "") {
    const digits = query.replace(/\D/g, "");
    customerNewForm.hidden = false;
    customerResultsNode.hidden = true;
    document.getElementById("newCustomerMobile").value = digits.length >= 7 ? digits : "";
    document.getElementById("newCustomerName").value = digits.length >= 7 ? "" : query;
    document.getElementById("customerNewError").textContent = "";
    const newPin = document.getElementById("newCustomerPin");
    if (newPin) newPin.value = "";
    (digits.length >= 7 ? document.getElementById("newCustomerName") : document.getElementById("newCustomerMobile")).focus();
  }

  if (customerSearchNode) {
    customerSearchNode.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(searchCustomers, 250);
    });
    customerSearchNode.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        const first = customerResultsNode.querySelector("[data-index]");
        if (first) first.click();
      }
      if (event.key === "Escape") customerResultsNode.hidden = true;
    });
    document.getElementById("customerAddToggle").addEventListener("click", () => openRegister(customerSearchNode.value.trim()));
    document.getElementById("customerNewCancel").addEventListener("click", () => {
      customerNewForm.hidden = true;
    });
    customerNewForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorNode = document.getElementById("customerNewError");
      const button = customerNewForm.querySelector("button[type=submit]");
      button.disabled = true;
      errorNode.textContent = "";
      try {
        const response = await fetch(config.customerRegisterUrl, {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
          body: JSON.stringify({
            name: document.getElementById("newCustomerName").value,
            mobile: document.getElementById("newCustomerMobile").value,
            pin: document.getElementById("newCustomerPin")?.value || "",
          }),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || "Could not register the customer.");
        selectCustomer(data.customer);
        messageNode.textContent = `${data.customer.name} registered and selected.`;
      } catch (error) {
        errorNode.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  }
  tableSelect.addEventListener("change", () => {
    if (tableSelect.value) showTableError(false);
    render();
  });

  function showTableError(show) {
    if (!show && !tableError.hidden) messageNode.textContent = "";
    tableError.hidden = !show;
    tableSelect.classList.toggle("is-invalid", show);
    if (!show) return;
    tableSelect.scrollIntoView({block: "center", behavior: "smooth"});
    tableSelect.focus({preventScroll: true});
  }

  // An expired login or a refused request answers with a web page, not JSON.
  async function readReply(response, fallback) {
    const data = await response.json().catch(() => null);
    if (response.ok && data) return data;
    if (data?.error) throw new Error(data.error);
    if (response.redirected || response.status === 403) throw new Error("your sign-in has ended. Refresh the page and sign in again.");
    throw new Error(fallback);
  }

  function csrfToken() {
    // Prefer the token rendered into the page; fall back to the cookie.
    const field = document.querySelector("input[name=csrfmiddlewaretoken]");
    return (field && field.value) || getCookie("csrftoken");
  }

  function getCookie(name) {
    const cookie = document.cookie.split("; ").find((row) => row.startsWith(`${name}=`));
    return cookie ? decodeURIComponent(cookie.split("=")[1]) : "";
  }

  // Phone layout: the order is a bottom sheet opened from the cart bar.
  const sheetQuery = window.matchMedia("(max-width: 850px)");
  const sheetBackdrop = document.getElementById("posSheetBackdrop");
  const openCartButton = document.getElementById("posOpenCart");
  const closeCartButton = document.getElementById("posCloseCart");
  function setSheet(open) {
    if (!sheetQuery.matches) {
      if (open) cartPanel.scrollIntoView({behavior: "smooth", block: "start"});
      return;
    }
    cartPanel.classList.toggle("sheet-open", open);
    sheetBackdrop.hidden = false;
    sheetBackdrop.classList.toggle("show", open);
    document.body.classList.toggle("sheet-locked", open);
    openCartButton.setAttribute("aria-expanded", String(open));
    if (!open) window.setTimeout(() => { if (!cartPanel.classList.contains("sheet-open")) sheetBackdrop.hidden = true; }, 300);
  }
  openCartButton.addEventListener("click", () => setSheet(true));
  closeCartButton.addEventListener("click", () => setSheet(false));
  sheetBackdrop.addEventListener("click", () => setSheet(false));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && cartPanel.classList.contains("sheet-open")) setSheet(false);
  });
  sheetQuery.addEventListener("change", () => setSheet(false));
  // Drag the sheet down from its top to close it.
  let dragStartY = null;
  cartPanel.addEventListener("touchstart", (event) => {
    dragStartY = cartPanel.scrollTop <= 0 ? event.touches[0].clientY : null;
  }, {passive: true});
  cartPanel.addEventListener("touchmove", (event) => {
    if (dragStartY === null) return;
    const distance = event.touches[0].clientY - dragStartY;
    if (distance > 0) cartPanel.style.transform = `translateY(${distance}px)`;
  }, {passive: true});
  cartPanel.addEventListener("touchend", (event) => {
    if (dragStartY === null) return;
    const distance = event.changedTouches[0].clientY - dragStartY;
    cartPanel.style.transform = "";
    dragStartY = null;
    if (distance > 90) setSheet(false);
  });

  render();
  if ("IntersectionObserver" in window) {
    const cartVisibility = new IntersectionObserver(([entry]) => {
      mobileCartBar.classList.toggle("cart-visible", entry.isIntersecting);
    });
    cartVisibility.observe(cartPanel);
  }

  // ----- "Serve at POS" from a customer's reward claim -----
  const claimNode = document.getElementById("posClaim");
  const claim = claimNode ? JSON.parse(claimNode.textContent) : null;
  if (claim) {
    const say = (text, good = false) => {
      if (!messageNode) return;
      messageNode.textContent = text;
      messageNode.classList.toggle("is-good", good);
      if (good) {
        // Any later message (an error, for example) goes back to the normal style.
        const watcher = new MutationObserver(() => {
          if (messageNode.textContent !== text) { messageNode.classList.remove("is-good"); watcher.disconnect(); }
        });
        watcher.observe(messageNode, {childList: true, characterData: true, subtree: true});
      }
    };
    if (claim.status !== "pending") {
      say(`Claim ${claim.code} from ${claim.customer.name} was already ${claim.status_label.toLowerCase()}.`);
    } else {
      selectCustomer(claim.customer);
      const productId = String(claim.product_id);
      const product = menu[productId];
      const reward = (claim.customer.rewards || []).find((item) => item.id === claim.reward_id && item.unlocked);
      if (!product) {
        say(`${claim.product} is not on the POS menu right now (sold out or hidden). Offer another item from the reward, or decline the claim.`);
      } else if (!reward) {
        say(`${claim.customer.name} no longer has enough stamps for ${claim.reward}. Decline the claim with a reason.`);
      } else {
        addToCart(productId, {size: defaultSize(product)});
        selectedReward = {id: reward.id, name: reward.name, productId, productName: claim.product, value: rewardValueFor(productId), claimId: claim.id};
        render();
        say(`🎁 Claim ${claim.code}: free ${claim.product} for ${claim.customer.name} is on this order${claim.note ? ` (${claim.note})` : ""}. Add anything else, then send it to the kitchen.`, true);
        if (typeof setSheet === "function") setSheet(true);
      }
    }
    if (window.history.replaceState) window.history.replaceState(null, "", window.location.pathname);
  }
})();
