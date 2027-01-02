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
  const form = document.getElementById("loginForm");
  const submitButton = document.getElementById("loginSubmit");
  if (!form || !submitButton) return;

  const password = form.querySelector('input[name="password"]');
  const toggle = form.querySelector("[data-password-toggle]");
  if (password && toggle) {
    toggle.addEventListener("click", () => {
      const show = password.type === "password";
      password.type = show ? "text" : "password";
      toggle.setAttribute("aria-pressed", String(show));
      toggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
      const icon = toggle.querySelector("i");
      if (icon) icon.className = show ? "fa-regular fa-eye-slash" : "fa-regular fa-eye";
      password.focus();
    });
  }

  const capsWarning = form.querySelector("[data-caps-warning]");
  if (password && capsWarning) {
    const checkCaps = (event) => {
      if (typeof event.getModifierState === "function") {
        capsWarning.hidden = !event.getModifierState("CapsLock");
      }
    };
    password.addEventListener("keydown", checkCaps);
    password.addEventListener("keyup", checkCaps);
    password.addEventListener("blur", () => { capsWarning.hidden = true; });
  }

  let submitted = false;
  form.addEventListener("submit", (event) => {
    const empty = [...form.querySelectorAll("input[required]")].find((input) => !input.value.trim());
    if (empty) {
      event.preventDefault();
      empty.setAttribute("aria-invalid", "true");
      empty.focus();
      return;
    }
    if (submitted) {
      event.preventDefault();
      return;
    }

    submitted = true;
    submitButton.disabled = true;
    submitButton.classList.add("is-loading");
    const label = submitButton.querySelector("[data-submit-label]");
    if (label) label.textContent = "Signing in…";
    else submitButton.textContent = "Signing in…";
  });
  form.addEventListener("input", (event) => {
    if (event.target.value.trim()) event.target.removeAttribute("aria-invalid");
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
  const menuSearch = document.getElementById("guestMenuSearch");
  const searchClear = document.getElementById("guestMenuSearchClear");
  const searchStatus = document.getElementById("guestMenuSearchStatus");
  const searchEmpty = document.getElementById("guestSearchEmpty");

  if (menuSearch && searchClear && searchStatus && searchEmpty) {
    const categories = [...form.querySelectorAll(".guest-category")];
    menuSearch.addEventListener("input", () => {
      const terms = menuSearch.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
      let visibleProductCount = 0;

      categories.forEach((category) => {
        let visibleInCategory = 0;
        category.querySelectorAll(".guest-product").forEach((card) => {
          const searchableText = [...card.querySelectorAll(
            ".guest-product-category, .guest-product-copy h3, .guest-product-copy p, .guest-addons label"
          )]
            .map((element) => element.textContent)
            .join(" ")
            .toLocaleLowerCase();
          const matches = terms.every((term) => searchableText.includes(term));
          card.hidden = !matches;
          if (matches) {
            visibleInCategory += 1;
            visibleProductCount += 1;
          }
        });
        category.hidden = visibleInCategory === 0;
      });

      const query = terms.length > 0;
      searchClear.hidden = !query;
      searchStatus.textContent = query
        ? `${visibleProductCount} ${visibleProductCount === 1 ? "item" : "items"} found`
        : "";
      searchStatus.hidden = !query;
      searchEmpty.hidden = visibleProductCount > 0;
    });

    searchClear.addEventListener("click", () => {
      menuSearch.value = "";
      menuSearch.dispatchEvent(new Event("input", {bubbles: true}));
      menuSearch.focus();
    });
  }

  // Each card has one quantity control, or one per size.
  function setQuantity(control, nextValue) {
    const quantity = control.querySelector(".guest-quantity");
    quantity.value = String(Math.max(0, Math.min(99, Number.parseInt(nextValue, 10) || 0)));
    control.closest(".guest-size-row")?.classList.toggle("is-picked", Number(quantity.value) > 0);
  }

  function controlsOf(card) {
    return [...card.querySelectorAll(".guest-quantity-control")];
  }

  function getCart() {
    return cards.flatMap((card) => {
      const addonIds = [...card.querySelectorAll(".guest-addon:checked")].map((addon) => addon.value);
      return controlsOf(card).flatMap((control) => {
        const quantity = Number.parseInt(control.querySelector(".guest-quantity").value, 10) || 0;
        if (quantity < 1) return [];
        const line = {product_id: card.dataset.productId, quantity, addon_ids: addonIds};
        if (control.dataset.variantId) line.variant_id = control.dataset.variantId;
        return [line];
      });
    });
  }

  function updateSummary() {
    let subtotal = 0;
    let itemCount = 0;
    cards.forEach((card) => {
      const addons = [...card.querySelectorAll(".guest-addon:checked")]
        .reduce((sum, addon) => sum + Number(addon.dataset.price), 0);
      controlsOf(card).forEach((control) => {
        const quantity = Number.parseInt(control.querySelector(".guest-quantity").value, 10) || 0;
        subtotal += (Number(control.dataset.price || card.dataset.price) + addons) * quantity;
        itemCount += quantity;
      });
    });
    const total = subtotal * (1 + taxRate / 100);
    countDisplay.textContent = String(itemCount);
    totalDisplay.textContent = `${currency} ${total.toFixed(2)}`;
    submitButton.disabled = itemCount === 0;
    form.querySelector(".guest-cart").classList.toggle("is-empty", itemCount === 0);
  }

  cards.forEach((card) => {
    controlsOf(card).forEach((control) => {
      const quantity = control.querySelector(".guest-quantity");
      control.querySelectorAll(".guest-quantity-step").forEach((button) => {
        button.addEventListener("click", () => {
          setQuantity(control, Number(quantity.value) + Number(button.dataset.step));
          updateSummary();
        });
      });
      quantity.addEventListener("input", (event) => {
        setQuantity(control, event.target.value);
        updateSummary();
      });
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
      const controls = controlsOf(card);
      const control = controls.find((candidate) => candidate.dataset.variantId === String(item.variant_id || "")) || (!item.variant_id && controls.length === 1 ? controls[0] : null);
      if (!control) return;
      setQuantity(control, item.quantity);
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

(() => {
  // Collect-payment form: find or register the customer at payment time, so the
  // bill earns them loyalty points. The chosen customer goes into the hidden
  // customer_id select, which the credit checks below also read.
  document.querySelectorAll("[data-payment-form] [data-payment-customer]").forEach((box) => {
    const form = box.closest("form");
    const select = box.querySelector("[data-customer-select]");
    const card = box.querySelector("[data-customer-card]");
    const picker = box.querySelector("[data-customer-picker]");
    const search = box.querySelector("[data-customer-search]");
    const results = box.querySelector("[data-customer-results]");
    const newBox = box.querySelector("[data-customer-new]");
    const newName = box.querySelector("[data-new-name]");
    const newMobile = box.querySelector("[data-new-mobile]");
    const newError = box.querySelector("[data-new-error]");
    const newSave = box.querySelector("[data-new-save]");
    if (!form || !select || !search) return;
    const csrf = () => form.querySelector('[name="csrfmiddlewaretoken"]')?.value || "";
    let timer = null;
    let lastQuery = "";

    function choose(customer) {
      let option = select.querySelector(`option[value="${Number(customer.id)}"]`);
      if (!option) {
        option = document.createElement("option");
        option.value = String(customer.id);
        select.appendChild(option);
      }
      option.textContent = customer.name;
      option.dataset.name = customer.name;
      if ("credit_enabled" in customer) {
        option.dataset.allows = customer.credit_enabled ? "1" : "";
        option.dataset.balance = customer.credit_balance;
        option.dataset.limit = String(Number(customer.credit_balance || 0) + Number(customer.credit_available || 0));
      }
      select.value = option.value;
      card.querySelector("[data-customer-name]").textContent = customer.name;
      const meta = [customer.mobile, `${customer.points ?? 0} points`].filter(Boolean).join(" · ");
      card.querySelector("[data-customer-meta]").textContent = meta;
      card.hidden = false;
      picker.hidden = true;
      results.hidden = true;
      newBox.hidden = true;
      select.dispatchEvent(new Event("change", {bubbles: true}));
    }

    function clearChoice() {
      select.value = "";
      card.hidden = true;
      picker.hidden = false;
      search.value = "";
      select.dispatchEvent(new Event("change", {bubbles: true}));
      search.focus();
    }

    function showResults(list, query) {
      results.replaceChildren();
      list.forEach((customer) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "pos-customer-result";
        button.setAttribute("role", "option");
        const name = document.createElement("strong");
        name.textContent = customer.name;
        const meta = document.createElement("small");
        meta.textContent = [customer.mobile, `${customer.points} points`].filter(Boolean).join(" · ");
        button.append(name, meta);
        button.addEventListener("click", () => choose(customer));
        results.appendChild(button);
      });
      if (!list.length) {
        const note = document.createElement("div");
        note.className = "pos-customer-note";
        note.textContent = "No customer found.";
        results.appendChild(note);
      }
      const register = document.createElement("button");
      register.type = "button";
      register.className = "pos-customer-result pos-customer-register";
      register.textContent = "+ Register a new customer";
      register.addEventListener("click", () => openNew(query));
      results.appendChild(register);
      results.hidden = false;
    }

    async function runSearch() {
      const query = search.value.trim();
      lastQuery = query;
      if (query.length < 2) { results.hidden = true; return; }
      try {
        const response = await fetch(`${box.dataset.searchUrl}?q=${encodeURIComponent(query)}`, {
          headers: {"X-Requested-With": "fetch"}, credentials: "same-origin",
        });
        const data = await response.json();
        if (query === lastQuery) showResults(data.results || [], query);
      } catch (error) {
        results.hidden = true;
      }
    }

    function openNew(query = "") {
      results.hidden = true;
      newBox.hidden = false;
      newError.textContent = "";
      const digits = query.replace(/\D/g, "");
      if (digits.length >= 7) { newMobile.value = digits; newName.value = ""; newName.focus(); }
      else { newName.value = query; newMobile.value = ""; (query ? newMobile : newName).focus(); }
    }

    async function register() {
      newError.textContent = "";
      newSave.disabled = true;
      try {
        const response = await fetch(box.dataset.registerUrl, {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRFToken": csrf(), "X-Requested-With": "fetch"},
          credentials: "same-origin",
          body: JSON.stringify({name: newName.value.trim(), mobile: newMobile.value.trim()}),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || "The customer could not be registered.");
        choose(data.customer);
      } catch (error) {
        newError.textContent = error.message;
      } finally {
        newSave.disabled = false;
      }
    }

    search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(runSearch, 250); });
    // Enter inside these boxes must not submit the payment.
    [search, newName, newMobile].forEach((input) => input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      if (input === search) { clearTimeout(timer); runSearch(); } else { register(); }
    }));
    box.querySelector("[data-customer-add]")?.addEventListener("click", () => openNew(search.value.trim()));
    box.querySelector("[data-new-cancel]")?.addEventListener("click", () => { newBox.hidden = true; search.focus(); });
    newSave.addEventListener("click", register);
    box.querySelector("[data-customer-change]")?.addEventListener("click", clearChoice);
    document.addEventListener("click", (event) => { if (!box.contains(event.target)) results.hidden = true; });
  });
})();

(() => {
  // Collect-payment form: works with method radio buttons or a <select>.
  document.querySelectorAll("[data-payment-form]").forEach((form) => {
    const methodField = form.elements.namedItem("payment_method");
    const amount = form.querySelector('[name="amount_received"]');
    if (!methodField || !amount) return;

    const customer = form.querySelector('[name="customer_id"]');
    const creditCustomer = form.querySelector(".payment-credit-customer");
    const partialCredit = form.querySelector('[name="allow_partial_credit"]');
    const partialCreditLabel = partialCredit?.closest(".partial-credit-toggle");
    const paymentOptions = form.querySelector("[data-payment-more-options]");
    const amountField = amount.closest(".payment-amount-field");
    const amountLabel = form.querySelector("[data-payment-amount-label]");
    const changePreview = form.querySelector("[data-change-preview]");
    const quickCash = form.querySelector("[data-quick-cash]");
    const total = Number(form.dataset.total);
    const currency = form.dataset.currency ? `${form.dataset.currency} ` : "";

    const method = () => methodField.value;

    // ----- Split bill: one row per person, each with an amount and how they pay.
    const splitBox = form.querySelector("[data-split-bill]");
    const splitRows = form.querySelector("[data-split-rows]");
    const splitTemplate = form.querySelector("[data-split-template]");
    const splitLeft = form.querySelector("[data-split-left]");
    const isSplit = () => method() === "split";
    const cents = (value) => Math.round(Number(value || 0) * 100);
    const rows = () => Array.from(splitRows?.querySelectorAll(".split-row") || []);

    function splitNumbers() {
      rows().forEach((row, index) => {
        row.querySelector(".split-person").textContent = `Person ${index + 1}`;
        row.querySelector("[data-split-remove]").hidden = rows().length <= 2;
      });
    }

    function addSplitRow(methodValue) {
      if (!splitTemplate) return null;
      const row = splitTemplate.content.firstElementChild.cloneNode(true);
      const select = row.querySelector("select");
      if (methodValue && select.querySelector(`option[value="${methodValue}"]`)) select.value = methodValue;
      splitRows.appendChild(row);
      splitNumbers();
      return row;
    }

    function splitEqually() {
      const list = rows();
      if (!list.length) return;
      const share = Math.floor(cents(total) / list.length);
      let left = cents(total);
      list.forEach((row, index) => {
        const value = index === list.length - 1 ? left : share;
        left -= value;
        row.querySelector('[name="split_amount"]').value = (value / 100).toFixed(2);
      });
    }

    function splitCredit() {
      if (!isSplit()) return 0;
      return rows().reduce((sum, row) => (
        row.querySelector("select").value === "credit" ? sum + cents(row.querySelector("input").value) : sum
      ), 0) / 100;
    }

    function updateSplitLeft() {
      if (!splitLeft) return true;
      const paid = rows().reduce((sum, row) => sum + cents(row.querySelector("input").value), 0);
      const left = cents(total) - paid;
      if (left === 0) {
        splitLeft.className = "split-left is-ok";
        splitLeft.innerHTML = '<i class="fa-solid fa-circle-check"></i><span>The whole bill is covered.</span>';
      } else if (left > 0) {
        splitLeft.className = "split-left is-problem";
        splitLeft.innerHTML = `<i class="fa-solid fa-circle-info"></i><span><strong>${fmt(left / 100)}</strong> still to pay.</span>`;
      } else {
        splitLeft.className = "split-left is-problem";
        splitLeft.innerHTML = `<i class="fa-solid fa-triangle-exclamation"></i><span><strong>${fmt(-left / 100)}</strong> more than the bill.</span>`;
      }
      return left === 0;
    }

    if (splitRows) {
      const methods = Array.from(splitTemplate.content.querySelectorAll("option")).map((option) => option.value);
      addSplitRow(methods[0]);
      addSplitRow(methods.find((value) => value !== "cash" && value !== "credit") || methods[0]);
      splitEqually();
      form.querySelector("[data-split-add]")?.addEventListener("click", () => {
        const row = addSplitRow(methods[0]);
        splitEqually();
        row?.querySelector("input").focus();
        updateCredit();
      });
      form.querySelector("[data-split-equal]")?.addEventListener("click", () => {
        splitEqually();
        updateCredit();
      });
      splitRows.addEventListener("click", (event) => {
        const remove = event.target.closest("[data-split-remove]");
        if (!remove || rows().length <= 2) return;
        remove.closest(".split-row").remove();
        splitNumbers();
        splitEqually();
        updateCredit();
      });
      splitRows.addEventListener("input", (event) => {
        // Typing one person's share fills the last person with whatever is left.
        const list = rows();
        const row = event.target.closest(".split-row");
        if (event.target.name === "split_amount" && row !== list[list.length - 1]) {
          const others = list.slice(0, -1).reduce((sum, item) => sum + cents(item.querySelector("input").value), 0);
          list[list.length - 1].querySelector("input").value = (Math.max(cents(total) - others, 0) / 100).toFixed(2);
        }
        updateCredit();
      });
    }

    function quickCashAmounts() {
      if (!Number.isFinite(total) || total <= 0) return [];
      const amounts = [total];
      [100, 500, 1000].forEach((step) => {
        const rounded = Math.ceil(total / step) * step;
        if (rounded > total && !amounts.includes(rounded)) amounts.push(rounded);
      });
      return amounts.slice(0, 4);
    }

    if (quickCash) {
      quickCashAmounts().forEach((value, index) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "quick-cash-btn";
        button.textContent = index === 0 ? "Exact" : value.toLocaleString();
        button.setAttribute("aria-label", index === 0 ? `Exact amount ${value.toFixed(2)}` : `Received ${value}`);
        button.addEventListener("click", () => {
          amount.value = value.toFixed(2);
          updateChangePreview();
          amount.focus();
        });
        quickCash.appendChild(button);
      });
    }

    function updateChangePreview() {
      if (!changePreview) return;
      const received = Number(amount.value);
      const showChange = method() === "cash"
        && !partialCredit?.checked
        && Number.isFinite(received)
        && Number.isFinite(total)
        && received > total;
      changePreview.hidden = !showChange;
      if (showChange) {
        changePreview.querySelector("strong").textContent = `${currency}${(received - total).toFixed(2)}`;
      }
    }

    function updatePaymentFields() {
      const isCredit = method() === "credit";
      const isCash = method() === "cash";
      const split = isSplit();
      const isPartial = Boolean(partialCredit?.checked && !isCredit && !split);
      const showAmount = !isCredit && !split && (isCash || isPartial);
      const splitOnCredit = split && splitCredit() > 0;
      if (creditCustomer) {
        creditCustomer.hidden = !(isCredit || isPartial || splitOnCredit);
      }
      if (splitBox) {
        splitBox.hidden = !split;
        splitBox.querySelectorAll("input, select").forEach((field) => {
          field.disabled = !split;
          if (field.name === "split_amount") field.required = split;
        });
      }
      if (partialCreditLabel) partialCreditLabel.hidden = isCredit || split;
      if (paymentOptions) paymentOptions.hidden = isCredit || split;
      if (partialCredit && (isCredit || split)) partialCredit.checked = false;
      if (isCredit) {
        amount.value = "0";
      } else if (amount.disabled) {
        amount.value = form.dataset.total;
      }
      amount.disabled = !showAmount;
      if (amountField) amountField.hidden = !showAmount;
      if (quickCash) quickCash.hidden = !(isCash && !isPartial);
      if (amountLabel) {
        amountLabel.textContent = isPartial ? "Amount paid today" : isCash ? "Cash received" : "Amount paid";
      }
      updateChangePreview();
    }

    // ----- Customer credit: show what will go on the account, and let a manager
    // turn credit on (or raise the limit) without leaving the bill.
    const creditStatus = form.querySelector("[data-credit-status]");
    const creditEnable = form.querySelector("[data-credit-enable]");
    const creditAsk = form.querySelector("[data-credit-ask]");
    const limitInput = form.querySelector("[data-credit-limit-input]");
    const enableButton = form.querySelector("[data-credit-enable-button]");
    const enableLabel = form.querySelector("[data-credit-enable-label]");
    const submitButton = form.querySelector(".payment-submit");
    let limitTouched = false;
    limitInput?.addEventListener("input", () => { limitTouched = true; });
    customer?.addEventListener("change", () => { limitTouched = false; });
    const fmt = (value) => `${currency}${Number(value || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;

    function creditNeeded() {
      if (method() === "credit") return total;
      if (isSplit()) return splitCredit();
      if (partialCredit?.checked) {
        const paid = Number(amount.value);
        return Number.isFinite(paid) && paid > 0 && paid < total ? Math.round((total - paid) * 100) / 100 : 0;
      }
      return 0;
    }

    function updateCredit() {
      if (!creditStatus || !customer) return;
      const splitCovered = isSplit() ? updateSplitLeft() : true;
      if (isSplit() && creditCustomer) {
        const onCredit = splitCredit() > 0;
        creditCustomer.hidden = !onCredit;
      }
      const usingCredit = method() === "credit" || Boolean(partialCredit?.checked) || splitCredit() > 0;
      const option = customer.selectedOptions[0];
      let ok = true;
      let html = "";
      let fix = false;
      if (usingCredit) {
        const need = creditNeeded();
        if (!option || !option.value) {
          ok = false;
          html = '<i class="fa-solid fa-circle-info"></i><span>Choose the customer above, or register them, to put this on credit.</span>';
        } else {
          const name = option.dataset.name || "This customer";
          const limit = Number(option.dataset.limit) || 0;
          const balance = Number(option.dataset.balance) || 0;
          const left = Math.max(0, limit - balance);
          if (!option.dataset.allows) {
            ok = false;
            fix = true;
            html = `<i class="fa-solid fa-lock"></i><span><strong>${escapeText(name)} can't buy on credit yet.</strong> Credit is turned off for this customer.</span>`;
          } else if (need > left + 0.001) {
            ok = false;
            fix = true;
            html = `<i class="fa-solid fa-triangle-exclamation"></i><span><strong>Not enough credit left.</strong> ${escapeText(name)} owes ${fmt(balance)} of a ${fmt(limit)} limit, so only ${fmt(left)} is left.</span>`;
          } else if (need > 0) {
            html = `<i class="fa-solid fa-circle-check"></i><span><strong>${fmt(need)}</strong> goes on ${escapeText(name)}'s account. New balance ${fmt(balance + need)} of ${fmt(limit)}.</span>`;
          } else {
            html = `<i class="fa-solid fa-circle-info"></i><span>${escapeText(name)} has ${fmt(left)} of credit left.</span>`;
          }
          if (fix && limitInput && !limitTouched) {
            const suggested = Math.max(5000, Math.ceil((balance + need) / 1000) * 1000);
            limitInput.value = String(Math.max(suggested, limit));
          }
          if (enableButton) enableButton.textContent = option.dataset.allows ? "Raise limit" : "Turn on credit";
          if (enableLabel) enableLabel.textContent = option.dataset.allows ? `New credit limit for ${name}` : `Credit limit for ${name}`;
        }
      }
      creditStatus.innerHTML = html;
      creditStatus.className = `payment-credit-status${html ? (ok ? " is-ok" : " is-problem") : ""}`;
      if (creditEnable) creditEnable.hidden = !(usingCredit && fix);
      if (creditAsk) creditAsk.hidden = !(usingCredit && fix);
      if (submitButton) submitButton.disabled = (usingCredit && !ok) || !splitCovered;
    }

    function escapeText(value) {
      return String(value).replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));
    }

    enableButton?.addEventListener("click", async () => {
      const option = customer.selectedOptions[0];
      if (!option || !option.value) return;
      const body = new FormData();
      body.append("credit_limit", limitInput.value);
      body.append("csrfmiddlewaretoken", form.querySelector('[name="csrfmiddlewaretoken"]').value);
      enableButton.disabled = true;
      const label = enableButton.textContent;
      enableButton.textContent = "Saving…";
      try {
        const response = await fetch(creditEnable.dataset.url.replace(/\/0\//, `/${option.value}/`), {
          method: "POST",
          body,
          headers: {"X-Requested-With": "fetch"},
          credentials: "same-origin",
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || "Credit could not be turned on.");
        option.dataset.allows = "1";
        option.dataset.limit = data.credit_limit;
        option.dataset.balance = data.credit_balance;
        option.textContent = option.textContent.replace(/ — .*$/, ` — ${currency}${Math.floor(Number(data.available_credit)).toLocaleString()} credit left`);
        limitTouched = false;
        updateCredit();
      } catch (error) {
        creditStatus.innerHTML = `<i class="fa-solid fa-circle-exclamation"></i><span>${escapeText(error.message)}</span>`;
        creditStatus.className = "payment-credit-status is-problem";
      } finally {
        enableButton.disabled = false;
        if (enableButton.textContent === "Saving…") enableButton.textContent = label;
      }
    });
    limitInput?.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        enableButton?.click();
      }
    });

    form.addEventListener("change", (event) => {
      if (event.target.name === "payment_method" || event.target === partialCredit) updatePaymentFields();
      updateCredit();
    });
    amount.addEventListener("input", () => {
      updateChangePreview();
      updateCredit();
    });
    updatePaymentFields();
    updateCredit();
  });
})();

