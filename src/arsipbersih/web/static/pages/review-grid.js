// Review grid page: wires the toolbar, the photo grid, the inspector, the fullscreen viewer and
// the status bar together. "Seen" = opened in the fullscreen viewer, or passed over by the keyboard
// focus without a decision (D-033, D-061).
import { api, el } from "/static/core/api.js";
import { load, save } from "/static/core/storage.js";
import { bindKeys, onClick } from "/static/core/keys.js";
import { fmtNum } from "/static/core/format.js";
import { reviewNav } from "/static/components/sidebar.js";
import { registerHelp } from "/static/components/help.js";
import { toast } from "/static/components/toast.js";
import { createSeenQueue } from "/static/components/seen-dwell.js";
import { createInspectorLoader } from "/static/components/inspector.js";
import { mountToolbar } from "/static/components/toolbar.js";
import { mountStatusBar } from "/static/components/statusbar.js";
import { createPhotoGrid } from "/static/components/photo-grid.js";
import { createGridViewer } from "/static/components/grid-viewer.js";
import { mountGridFilters, cleanFilter, NO_FILTER } from "/static/components/grid-filters.js";
import { createDecider, BULK_LABEL } from "/static/pages/review-grid-decide.js";

const main = document.getElementById("rv-main");
const root = document.getElementById("grid-root");
const scroller = document.querySelector(".content");
const category = main.dataset.category;
const label = main.dataset.label || category;

const SEEN_CHUNK = 1000;
const SEEN_DELAY_MS = 1000;
const SIZES = [100, 150, 220]; // slider value -> minimum column width in px (0 = rapat, 2 = lega)
const VIEWS = [["all", "Semua"], ["unseen", "Belum dilihat"], ["seen", "Sudah dilihat"], ["keep", "Disimpan"], ["discard", "Dibuang"]];
const SORTS = [["score", "Terburuk dulu"], ["newest", "Terbaru"], ["oldest", "Terlama"]];
const EMPTY = { all: "Tidak ada foto di kategori ini.", unseen: "Semua foto di sini sudah dilihat atau diputuskan.",
  seen: "Belum ada foto yang sudah dilihat tanpa diputuskan.", keep: "Belum ada yang disimpan.", discard: "Belum ada yang dibuang." };
const PREF_KEY = `ab.grid.${category}`;
// Categories the AI fills: the grid offers "most uncertain guess first" (spec 12.3).
const AI_SORT_CATEGORIES = new Set(["dokumen-identitas", "dokumen-keuangan", "dokumen-kertas", "download-meme", "screenshot"]);
// Identity guesses are checked one by one: no bulk discard here (spec 7.7).
const NO_BULK = category === "dokumen-identitas";
const NO_BULK_TEXT = "Buang massal dimatikan di kategori Identitas. Cek tebakan satu per satu, lalu tekan D per foto.";

// Copies the owner already decided about can go in one step (D-070). Not "Mirip pernah dibuang":
// looking alike is a guess, so those are looked at.
const DISCARD_ALL = category === "sudah-di-arsip" || category === "pernah-dibuang";

// --- preferences (view only; per category): size, captions, inspector, status, order, filters --

const sortChoices = [...SORTS, ...(AI_SORT_CATEGORIES.has(category) ? [["ai_doubt", "Paling ragu dulu"]] : [])];
const prefs = { size: 1, captions: false, inspector: false, view: "all", sort: "score", filter: { ...NO_FILTER } };
{
  const raw = load("local", PREF_KEY);
  if (raw && SIZES[raw.size] !== undefined) prefs.size = raw.size;
  if (raw && typeof raw.captions === "boolean") prefs.captions = raw.captions;
  if (raw && typeof raw.inspector === "boolean") prefs.inspector = raw.inspector;
  if (raw && VIEWS.some(([v]) => v === raw.view)) prefs.view = raw.view;
  const sortRaw = raw && raw.sort === "date" ? "oldest" : raw && raw.sort; // "date" was the old name
  if (sortChoices.some(([v]) => v === sortRaw)) prefs.sort = sortRaw;
  prefs.filter = cleanFilter(raw && raw.filter);
}
const savePrefs = () => save("local", PREF_KEY, prefs);

let view = prefs.view, sort = prefs.sort, autoAdvance = true;

function fail(err) { toast(err && err.message ? err.message : String(err), { kind: "error" }); }

// --- seen tracking (D-033): only once the full media loaded in the fullscreen viewer --------

let seenSent = false;
const seenQ = createSeenQueue({ chunk: SEEN_CHUNK, delayMs: SEEN_DELAY_MS, onSent: () => { seenSent = true; } });

// The keyboard focus left `item`: without a decision it counts as seen (D-061).
function leave(item) { if (!item.decision) queueSeen(item); }

function queueSeen(item) {
  if (!item || item.seen || !seenQ.add(item.unit_id)) return;
  item.seen = true; // queued ids get their dot right away and still reach the server
  grid.repaint(item);
}

