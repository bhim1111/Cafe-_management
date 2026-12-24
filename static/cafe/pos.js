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
  const messageNode = document.getElementById("checkoutMessage");
  const mobileCartCount = document.getElementById("mobileCartCount");
  const mobileCartCountLabel = document.getElementById("mobileCartCountLabel");
  const mobileCartTotal = document.getElementById("mobileCartTotal");
  const cartCountLabel = document.getElementById("cartCountLabel");
  const mobileCartBar = document.getElementById("posMobileCartBar");
  const cartPanel = document.getElementById("cartPanel");
  let submittingOrder = false;

  const loyaltyRules = config.loyalty || {};
  const productPrices = new Map(
    [...document.querySelectorAll(".product-tile")].map((tile) => [tile.dataset.product, {name: tile.dataset.name, price: Number(tile.dataset.price)}]),
  );
  let selectedCustomer = null;
  let selectedReward = null;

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
    const discount = Math.min(Math.max(Number(discountNode.value) || 0, 0), subtotal);
    if (selectedReward && !cartHasProduct(selectedReward.productId)) selectedReward = null;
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
      cartNode.innerHTML = entries.map((item) => `<div class="cart-row" data-id="${item.id}"><div><div class="cart-product-name">${escapeHtml(item.name)}</div>${item.addons.length ? `<div class="cart-addons">${item.addons.map((addon) => escapeHtml(addon.name)).join(" · ")}</div>` : ""}<div class="cart-product-price">${money(item.price)} each</div><div class="quantity-control mt-2"><button type="button" data-action="minus" aria-label="Decrease quantity">−</button><span>${item.quantity}</span><button type="button" data-action="plus" aria-label="Increase quantity">+</button></div></div><strong class="cart-row-total">${money(item.price * item.quantity)}</strong></div>`).join("");
    }
    const amounts = totals();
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
    mobileCartBar.classList.remove("bump");
    void mobileCartBar.offsetWidth;
    mobileCartBar.classList.add("bump");
    if (navigator.vibrate && window.matchMedia("(pointer: coarse)").matches) navigator.vibrate(8);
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
          stamp_reward: selectedReward && amounts.rewardDiscount > 0 ? {reward_id: selectedReward.id, product_id: selectedReward.productId} : null,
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
      const options = eligible.map((id) => `<option value="${id}">${escapeHtml(productPrices.get(id)?.name || "Item")} (${money(productPrices.get(id)?.price || 0)})</option>`).join("");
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
        selectedReward = {id: reward.id, name: reward.name, productId, productName: productPrices.get(productId)?.name || "item", value: productPrices.get(productId)?.price || 0};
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
})();