(() => {
  const installGuide = document.getElementById("posInstallGuide");
  if (!installGuide) return;

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/service-worker.js", {scope: "/"})
      .catch((error) => console.error("Could not register the Bmestro POS service worker.", error));
  }

  const installAction = document.getElementById("posInstallAction");
  const installSteps = document.getElementById("posInstallSteps");
  let installPromptEvent = null;
  const isIosDevice = /iphone|ipad|ipod/i.test(navigator.userAgent)
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isStandalone = window.matchMedia("(display-mode: standalone)").matches
    || navigator.standalone === true;

  const dismissKey = "cafe.installDismissedAt";
  let dismissedAt = 0;
  try {
    dismissedAt = Number(window.localStorage.getItem(dismissKey) || 0);
  } catch (error) { /* Storage is blocked: Cancel still works until the page reloads. */ }
  let dismissed = Date.now() - dismissedAt < 14 * 24 * 60 * 60 * 1000;
  const dismissGuide = () => {
    dismissed = true;
    installGuide.hidden = true;
    try {
      window.localStorage.setItem(dismissKey, String(Date.now()));
    } catch (error) { /* Storage is blocked. */ }
  };
  if (!isStandalone && !dismissed && (isIosDevice || window.matchMedia("(pointer: coarse)").matches)) {
    installGuide.hidden = false;
  }

  installAction.addEventListener("click", async () => {
    if (installPromptEvent) {
      const promptEvent = installPromptEvent;
      installPromptEvent = null;
      try {
        await promptEvent.prompt();
        const choice = await promptEvent.userChoice;
        if (choice.outcome === "accepted") {
          installGuide.hidden = true;
        } else {
          dismissGuide();
        }
      } catch (error) {
        console.error("Could not show the Bmestro POS install prompt.", error);
        installAction.textContent = "How to install";
      }
      return;
    }

    installSteps.textContent = isIosDevice
      ? "In Safari, tap Share, then choose Add to Home Screen."
      : "Open your browser menu, then choose Install app or Add to Home screen.";
    installSteps.hidden = !installSteps.hidden;
    installAction.setAttribute("aria-expanded", String(!installSteps.hidden));
  });

  document.getElementById("posInstallDismiss").addEventListener("click", dismissGuide);

  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault();
    installPromptEvent = event;
    // The browser can send this again after Cancel, so check the current state.
    if (dismissed) return;
    installGuide.hidden = false;
    installAction.textContent = "Install";
    installSteps.hidden = true;
    installAction.setAttribute("aria-expanded", "false");
  });

  window.addEventListener("appinstalled", () => {
    installGuide.hidden = true;
  });
})();