// Resolves true only when every queued id reached the server.
function flushSeen() {
  return seenQ.flush().then((ok) => {
    if (seenSent) { seenSent = false; bar.refresh(); refreshCounts(); }
    return ok;
  });
}

// --- shell ---------------------------------------------------------------------------------

const inspEl = el("aside", { class: "inspector grid-inspector", "aria-label": "Info foto" });
const insp = createInspectorLoader(inspEl, { onError: fail });
const filters = mountGridFilters({ value: prefs.filter, onChange: (v) => { prefs.filter = v; savePrefs(); reload().catch(fail); } });

function emptyText(v) {
  if (!filters.isActive()) return EMPTY[v];
  return el("span", {}, "Tidak ada foto atau video yang cocok dengan filter.", el("button", { type: "button", class: "btn btn-secondary grid-empty-reset",
    onclick: () => { filters.setValue(NO_FILTER); prefs.filter = filters.value; savePrefs(); reload().catch(fail); } }, "Hapus filter"));
}

const grid = createPhotoGrid({
  category, scroller, emptyText, onError: fail,
  onOpen: (i) => viewer.open(i),
  onLeave: leave,
  onFocus: () => showInspector(),
  onAppend: (fresh) => viewer.append(fresh),
});

const helpText = main.dataset.help || "";
const toolbar = mountToolbar(root, {
  title: label,
  status: { value: view, options: VIEWS.map(([value, text]) => ({ value, label: text })) },
  active: view,
  onStatus: (v) => { view = v; prefs.view = v; savePrefs(); reload().catch(fail); },
  filters: [filters.el],
  actions: DISCARD_ALL ? [el("button", { type: "button", class: "btn", onclick: onClick(() => { decider.bulkDiscardAll(view).catch(fail); }) }, "Buang semua")] : [],
  sort: { value: sort, options: sortChoices.map(([value, text]) => ({ value, label: text })) },
  onSort: (v) => { sort = v; prefs.sort = v; savePrefs(); reload().catch(fail); },
  size: { value: prefs.size, max: SIZES.length - 1 },
  onSize: (v) => { prefs.size = v; savePrefs(); applySize(); },
  captions: prefs.captions,
  onCaptions: () => toggleCaptions(),
  onInfo: () => toggleInspector(),
  help: helpText ? { content: el("p", {}, helpText), storageKey: `ab.help.${category}` } : null,
  menuItems: [{ label: `${BULK_LABEL} (Shift+D)`, disabled: NO_BULK, title: NO_BULK ? NO_BULK_TEXT : null,
    onClick: () => { decider.bulkDiscardOnScreen().catch(fail); } }],
});
root.classList.add("grid-root");
root.append(el("div", { class: "grid-layout" }, grid.el, inspEl));
const bar = mountStatusBar(root, {
  category, mode: "grid", label,
  hints: [["S", "simpan"], ["D", "buang"], ["A F", "mundur/maju"], ["R", "netral"], ["Backspace", "batalkan"], ["Spasi", "layar penuh"], ["?", "semua tombol"]],
  beforeApply: async () => {
    if (await flushSeen()) return true;
    toast("Tidak bisa mengirim daftar foto yang sudah dilihat. Coba lagi sebentar.", { kind: "error" });
    return false;
  },
  onApplied: () => { decider.forgetLast(); Promise.all([loadYears(), loadDevices()]).finally(() => reload().catch(fail)); },
});

function applySize() {
  toolbar.setSize(prefs.size);
  grid.setSize(SIZES[prefs.size]);
}

function toggleCaptions(on = !prefs.captions) {
  prefs.captions = on;
  savePrefs();
  toolbar.setCaptions(on);
  grid.setCaptions(on);
}

function toggleInspector(open = !prefs.inspector) {
  prefs.inspector = open;
  savePrefs();
  inspEl.hidden = !open;
  toolbar.setInfo(open);
  if (open) showInspector();
}

// "1.344 foto": the whole category, from the counts the sidebar also uses (the status bar says how
// many are decided; the toolbar has to stay one row, D-065).
async function refreshCounts() {
  const cats = await reviewNav.refresh();
  const mine = cats && cats.find((c) => c.category === category);
  if (mine) toolbar.setCount(`${fmtNum(mine.count)} foto`);
}

function showInspector() {
  if (!prefs.inspector) return;
  const it = grid.focused();
  insp.show(it ? it.unit_id : null, () => (it ? it.decision : null), (decision) => decide(it.unit_id, decision),
    (grp) => changeGroup(it.unit_id, grp));
}

async function reload() {
  flushSeen(); // queued ids keep their dot and still reach the server
  toolbar.setActive(view);
  refreshCounts();
  await grid.reload({ sort, view, ...filters.value });
}

// The years offered by the Tanggal dropdown; an option that vanished (all moved on) resets itself.
async function loadYears() {
  try {
    const y = await api("GET", `/api/review/grid/${encodeURIComponent(category)}/years`);
    if (filters.setYears(y)) { prefs.filter = filters.value; savePrefs(); return true; }
  } catch (_) { /* the dropdown keeps its previous options */ }
  return false;
}

