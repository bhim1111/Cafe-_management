// Product editor: one price or sizes, presets, drag to reorder, default star,
// stock-use hints from the recipe, and a live POS preview.
(() => {
  const form = document.getElementById("productEditor");
  if (!form) return;
  const currency = form.dataset.currency || "";
  const list = document.getElementById("peSizeList");
  const template = document.getElementById("peSizeTemplate");
  const totalForms = form.querySelector('input[name="sizes-TOTAL_FORMS"]');
  const hasSizes = form.querySelector('input[name="has_sizes"]');
  const single = document.getElementById("peSingle");
  const sizes = document.getElementById("peSizes");
  const priceInput = form.querySelector('input[name="price"]');
  const nameInput = form.querySelector('input[name="name"]');
  const categorySelect = form.querySelector('select[name="category"]');
  const imageInput = form.querySelector('input[type="file"][name="image"]');
  let recipe = [];
  try { recipe = JSON.parse(document.getElementById("peRecipe").textContent) || []; } catch (error) { recipe = []; }

  const money = (value) => `${currency} ${(Number(value) || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));
  const rows = () => [...list.querySelectorAll(".pe-size")];
  const liveRows = () => rows().filter((row) => !row.classList.contains("is-deleted"));
  const field = (row, name) => row.querySelector(`[name$="-${name}"]`);

  // ---- One price / sizes ----
  function setMode(mode) {
    const useSizes = mode === "sizes";
    hasSizes.checked = useSizes;
    single.hidden = useSizes;
    sizes.hidden = !useSizes;
    if (useSizes && !liveRows().length) addRow();
    refresh();
  }
  form.querySelectorAll('input[name="pe_mode"]').forEach((radio) => radio.addEventListener("change", () => setMode(radio.value)));

  // ---- Rows ----
  function addRow(values = {}) {
    const index = Number(totalForms.value);
    const html = template.innerHTML.replace(/__prefix__/g, String(index));
    const holder = document.createElement("ol");
    holder.innerHTML = html.trim();
    const row = holder.firstElementChild;
    list.appendChild(row);
    totalForms.value = String(index + 1);
    if (values.name !== undefined) field(row, "name").value = values.name;
    if (values.price !== undefined) field(row, "price").value = values.price;
    if (values.multiplier !== undefined) field(row, "stock_multiplier").value = values.multiplier;
    wireRow(row);
    renumber();
    requestAnimationFrame(() => row.classList.remove("is-new"));
    return row;
  }

  function removeRow(row) {
    const id = field(row, "id");
    if (id && id.value) {
      // Saved size: mark for deletion so the server removes it.
      row.classList.add("is-deleted");
      row.querySelector(".pe-delete").checked = true;
    } else {
      row.classList.add("is-removing");
      setTimeout(() => { row.remove(); renumber(); refresh(); }, 180);
      return;
    }
    renumber();
    refresh();
  }

  function renumber() {
    liveRows().forEach((row, index) => { row.querySelector(".pe-order").value = String(index + 1); });
    ensureDefault();
  }

  function ensureDefault() {
    const live = liveRows();
    const checked = live.filter((row) => field(row, "is_default").checked);
    if (live.length && !checked.length) field(live[0], "is_default").checked = true;
    if (checked.length > 1) checked.slice(1).forEach((row) => { field(row, "is_default").checked = false; });
    rows().forEach((row) => row.classList.toggle("is-default", field(row, "is_default").checked && !row.classList.contains("is-deleted")));
  }

  function usesText(row) {
    const multiplier = Number(field(row, "stock_multiplier").value) || 0;
    if (!recipe.length || !multiplier) return "";
    return "Uses " + recipe.map((line) => {
      const amount = Math.round(Number(line.quantity) * multiplier * 1000) / 1000;
      return `${amount} ${line.unit} ${line.name}`;
    }).join(", ");
  }

  function wireRow(row) {
    row.querySelector(".pe-remove").addEventListener("click", () => removeRow(row));
    field(row, "is_default").addEventListener("change", (event) => {
      if (event.target.checked) rows().forEach((other) => { if (other !== row) field(other, "is_default").checked = false; });
      ensureDefault();
      refresh();
    });
    row.querySelectorAll("input").forEach((input) => input.addEventListener("input", refresh));
    field(row, "name").addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); field(row, "price").focus(); }
    });
    field(row, "price").addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      const live = liveRows();
      const next = live[live.indexOf(row) + 1];
      (next ? field(next, "name") : field(addRow(), "name")).focus();
    });
    // Drag to reorder
    row.addEventListener("dragstart", (event) => {
      if (!event.target.closest(".pe-drag") && document.activeElement?.tagName === "INPUT") { event.preventDefault(); return; }
      row.classList.add("dragging");
      event.dataTransfer.effectAllowed = "move";
    });
    row.addEventListener("dragend", () => { row.classList.remove("dragging"); renumber(); refresh(); });
  }

  list.addEventListener("dragover", (event) => {
    event.preventDefault();
    const dragging = list.querySelector(".dragging");
    if (!dragging) return;
    const after = rows().filter((row) => row !== dragging).find((row) => {
      const box = row.getBoundingClientRect();
      return event.clientY < box.top + box.height / 2;
    });
    if (after) list.insertBefore(dragging, after); else list.appendChild(dragging);
  });

  // Inputs inside a draggable row must stay selectable.
  list.addEventListener("mousedown", (event) => {
    const row = event.target.closest(".pe-size");
    if (row) row.draggable = Boolean(event.target.closest(".pe-drag"));
  });

  document.getElementById("peAddSize").addEventListener("click", () => field(addRow(), "name").focus());

  form.querySelectorAll("[data-preset]").forEach((chip) => chip.addEventListener("click", () => {
    const names = JSON.parse(chip.dataset.preset);
    const multipliers = chip.dataset.multipliers ? JSON.parse(chip.dataset.multipliers) : [];
    const existing = liveRows().map((row) => field(row, "name").value.trim().toLowerCase());
    // Replace empty starter rows, keep anything already typed.
    liveRows().filter((row) => !field(row, "name").value.trim() && !field(row, "price").value).forEach((row) => removeRow(row));
    let first = null;
    names.forEach((name, index) => {
      if (existing.includes(name.toLowerCase())) return;
      const row = addRow({name, multiplier: multipliers[index] ?? 1});
      first = first || row;
    });
    if (first) field(first, "price").focus();
    refresh();
  }));

  // ---- Preview ----
  const previewName = document.getElementById("pePreviewName");
  const previewCat = document.getElementById("pePreviewCat");
  const previewPrice = document.getElementById("pePreviewPrice");
  const previewSizes = document.getElementById("pePreviewSizes");
  const previewPhoto = document.getElementById("pePreviewPhoto");

  function refresh() {
    liveRows().forEach((row) => { row.querySelector(".pe-uses").textContent = usesText(row); });
    previewName.textContent = nameInput.value.trim() || "Item name";
    const option = categorySelect?.selectedOptions[0];
    previewCat.textContent = option && option.value ? option.textContent.toUpperCase() : "CATEGORY";
    if (hasSizes.checked) {
      const live = liveRows().filter((row) => field(row, "is_available").checked);
      const prices = live.map((row) => Number(field(row, "price").value)).filter((price) => price > 0);
      previewPrice.textContent = prices.length ? (Math.min(...prices) === Math.max(...prices) ? money(prices[0]) : `from ${money(Math.min(...prices))}`) : money(0);
      previewSizes.innerHTML = live.length
        ? live.map((row) => `<span class="pe-picker-size${field(row, "is_default").checked ? " active" : ""}"><b>${escapeHtml(field(row, "name").value || "Size")}</b><small>${money(field(row, "price").value)}</small></span>`).join("")
        : '<span class="pe-picker-empty">Add sizes to see them here.</span>';
      previewSizes.closest(".pe-picker").hidden = false;
    } else {
      previewPrice.textContent = money(priceInput.value);
      previewSizes.closest(".pe-picker").hidden = true;
    }
  }

  nameInput.addEventListener("input", refresh);
  categorySelect?.addEventListener("change", refresh);
  priceInput.addEventListener("input", refresh);

  // ---- Image: preview and drag & drop ----
  const imagePreview = document.getElementById("peImagePreview");
  const drop = document.getElementById("peImageDrop");
  function showImage(file) {
    if (!file || !file.type.startsWith("image/")) return;
    const url = URL.createObjectURL(file);
    imagePreview.innerHTML = `<img src="${url}" alt="Selected photo">`;
    previewPhoto.innerHTML = `<img src="${url}" alt="">`;
  }
  imageInput?.addEventListener("change", () => showImage(imageInput.files[0]));
  ["dragenter", "dragover"].forEach((type) => drop.addEventListener(type, (event) => {
    if (![...event.dataTransfer.types].includes("Files")) return;
    event.preventDefault();
    drop.classList.add("is-over");
  }));
  ["dragleave", "drop"].forEach((type) => drop.addEventListener(type, () => drop.classList.remove("is-over")));
  drop.addEventListener("drop", (event) => {
    if (!event.dataTransfer.files.length || !imageInput) return;
    event.preventDefault();
    imageInput.files = event.dataTransfer.files;
    showImage(imageInput.files[0]);
  });

  // ---- Start ----
  rows().forEach(wireRow);
  ensureDefault();
  setMode(hasSizes.checked ? "sizes" : "single");
})();