// Thermal printing (bills and KOTs): each ticket loads in a hidden frame and
// prints itself, so only the ticket goes to the printer. Tickets queue up and
// print one at a time.
(() => {
  const queue = [];
  let busy = false;
  const next = () => {
    if (busy || !queue.length) return;
    busy = true;
    const url = queue.shift();
    document.querySelectorAll("iframe.thermal-print-frame").forEach((old) => old.remove());
    const frame = document.createElement("iframe");
    frame.className = "thermal-print-frame";
    frame.setAttribute("aria-hidden", "true");
    frame.tabIndex = -1;
    frame.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0;visibility:hidden";
    let finished = false;
    const done = () => {
      if (finished) return;
      finished = true;
      busy = false;
      window.setTimeout(next, 400);
    };
    frame.addEventListener("load", () => {
      try { frame.contentWindow.addEventListener("afterprint", done); } catch (error) { /* other origin */ }
      window.setTimeout(done, 20000); // fallback if the browser never reports the print finishing
    });
    frame.src = url;
    document.body.appendChild(frame);
  };
  const print = (url) => {
    if (!url || queue.includes(url)) return;
    queue.push(url);
    next();
  };
  window.cafeThermalPrint = print;
  window.cafeThermalPrintBusy = () => busy || queue.length > 0;

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-thermal-print]");
    if (!button) return;
    event.preventDefault();
    print(button.dataset.thermalPrint);
  });
  const auto = document.querySelector("[data-auto-print-url]");
  if (auto) print(auto.dataset.autoPrintUrl);

  // Kitchen display: optional auto-print of tickets that have never been printed.
  const toggle = document.getElementById("kotAutoPrint");
  if (toggle) {
    const key = "cafe.kotAutoPrint";
    toggle.checked = window.localStorage.getItem(key) === "1";
    const printNew = () => {
      if (!toggle.checked) return;
      // Oldest first, so the kitchen gets tickets in the order they came in.
      [...document.querySelectorAll("[data-kot-new]")].reverse().forEach((card) => print(card.dataset.kotNew));
    };
    toggle.addEventListener("change", () => {
      window.localStorage.setItem(key, toggle.checked ? "1" : "0");
      printNew();
    });
    printNew();
  }
})();