async function loadDevices() {
  try {
    const { devices } = await api("GET", `/api/review/grid/${encodeURIComponent(category)}/devices`);
    if (filters.setDevices(devices)) { prefs.filter = filters.value; savePrefs(); }
  } catch (_) { /* the dropdown keeps its previous options */ }
}

// --- decisions (review-grid-decide.js) ------------------------------------------------------

const decider = createDecider({
  category, grid, bar, toolbar, insp, viewer: () => viewer, scroller,
  noBulk: NO_BULK ? NO_BULK_TEXT : null, onChanged: changed, showInspector, onFail: fail,
  autoAdvance: () => autoAdvance && view !== "keep" && view !== "discard", // decided-only lists: nothing to hop to
});
const { decide, changeGroup } = decider;

function changed() { bar.refresh(); refreshCounts(); }

// Enter only moves on; it never changes or clears a decision.
function nextPhoto() { if (grid.focus < grid.items.length - 1) grid.setFocus(grid.focus + 1); }

// S/D: one decision for the photo focused right now, then on to the next undecided one (D-063).
function decideFocused(decision) { const it = grid.focused(); if (it) decider.decideAndAdvance(it.unit_id, decision); }
function neutralFocused() { const it = grid.focused(); if (it) decide(it.unit_id, null); }

// --- fullscreen viewer ---------------------------------------------------------------------

const viewer = createGridViewer({
  category, grid, onError: fail, onChangeGroup: changeGroup,
  autoAdvance: () => autoAdvance && view !== "keep" && view !== "discard", onUndo: () => decider.undoLast(),
  onDecide: async (unitId, decision) => {
    if (bar.applying) { toast(decider.BUSY_APPLY); return false; }
    return decide(unitId, decision);
  },
  onShown: (item) => { queueSeen(item); flushSeen(); },
  onClose: () => { flushSeen(); },
});

// --- keys ----------------------------------------------------------------------------------

const gridKeys = {
  ArrowLeft: () => grid.setFocus(grid.focus - 1),
  ArrowRight: () => grid.setFocus(grid.focus + 1),
  a: () => grid.setFocus(grid.focus - 1), // left hand: A back, F forward (same as the arrows)
  f: () => grid.setFocus(grid.focus + 1),
  ArrowUp: () => grid.setFocus(Math.max(0, grid.focus - grid.columns())),
  ArrowDown: () => grid.setFocus(Math.min(grid.items.length - 1, grid.focus + grid.columns())),
  s: () => decideFocused("keep"),
  d: (ev) => { if (ev && ev.shiftKey) decider.bulkDiscardOnScreen().catch(fail); else decideFocused("discard"); },
  r: neutralFocused,
  Backspace: () => { decider.undoLast().catch(fail); },
  Enter: nextPhoto,
  " ": () => { if (!decider.busy) viewer.open(grid.focus); },
  i: () => toggleInspector(),
  n: () => toggleCaptions(),
};
let unbindGrid = bindKeys(gridKeys);
window.addEventListener("pagehide", () => { unbindGrid(); unbindGrid = () => {}; });
window.addEventListener("pageshow", (ev) => { if (ev.persisted) { unbindGrid = bindKeys(gridKeys); decider.forgetLast(); reload().catch(fail); } });

registerHelp([
  { title: "Review grid", keys: [["S", "Simpan foto terpilih, lalu ke foto berikutnya yang belum diputuskan"],
    ["D", "Buang foto terpilih, lalu ke foto berikutnya yang belum diputuskan"],
    ["R", "Kembalikan foto terpilih ke belum diputuskan"], ["Backspace", "Batalkan keputusan terakhir (satu langkah)"],
    ["Enter", "Lanjut ke foto berikutnya (tanpa keputusan)"], ["Shift+D", NO_BULK ? NO_BULK_TEXT : BULK_LABEL],
    ["Spasi", "Layar penuh (juga klik ganda)"], ["A / F", "Foto sebelumnya / berikutnya (sama dengan ← →)"], ["← → ↑ ↓", "Pindah foto (satu klik juga hanya menyorot)"], ["I", "Buka/tutup panel info"],
    ["N", "Tampilkan/sembunyikan nama file"], ["?", "Bantuan ini"]] },
  { title: "Penanda", keys: [
    ["●", "Titik = sudah dilihat: dibuka di layar penuh atau dilewati sorotan. Tetap di review saat Terapkan, kecuali kamu simpan atau buang."],
    ["✓", "Disimpan: pindah ke Arsip saat Terapkan."],
    ["✕", "Dibuang (foto redup): pindah ke Sampah saat Terapkan, bisa dibatalkan di Riwayat."]] },
]);

// --- start ---------------------------------------------------------------------------------

applySize();
grid.setCaptions(prefs.captions);
toggleInspector(prefs.inspector);
// The setting and the years first, so the first list already has the right filter and hop rule.
Promise.all([
  api("GET", "/api/settings").then((s) => { autoAdvance = s.review_auto_advance !== false; }).catch(() => {}),
  loadYears(),
  loadDevices(),
]).finally(() => reload().catch(fail));
