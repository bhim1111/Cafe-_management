// Touch layer: how the app behaves under a finger. Loaded on the staff app, the
// owner console, the rewards club and the customer QR menu. Everything here adds
// to the page; with this file missing, every page still works.
(() => {
  const phone = window.matchMedia("(max-width: 850px)");
  const narrow = window.matchMedia("(max-width: 650px)");
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)");
  const body = document.body;
  const isPos = body.classList.contains("page-pos");
  const store = {
    get(key) { try { return window.sessionStorage.getItem(key); } catch (error) { return null; } },
    set(key, value) { try { window.sessionStorage.setItem(key, value); } catch (error) { /* storage is blocked */ } },
    drop(key) { try { window.sessionStorage.removeItem(key); } catch (error) { /* storage is blocked */ } }
  };
  const jump = (top) => window.scrollTo({top, behavior: "instant"});
  const glide = (top) => window.scrollTo({top, behavior: calm.matches ? "instant" : "smooth"});
  const somethingOpen = () => body.classList.contains("nav-open") || Boolean(document.querySelector(".sheet-open, dialog[open], .pos-picker.open, .modal.show"));

  // ----- Wide tables become cards on phones -----
  let tables = [];
  const dress = (root) => [...root.querySelectorAll(".data-table, .owner-table")]
    .filter((table) => !table.matches(".payroll-table, .customer-orders, .report-daily") && table.tHead && table.tHead.rows.length === 1)
    .map((table) => {
    const labels = [...table.tHead.rows[0].cells].map((cell) => cell.textContent.trim().replace(/\s+/g, " "));
    [...table.tBodies].forEach((part) => [...part.rows].forEach((row) => {
      [...row.cells].forEach((cell, index) => {
        const label = labels[index] || "";
        const control = cell.querySelector("a, button, input, select, img, form");
        const text = cell.textContent.trim();
        if (cell.colSpan > 1) cell.classList.add("card-wide");
        else if (index === 0) cell.classList.add("card-title");
        else if (!control && (text === "" || text === "—" || text === "-")) cell.classList.add("card-blank");
        else if (!label || /^actions?$/i.test(label)) cell.classList.add("card-actions");
        else {
          cell.dataset.label = label;
          if (text.length > 34 && !control || cell.querySelector("form .form-control")) cell.classList.add("card-wide");
        }
      });
    }));
    return table;
  });
  tables = dress(document);
  function fitTables() {
    tables.forEach((table) => {
      table.classList.remove("as-cards");
      if (!narrow.matches) return;
      const room = table.parentElement.clientWidth;
      if (room && table.scrollWidth > room + 2) table.classList.add("as-cards");
    });
  }
  fitTables();
  // Live search swapped some rows: turn the new ones into cards too.
  document.addEventListener("live:updated", (event) => {
    tables = [...tables.filter((table) => table.isConnected), ...dress(event.detail.root)];
    fitTables();
  });
  narrow.addEventListener("change", fitTables);
  let width = window.innerWidth;
  window.addEventListener("resize", () => {
    if (window.innerWidth === width) return; // the address bar or keyboard moved, not the page
    width = window.innerWidth;
    fitTables();
  });

  // ----- App bar title: hide the same title below it, and tap it to go to the top -----
  const barTitle = document.getElementById("topbarTitle");
  const heading = document.querySelector(".page-content .page-heading h1");
  function placeTitle() {
    if (!barTitle || !heading) return;
    const same = barTitle.textContent.trim() === heading.textContent.trim().replace(/\s+/g, " ");
    body.classList.toggle("title-in-bar", phone.matches && same && barTitle.scrollWidth <= barTitle.clientWidth + 1);
  }
  placeTitle();
  phone.addEventListener("change", placeTitle);
  if (barTitle) barTitle.addEventListener("click", () => glide(0));

  // ----- Come back to the same place in a list -----
  // Every page visited is kept with its scroll position. Returning to one of them
  // (after opening an item or pressing a button in a row) puts the list back where it was.
  const here = window.location.pathname + window.location.search;
  const readStack = () => { try { return JSON.parse(store.get("bm.pages")) || []; } catch (error) { return []; } };
  const saveStack = (stack) => store.set("bm.pages", JSON.stringify(stack.slice(-15)));
  const positionOf = (stack) => stack.map((page) => page.u).lastIndexOf(here);
  const arrival = performance.getEntriesByType ? (performance.getEntriesByType("navigation")[0] || {}).type : "";
  const wantsTop = store.get("bm.top") === "1";
  store.drop("bm.top");
  let stack = readStack();
  const known = positionOf(stack);
  const oldPlace = known >= 0 ? Number(stack[known].y) || 0 : 0;
  if (known >= 0) stack.length = known;
  stack.push({u: here, y: 0});
  saveStack(stack);
  window.addEventListener("pagehide", () => {
    stack = readStack();
    const index = positionOf(stack);
    if (index < 0) return;
    stack[index].y = Math.round(window.scrollY);
    saveStack(stack);
  });
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    stack = readStack();
    const index = positionOf(stack);
    if (index >= 0) stack.length = index + 1;
    else stack.push({u: here, y: 0});
    saveStack(stack);
  });

  // A form that came back with a mistake shows the mistake, not the old place.
  const mistake = [...document.querySelectorAll(".page-content .errorlist, .page-content .is-invalid, .page-content .invalid-feedback, form[method=post] .mb-3 > .text-danger, .pe-field > .text-danger, .pe-cell > .text-danger")]
    .find((node) => node.offsetParent !== null);
  if (phone.matches && !window.location.hash) {
    if (mistake) {
      const box = mistake.getBoundingClientRect();
      if (box.bottom > window.innerHeight - 90 || box.top < 60) jump(window.scrollY + box.top - window.innerHeight / 3);
    } else if (oldPlace > 0 && !wantsTop && !isPos && arrival !== "back_forward") {
      let touched = false;
      ["touchstart", "wheel", "keydown"].forEach((name) => window.addEventListener(name, () => { touched = true; }, {once: true, passive: true}));
      const back = () => { if (!touched && Math.abs(window.scrollY - oldPlace) > 2) jump(oldPlace); };
      back();
      window.addEventListener("load", back, {once: true}); // again when pictures have their height
    }
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.metaKey || event.ctrlKey) return;
    const target = new URL(link.href, window.location.href);
    if (target.origin !== window.location.origin || target.hash || link.target === "_blank" || link.hasAttribute("download")) return;
    const isTab = link.closest(".tabbar, .portal-tabbar");
    if (isTab && target.pathname + target.search === here && window.scrollY > 200) {
      event.preventDefault(); // tapping the tab you are on goes to the top first
      event.stopPropagation();
      glide(0);
      return;
    }
    // Menu entries and filters start a page at its top.
    if (isTab || link.closest(".sidebar") || target.pathname === window.location.pathname && !link.closest(".back-to-orders")) store.set("bm.top", "1");
    if (isTab || link.closest(".sidebar")) store.drop("bm.pages");
  }, true);

  // ----- App bar slides away while scrolling down -----
  const bar = document.querySelector(".topbar");
  if (bar && !isPos) {
    const strip = document.createElement("div");
    strip.className = "bar-strip";
    strip.setAttribute("aria-hidden", "true");
    body.appendChild(strip);
    let last = window.scrollY;
    let turn = last;
    let down = false;
    let waiting = false;
    window.addEventListener("scroll", () => {
      if (waiting) return;
      waiting = true;
      window.requestAnimationFrame(() => {
        waiting = false;
        const y = Math.max(0, window.scrollY);
        const end = document.documentElement.scrollHeight - window.innerHeight;
        if (y > end) return; // rubber band at the bottom
        if ((y > last) !== down) { down = y > last; turn = last; }
        last = y;
        if (!phone.matches || y < 80 || somethingOpen()) body.classList.remove("bar-away");
        else if (down && y - turn > 30) body.classList.add("bar-away");
        else if (!down && turn - y > 20) body.classList.remove("bar-away");
      });
    }, {passive: true});
    bar.addEventListener("focusin", () => body.classList.remove("bar-away"));
  }

  // ----- Swipe the menu drawer closed -----
  const sidebar = document.getElementById("sidebar");
  const shade = document.getElementById("sidebarBackdrop");
  if (sidebar && shade) {
    let from = null;
    let moved = 0;
    let sideways = false;
    const release = () => {
      sidebar.style.transition = "";
      sidebar.style.transform = "";
      from = null;
    };
    [sidebar, shade].forEach((surface) => {
      surface.addEventListener("touchstart", (event) => {
        if (!sidebar.classList.contains("open") || event.touches.length > 1) return;
        from = {x: event.touches[0].clientX, y: event.touches[0].clientY};
        moved = 0;
        sideways = false;
      }, {passive: true});
      surface.addEventListener("touchmove", (event) => {
        if (!from) return;
        const x = event.touches[0].clientX - from.x;
        const y = event.touches[0].clientY - from.y;
        if (!sideways) {
          if (Math.abs(y) > 12 && Math.abs(y) > Math.abs(x)) { from = null; return; }
          if (Math.abs(x) < 12) return;
          sideways = true;
          sidebar.style.transition = "none";
        }
        moved = Math.min(0, x);
        sidebar.style.transform = `translateX(${moved}px)`;
      }, {passive: true});
      surface.addEventListener("touchend", () => {
        if (!from) return;
        const close = sideways && moved < -60;
        release();
        if (close) shade.click();
      });
      surface.addEventListener("touchcancel", release);
    });
  }

  // ----- Pull down to refresh, in the installed app (browsers have their own) -----
  const installed = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const hasOrderForm = document.getElementById("guestOrderForm");
  if (installed && !isPos && !hasOrderForm) {
    const dial = document.createElement("div");
    dial.className = "ptr";
    dial.setAttribute("aria-hidden", "true");
    dial.innerHTML = '<i class="fa-solid fa-rotate-right"></i>';
    body.appendChild(dial);
    let start = null;
    let pull = 0;
    let typed = false;
    document.addEventListener("input", (event) => { if (!event.target.matches('[type="search"]')) typed = true; });
    const rest = () => {
      dial.classList.add("settle");
      dial.classList.remove("ready");
      dial.style.transform = "";
      dial.style.opacity = "";
      start = null;
      pull = 0;
    };
    document.addEventListener("touchstart", (event) => {
      start = null;
      if (event.touches.length > 1 || window.scrollY > 0 || typed || somethingOpen()) return;
      if (event.target.closest("input, select, textarea, .tabbar, .portal-tabbar")) return;
      start = {x: event.touches[0].clientX, y: event.touches[0].clientY};
      dial.classList.remove("settle");
    }, {passive: true});
    document.addEventListener("touchmove", (event) => {
      if (!start) return;
      const y = event.touches[0].clientY - start.y;
      if (window.scrollY > 0 || y < 0 || Math.abs(event.touches[0].clientX - start.x) > Math.max(30, y)) { rest(); return; }
      pull = Math.min(96, y * 0.5);
      dial.style.opacity = String(Math.min(1, pull / 45));
      dial.style.transform = `translateY(${pull - 50}px) rotate(${pull * 3}deg)`;
      dial.classList.toggle("ready", pull >= 70);
    }, {passive: true});
    document.addEventListener("touchend", () => {
      if (!start) return;
      if (pull < 70) { rest(); return; }
      start = null;
      dial.classList.add("settle", "loading");
      dial.style.transform = "translateY(14px)";
      window.location.reload();
    });
    document.addEventListener("touchcancel", rest);
  }

  // ----- No internet: say so, and keep what was typed -----
  const local = /^(localhost|127\.|0\.0\.0\.0|\[::1\])/.test(window.location.hostname);
  if (!local) {
    const note = document.createElement("div");
    note.className = "net-bar";
    note.setAttribute("role", "status");
    body.appendChild(note);
    let timer = 0;
    const tell = (online) => {
      window.clearTimeout(timer);
      note.classList.toggle("is-online", online);
      note.innerHTML = online
        ? '<i class="fa-solid fa-check" aria-hidden="true"></i> Back online'
        : '<i class="fa-solid fa-plug-circle-xmark" aria-hidden="true"></i> No internet. Nothing will be saved until it is back.';
      note.classList.add("show");
      if (online) timer = window.setTimeout(() => note.classList.remove("show"), 2200);
    };
    window.addEventListener("offline", () => tell(false));
    window.addEventListener("online", () => tell(true));
    if (navigator.onLine === false) tell(false);
    document.addEventListener("submit", (event) => {
      if (navigator.onLine !== false) return;
      event.preventDefault();
      event.stopPropagation();
      tell(false);
      note.classList.remove("nudge");
      void note.offsetWidth;
      note.classList.add("nudge");
    }, true);
  }

  // ----- The right keyboard for numbers -----
  document.querySelectorAll('input[type="number"]:not([inputmode])').forEach((input) => {
    if (input.min === "" || Number(input.min) < 0) return; // the number pad has no minus key
    input.inputMode = input.step === "" || Number.isInteger(Number(input.step)) ? "numeric" : "decimal";
  });

  // ----- Show the chosen chip in rows that slide sideways -----
  const showChip = (chip) => {
    const row = chip && chip.parentElement;
    if (row && row.scrollWidth > row.clientWidth) row.scrollLeft += chip.getBoundingClientRect().left - row.getBoundingClientRect().left - 40;
  };
  document.querySelectorAll(".order-tab.selected, .filter-tabs .active, .category-pills .active, .report-preset.active, .owner-tabs .active").forEach(showChip);

  // ----- Customer QR menu -----
  const chips = document.getElementById("guestChips");
  if (chips && "IntersectionObserver" in window) {
    const links = [...chips.querySelectorAll("a")];
    const mark = (id) => links.forEach((link) => {
      const on = link.hash === `#${id}`;
      if (on && !link.classList.contains("active")) { link.classList.add("active"); showChip(link); }
      else if (!on) link.classList.remove("active");
    });
    const watcher = new IntersectionObserver((entries) => {
      entries.filter((entry) => entry.isIntersecting).forEach((entry) => mark(entry.target.id));
    }, {rootMargin: "-90px 0px -75% 0px"});
    links.forEach((link) => {
      const section = document.getElementById(link.hash.slice(1));
      if (!section) return;
      watcher.observe(section);
      link.addEventListener("click", (event) => {
        event.preventDefault();
        section.scrollIntoView({behavior: calm.matches ? "instant" : "smooth", block: "start"});
      });
    });
    const search = document.getElementById("guestMenuSearch");
    if (search) {
      search.addEventListener("input", () => { chips.hidden = search.value.trim() !== ""; });
      search.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); search.blur(); } });
    }
  }
  const noteButton = document.getElementById("guestNoteToggle");
  if (noteButton) {
    const cart = noteButton.closest(".guest-cart");
    const notes = document.getElementById("guestOrderNotes");
    if (notes.value.trim()) cart.classList.add("note-open");
    noteButton.addEventListener("click", () => { cart.classList.add("note-open"); notes.focus(); });
  }
})();