// ---------------------------------------------------------------------------
// Mobile app feel: page title in the app bar, "More" tab, loading bar,
// no double taps on forms, and messages that fade away.
(() => {
  const title = document.getElementById("topbarTitle");
  const heading = document.querySelector(".page-content .page-heading h1, .page-content h1");
  if (title && heading) title.textContent = heading.dataset.appTitle || heading.textContent.trim().replace(/\s+/g, " ");
  const crumbPage = document.getElementById("crumbPage");
  if (crumbPage && heading) crumbPage.textContent = heading.dataset.appTitle || heading.textContent.trim().replace(/\s+/g, " ");

  const more = document.getElementById("tabbarMore");
  const menuToggle = document.getElementById("menuToggle");
  if (more && menuToggle) more.addEventListener("click", () => menuToggle.click());

  // Loading bar
  const bar = document.getElementById("navProgress");
  const startProgress = () => {
    if (!bar) return;
    bar.classList.remove("done");
    void bar.offsetWidth; // restart the transition
    bar.classList.add("running");
  };
  const resetProgress = () => {
    if (!bar) return;
    bar.classList.remove("running");
    bar.classList.add("done");
  };
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (link.target && link.target !== "_self") return;
    if (link.hasAttribute("download") || link.dataset.noProgress !== undefined) return;
    const url = new URL(link.href, window.location.href);
    if (url.origin !== window.location.origin) return;
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
    if (link.getAttribute("href").startsWith("#") || link.getAttribute("href").startsWith("javascript:")) return;
    startProgress();
  });

  // Forms: show progress and stop a second tap from sending the form twice.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement) || form.target === "_blank") return;
    if (form.dataset.sending === "1") {
      event.preventDefault();
      return;
    }
    form.dataset.sending = "1";
    startProgress();
    const button = event.submitter || form.querySelector("button[type=submit], button:not([type]), input[type=submit]");
    // Disable after the browser has read the form, so the button's own name/value is still sent.
    window.setTimeout(() => {
      if (button) {
        button.classList.add("is-busy");
        button.setAttribute("aria-busy", "true");
      }
    }, 0);
    // If the page does not navigate (download, validation, slow network), let staff try again.
    window.setTimeout(() => {
      delete form.dataset.sending;
      if (button) {
        button.classList.remove("is-busy");
        button.removeAttribute("aria-busy");
      }
      resetProgress();
    }, 12000);
  }, false);

  // Coming back with the Back button restores the old page from cache: reset it.
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    resetProgress();
    document.querySelectorAll("form[data-sending]").forEach((form) => delete form.dataset.sending);
    document.querySelectorAll(".is-busy").forEach((node) => {
      node.classList.remove("is-busy");
      node.removeAttribute("aria-busy");
    });
  });

  // Success and info messages fade out; warnings and errors stay until closed.
  document.querySelectorAll(".toast-stack .alert-success, .toast-stack .alert-info").forEach((alert) => {
    alert.classList.add("auto-hide");
    window.setTimeout(() => {
      alert.classList.add("gone");
      window.setTimeout(() => alert.remove(), 500);
    }, 4500);
  });
})();


