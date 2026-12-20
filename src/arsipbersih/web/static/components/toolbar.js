// Thin one-row toolbar above a review grid: title, count, filter segments, sort, thumbnail size,
// "Nama file" (N), "Info" (I), the category explanation (ⓘ) and a "⋯" menu.
import { el } from "/static/core/api.js";
import { attachPopover } from "/static/components/popover.js";
import { attachMenu, moreIcon } from "/static/components/menu.js";
import { onClick } from "/static/core/keys.js";
import { exposeHeight } from "/static/core/size-var.js";

function pressed(btn, on) { btn.setAttribute("aria-pressed", String(Boolean(on))); }

// status: {options, value} + onStatus(value): the view filter as a dropdown instead of `segments`;
// filters: extra nodes placed after it (e.g. mountGridFilters().el); setSort(v) repaints the sort box.
// sort: {options: Array<{value, label}>, value}; size: {value, max}; help: {content, storageKey}
// (ⓘ popover, opened once per storageKey); menuItems: see attachMenu; actions: extra buttons placed
// right after the spacer (e.g. "Ikuti saran" on the group page).
export function mountToolbar(container, { title, countText = "", segments = [], active, onSegment, status = null, onStatus,
  filters = [],
  sort = null, onSort, size = null, onSize, captions = false, onCaptions, onInfo, help = null, menuItems = [], actions = [] }) {
  const count = el("span", { class: "toolbar-meta" }, countText);
  const segBtns = segments.map((s) => el("button", {
    type: "button", "data-value": s.value, onclick: onClick(() => { if (s.value !== current) { setActive(s.value); onSegment(s.value); } }),
  }, s.label));
  let current = active;

  const parts = [el("h1", { class: "toolbar-title" }, title), count];
  if (segBtns.length) parts.push(el("div", { class: "segment", role: "group", "aria-label": "Tampilkan" }, ...segBtns));
  let statusSel = null;
  if (status) {
    statusSel = el("select", { class: "toolbar-select", "aria-label": "Status",
      onchange: (e) => { current = e.target.value; e.target.blur(); onStatus(current); } },
      ...status.options.map((o) => el("option", { value: o.value }, o.label)));
    statusSel.value = status.value;
    parts.push(statusSel);
  }
  parts.push(...filters, el("span", { class: "toolbar-spacer" }), ...actions);

  let sortSel = null;
  if (sort) {
    sortSel = el("select", { class: "toolbar-select", "aria-label": "Urutan", onchange: (e) => { e.target.blur(); onSort(e.target.value); } },
      ...sort.options.map((o) => el("option", { value: o.value }, o.label)));
    sortSel.value = sort.value;
    parts.push(sortSel);
  }
  let sizeInput = null;
  if (size) {
    sizeInput = el("input", { type: "range", min: "0", max: String(size.max), step: "1", "aria-label": "Ukuran thumbnail",
      oninput: (e) => onSize(Number(e.target.value)),
      onchange: (e) => e.target.blur(), onpointerup: (e) => e.target.blur() }); // keys go back to the grid
    sizeInput.value = String(size.value);
    parts.push(el("label", { class: "toolbar-size", title: "Ukuran thumbnail" }, sizeInput));
  }
  const capBtn = onCaptions ? el("button", { type: "button", class: "btn btn-ghost", title: "Nama file (N)", onclick: onClick(() => onCaptions()) },
    "Nama file") : null;
  const infoBtn = onInfo ? el("button", { type: "button", class: "btn btn-ghost", title: "Panel info (I)", onclick: onClick(() => onInfo()) },
    "Info") : null;
  const helpBtn = help ? el("button", { type: "button", class: "btn btn-ghost btn-icon", "aria-label": "Tentang kategori ini", title: "Tentang kategori ini" }, "ⓘ") : null;
  const moreBtn = menuItems.length ? el("button", { type: "button", class: "btn btn-ghost btn-icon", "aria-label": "Aksi lain", title: "Aksi lain" }, moreIcon()) : null;
  parts.push(capBtn, infoBtn, helpBtn, moreBtn);

  const bar = el("div", { class: "toolbar" }, ...parts);
  container.append(bar);
  exposeHeight(bar, "--toolbar-h");
  const scroller = bar.closest(".content");
  exposeHeight(scroller, "--content-h", scroller);
  if (helpBtn) attachPopover(helpBtn, help.content, { storageKey: help.storageKey, openOnce: Boolean(help.storageKey) });
  if (moreBtn) attachMenu(moreBtn, menuItems);

  function setActive(v) {
    current = v;
    if (statusSel) statusSel.value = v;
    for (const b of segBtns) pressed(b, b.dataset.value === v);
  }
  setActive(active);
  if (capBtn) pressed(capBtn, captions);

  return {
    el: bar,
    setCount(text) { count.textContent = text; },
    setActive,
    setSort(v) { if (sortSel) sortSel.value = v; },
    setCaptions(on) { if (capBtn) pressed(capBtn, on); },
    setInfo(on) { if (infoBtn) pressed(infoBtn, on); },
    setSize(v) { if (sizeInput) sizeInput.value = String(v); },
  };
}