// Global search in the top bar: live suggestions, keyboard navigation, "/" and Ctrl/Cmd+K.
(() => {
  const form = document.getElementById("globalSearch");
  const input = document.getElementById("globalSearchInput");
  const panel = document.getElementById("globalSearchResults");
  if (!form || !input || !panel) return;
  const endpoint = form.getAttribute("action");
  let timer = null;
  let controller = null;
  let lastQuery = "";

  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));
  const links = () => [...panel.querySelectorAll("a")];
  const close = () => {
    panel.hidden = true;
    input.setAttribute("aria-expanded", "false");
  };
  const open = () => {
    panel.hidden = false;
    input.setAttribute("aria-expanded", "true");
  };

  function show(data) {
    const query = data.query;
    if (!data.groups.length) {
      panel.innerHTML = `<div class="gs-empty">Nothing found for “${escapeHtml(query)}”.</div>`;
    } else {
      panel.innerHTML = data.groups.map((group) => `
        <div class="gs-group"><div class="gs-title">${escapeHtml(group.title)}</div>
        ${group.items.map((item) => `<a href="${escapeHtml(item.url)}" role="option"><i class="fa-solid ${escapeHtml(group.icon)}" aria-hidden="true"></i><span><strong>${escapeHtml(item.label)}</strong><small>${escapeHtml(item.meta)}</small></span></a>`).join("")}
        </div>`).join("") + `<a class="gs-all" href="${endpoint}?q=${encodeURIComponent(query)}">See all results</a>`;
    }
    open();
  }

  async function lookup() {
    const query = input.value.trim();
    if (query.length < 2) {
      close();
      lastQuery = "";
      return;
    }
    if (query === lastQuery && !panel.hidden) return;
    lastQuery = query;
    if (controller) controller.abort();
    controller = new AbortController();
    try {
      const response = await fetch(`${endpoint}?q=${encodeURIComponent(query)}&format=json`, {
        headers: {Accept: "application/json"},
        signal: controller.signal,
      });
      if (!response.ok) return;
      const data = await response.json();
      if (input.value.trim() === data.query) show(data);
    } catch (error) {
      if (error.name !== "AbortError") close();
    }
  }

  input.addEventListener("input", () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(lookup, 180);
  });
  input.addEventListener("focus", () => {
    if (input.value.trim().length >= 2) lookup();
  });
  input.addEventListener("keydown", (event) => {
    const items = links();
    const current = items.findIndex((link) => link.classList.contains("active"));
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (panel.hidden || !items.length) return;
      event.preventDefault();
      const next = event.key === "ArrowDown" ? (current + 1) % items.length : (current - 1 + items.length) % items.length;
      items.forEach((link, index) => link.classList.toggle("active", index === next));
      items[next].scrollIntoView({block: "nearest"});
    } else if (event.key === "Enter" && current >= 0 && !panel.hidden) {
      event.preventDefault();
      window.location.assign(items[current].href);
    } else if (event.key === "Escape") {
      close();
      input.blur();
    }
  });
  document.addEventListener("click", (event) => {
    if (!form.contains(event.target)) close();
  });
  document.addEventListener("keydown", (event) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName) || document.activeElement?.isContentEditable;
    const shortcut = (event.key === "k" && (event.metaKey || event.ctrlKey)) || (event.key === "/" && !typing);
    if (!shortcut || form.offsetParent === null) return;
    event.preventDefault();
    input.focus();
    input.select();
  });
})();

// Sidebar search: filter the menu links as you type.
(() => {
  const input = document.getElementById("sideSearch");
  const nav = document.getElementById("sideNav");
  const sidebar = document.getElementById("sidebar");
  if (!input || !nav || !sidebar) return;
  const empty = document.getElementById("sideSearchEmpty");
  const links = Array.from(nav.querySelectorAll("a"));
  const captions = Array.from(sidebar.querySelectorAll(".nav-caption"));
  const clean = (text) => text.toLowerCase().replace(/&/g, "and").replace(/[^a-z0-9 ]+/g, " ").replace(/\s+/g, " ").trim();
  links.forEach((link) => {
    const label = link.cloneNode(true);
    label.querySelectorAll(".nav-badge").forEach((badge) => badge.remove());
    link.dataset.searchText = clean(label.textContent);
  });
  let firstMatch = null;

  const filter = () => {
    const words = clean(input.value).split(" ").filter(Boolean);
    const searching = words.length > 0;
    firstMatch = null;
    let count = 0;
    links.forEach((link) => {
      const text = link.dataset.searchText;
      const match = !searching || words.every((word) => text.split(" ").some((part) => part.startsWith(word)) || text.includes(word));
      link.hidden = !match;
      link.classList.toggle("side-search-first", false);
      if (match && searching) {
        count += 1;
        if (!firstMatch) firstMatch = link;
      }
    });
    if (firstMatch) firstMatch.classList.add("side-search-first");
    captions.forEach((caption) => { caption.hidden = searching; });
    sidebar.classList.toggle("is-searching", searching);
    if (empty) {
      empty.hidden = !searching || count > 0;
      empty.querySelector("span").textContent = input.value.trim();
    }
  };

  input.addEventListener("input", filter);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && firstMatch) {
      event.preventDefault();
      firstMatch.click();
    } else if (event.key === "Escape" && input.value) {
      event.preventDefault();
      event.stopPropagation();
      input.value = "";
      filter();
    } else if (event.key === "ArrowDown") {
      const visible = links.filter((link) => !link.hidden);
      if (visible.length) {
        event.preventDefault();
        visible[0].focus();
      }
    }
  });
  nav.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const visible = links.filter((link) => !link.hidden);
    const index = visible.indexOf(document.activeElement);
    if (index < 0) return;
    event.preventDefault();
    if (event.key === "ArrowUp" && index === 0) input.focus();
    else (visible[index + (event.key === "ArrowDown" ? 1 : -1)] || visible[index]).focus();
  });
})();

(() => {
  // Served tick on order items: saves at once, then hides Cancel for served items.
  document.addEventListener("change", async (event) => {
    const box = event.target;
    const form = box.closest?.("[data-item-served]");
    if (!form || box.name !== "served") return;
    const row = form.closest(".billing-item, tr");
    const label = box.closest(".item-served");
    const cancel = form.parentElement.querySelector("[data-item-cancel]");
    const apply = (served) => {
      box.checked = served;
      label?.classList.toggle("is-served", served);
      row?.classList.toggle("is-served", served);
      if (cancel) cancel.hidden = served;
    };
    apply(box.checked);
    refreshUnserved();
    const body = new FormData(form); // read before disabling: disabled boxes are not sent
    box.disabled = true;
    try {
      const response = await fetch(form.action, {
        method: "POST",
        body,
        headers: {"X-Requested-With": "fetch"},
        credentials: "same-origin",
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || "Could not save. Try again.");
      apply(Boolean(data.served));
    } catch (error) {
      apply(!box.checked);
      window.alert(error.message);
    } finally {
      box.disabled = false;
      refreshUnserved();
    }
  });

  // Payment waits until every item is served. The server checks this too.
  const unservedForms = () => [...document.querySelectorAll("[data-item-served]")]
    .filter((form) => !form.querySelector('input[name="served"]').checked);
  function refreshUnserved() {
    const waiting = unservedForms();
    document.querySelectorAll("[data-unserved-notice]").forEach((notice) => {
      notice.hidden = !waiting.length;
      notice.querySelector("[data-unserved-title]").textContent =
        `${waiting.length} item${waiting.length === 1 ? "" : "s"} not served yet`;
      notice.querySelector("[data-unserved-names]").textContent = waiting.map((form) => form.dataset.itemName).join(", ");
      notice.closest("form").querySelector(".payment-submit")?.classList.toggle("is-blocked", waiting.length > 0);
    });
    document.querySelectorAll(".needs-serving").forEach((row) => row.classList.remove("needs-serving"));
  }
  refreshUnserved();
  document.addEventListener("submit", (event) => {
    if (!event.target.matches?.("[data-payment-form]") || !warnUnserved()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  // "Amount" opens the box for typing a discount in rupees.
  document.querySelectorAll("[data-discount-amount]").forEach((button) => {
    button.addEventListener("click", () => {
      const box = button.closest("[data-payment-discount]");
      const input = box.querySelector("[data-discount-input]");
      box.querySelector(".payment-discount-row").hidden = false;
      button.setAttribute("aria-expanded", "true");
      input.focus();
      input.select();
    });
  });
  // A discount that was typed but not applied would be lost when payment is saved.
  document.addEventListener("submit", (event) => {
    if (!event.target.matches?.("[data-payment-form]")) return;
    const input = event.target.querySelector("[data-discount-input]");
    if (!input || Number(input.value || 0) === Number(input.defaultValue || 0)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    window.alert("Press Apply next to the discount first, so the amount due is correct.");
    input.scrollIntoView({block: "center", behavior: "smooth"});
    input.focus({preventScroll: true});
  }, true);
  function warnUnserved() {
    const waiting = unservedForms();
    if (!waiting.length) return false;
    waiting.forEach((form) => form.closest(".billing-item, tr")?.classList.add("needs-serving"));
    window.alert(`Payment is not possible yet. Not served:\n\n${waiting.map((form) => `• ${form.dataset.itemName}`).join("\n")}\n\nTick each item as Served, or cancel it.`);
    waiting[0].scrollIntoView({block: "center", behavior: "smooth"});
    waiting[0].querySelector('input[name="served"]').focus({preventScroll: true});
    return true;
  }

  // Payment QR: pops up with the amount for the customer to scan. In a split bill,
  // each person paying online gets a button that shows the QR with their own share.
  document.querySelectorAll("[data-qr-pay]").forEach((box) => {
    const form = box.closest("[data-payment-form]");
    const dialog = box.querySelector("[data-qr-dialog]");
    const buttons = box.querySelector("[data-qr-buttons]");
    const received = box.querySelector("[data-qr-received]");
    const methodField = form.elements.namedItem("payment_method");
    const money = (value) => `${form.dataset.currency} ${Number(value || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;

    function digitalPayments() {
      if (methodField.value === "digital") {
        const partial = form.querySelector('[name="allow_partial_credit"]')?.checked;
        return [{person: "", amount: partial ? form.querySelector('[name="amount_received"]').value : form.dataset.total}];
      }
      if (methodField.value !== "split") return [];
      return [...form.querySelectorAll("[data-split-rows] .split-row")]
        .filter((row) => row.querySelector("select").value === "digital")
        .map((row) => ({
          person: row.querySelector(".split-person").textContent,
          amount: row.querySelector('[name="split_amount"]').value,
        }));
    }

    function showQr({person, amount}) {
      if (!dialog || dialog.open || warnUnserved()) return;
      dialog.querySelector("[data-qr-person]").textContent = person ? ` · ${person}` : "";
      dialog.querySelector("[data-qr-amount]").textContent = money(amount);
      received.hidden = Boolean(person);
      dialog.showModal();
    }

    function refreshQr() {
      const payments = digitalPayments();
      box.hidden = !payments.length;
      buttons?.replaceChildren(...payments.map((payment) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "qr-pay-show";
        const icon = document.createElement("i");
        icon.className = "fa-solid fa-qrcode";
        icon.setAttribute("aria-hidden", "true");
        button.append(icon, `Show QR · ${payment.person ? `${payment.person} · ` : ""}${money(payment.amount)}`);
        button.addEventListener("click", () => showQr(payment));
        return button;
      }));
    }

    form.addEventListener("change", (event) => {
      refreshQr();
      if (event.target.name === "payment_method" && event.target.value === "digital") showQr(digitalPayments()[0]);
    });
    form.addEventListener("input", refreshQr);
    form.addEventListener("click", (event) => {
      // composedPath still holds the row when its own Remove button has just taken it out.
      if (event.composedPath().includes(form.querySelector("[data-split-bill]"))) refreshQr();
    });
    dialog?.addEventListener("click", (event) => {
      if (event.target === dialog || event.target.closest("[data-qr-close]")) dialog.close();
    });
    received?.addEventListener("click", () => {
      dialog.close();
      form.querySelector(".payment-submit").click();
    });
    refreshQr();
  });
})();
