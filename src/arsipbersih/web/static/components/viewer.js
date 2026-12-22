import { api, el } from "/static/core/api.js";
import { bindKeys } from "/static/core/keys.js";
import { renderInspector } from "/static/components/inspector.js";
import { createZoom } from "/static/components/zoom.js";
import { toast } from "/static/components/toast.js";
import { pushHelp } from "/static/components/help.js";
import { NONE_LEFT, FAR_LEFT } from "/static/components/photo-grid.js";

export { CATEGORY_LABELS } from "/static/components/labels.js";

function preload(item) {
  if (item && item.media && item.media.kind !== "video" && item.media.view) new Image().src = item.media.view;
}

// `onLoaded()` fires once the full media is really on screen: the full-size image decoded
// (not the grid thumbnail a placeholder card carries) or the video's metadata loaded.
// Nothing fires when the media fails to load.
function mediaPane(item, onLoaded) {
  const pane = el("div", { class: "vw-pane" });
  const m = item.media || {};
  if (m.kind === "video" && m.video) {
    const status = el("div", { class: "vw-status" }, "Menyiapkan video…");
    const video = el("video", { controls: true, preload: "auto", src: m.video });
    video.addEventListener("loadedmetadata", () => onLoaded(), { once: true });
    video.addEventListener("canplay", () => status.remove());
    video.addEventListener("error", () => {
      status.textContent = "Video tidak bisa diputar. Format atau file mungkin tidak didukung browser.";
      status.classList.add("vw-error");
    });
    pane.append(video, status);
    pane.isVideo = true;
  } else {
    const img = el("img", { src: m.view || m.thumb, alt: item.primary ? item.primary.name : "", draggable: "false" });
    if (m.view) {
      const loaded = () => { if (img.naturalWidth > 1 || img.naturalHeight > 1) onLoaded(); };
      if (img.complete && img.naturalWidth) queueMicrotask(loaded);
      else img.addEventListener("load", loaded, { once: true });
    }
    pane.append(img);
  }
  return pane;
}

const BUSY_TEXT = "Masih menyimpan keputusan sebelumnya, coba lagi sebentar.";

// `onChangeGroup(item, grp)` (optional, single mode): the owner corrects the AI group from
// the info panel; the caller updates `items` and calls go() when the card changes.
// Single mode only: with `autoAdvance`, S/D then jump to the next item without a decision
// (`nextUndecided(i) -> Promise<index|-1>`, default: look in `items`); onUndo() -> Promise<boolean>
// backs the Backspace key (the last decision, one step).
export function openViewer({ mode = "single", items, index = 0, onDecide, onIndex, onClose, onShown, onChangeGroup,
  autoAdvance = false, nextUndecided = null, onUndo = null }) {
  if (!items || !items.length) return { close() {}, go() {}, index: 0 };
  let i = Math.min(Math.max(index, 0), items.length - 1);
  let zoom = null;
  const overlay = el("div", { class: "vw-overlay", role: "dialog", "aria-modal": "true" });
  const stage = el("div", { class: "vw-stage" });
  const side = el("aside", { class: "vw-side inspector", "aria-label": "Info foto" });
  const counter = el("span", { class: "vw-counter", "aria-live": "polite" });
  const hint = el("span", { class: "vw-hint" });
  const hasVideo = items.flat().some((it) => it && it.media && it.media.kind === "video");
  const hasImage = items.flat().some((it) => it && !(it.media && it.media.kind === "video"));
  // Without onDecide (a clip opened from a link) the viewer only shows: no decision keys.
  const undoOn = Boolean(onDecide && onUndo && mode !== "compare");
  const decideKeys = onDecide ? [["S", "simpan"], ["D", "buang"], ["R", "netral"], ...(undoOn ? [["Backspace", "batalkan"]] : [])] : [];
  // Enter: compare mode follows the suggestion; grid/single mode only moves on (no decision).
  const enterKey = mode === "compare" ? [["Enter", "ikuti saran"]] : [["Enter", "lanjut"]];
  const hintKeys = [["A F", "pindah"], ...decideKeys, ...(onDecide || mode !== "compare" ? enterKey : []),
    ...(hasVideo ? [["Spasi", "putar/jeda"]] : []), ["Esc", "tutup"]];
  for (const [k, t] of hintKeys) {
    if (hint.childNodes.length) hint.append(" · ");
    hint.append(el("kbd", { class: "kbd" }, k), ` ${t}`);
  }
  const bar = el("div", { class: "vw-bar" }, counter, hint,
    el("button", { type: "button", class: "btn", onclick: () => close() }, "Tutup ", el("kbd", { class: "kbd" }, "Esc")));
  overlay.append(bar, el("div", { class: "vw-body" }, stage, side));
  document.body.append(overlay);

  // compare: items[i] = [kiri, kanan]; item aktif = panel kanan.
  function current() { return mode === "compare" ? items[i][1] : items[i]; }

  // Inspector panel(s). A decision made with the panel's own buttons goes through the same
  // onDecide as the S/D keys; null (toggle off) means "back to the suggestion".
  function renderSide() {
    const shown = mode === "compare" ? items[i] : [items[i]];
    // replaceChildren drops the focused Simpan/Buang button; remember which one to refocus.
    const had = document.activeElement && side.contains(document.activeElement) ? document.activeElement : null;
    const hadUnit = had ? [...side.querySelectorAll(".vw-unit")].findIndex((u) => u.contains(had)) : -1;
    const hadCls = had && had.classList.contains("btn-danger") ? ".btn-danger" : ".btn-keep";
    side.replaceChildren();
    shown.forEach((it, n) => {
      const box = el("div", { class: "vw-unit" });
      if (mode === "compare") box.append(el("h3", {}, n === 0 ? "Kiri" : "Kanan (aktif)"));
      const body = el("div", {});
      box.append(body);
      side.append(box);
      renderInspector(body, it, {
        onDecide: onDecide ? (want) => safeDecide(it, want === null ? "suggest" : want) : null,
        onOpenUnit: openUnit,
        onChangeGroup: onChangeGroup && mode !== "compare" ? (grp) => safeChangeGroup(it, grp) : null,
      });
    });
    if (had) {
      const u = side.querySelectorAll(".vw-unit")[Math.max(hadUnit, 0)];
      const b = u && u.querySelector(hadCls);
      if (b) b.focus();
    }
  }

  // A clip link: jump to that unit when it is in this list, else show it in its own viewer on top.
  async function openUnit(unitId) {
    const at = items.findIndex((x) => x && !Array.isArray(x) && x.unit_id === unitId);
    if (at >= 0) { go(at); return; }
    try {
      const card = await api("GET", `/api/review/unit/${encodeURIComponent(unitId)}`);
      openViewer({ items: [card] });
    } catch (e) { toast(e && e.message ? e.message : "Video tidak bisa dibuka.", { kind: "error" }); }
  }

  function render() {
    if (zoom) zoom.destroy();
    stage.replaceChildren();
    const shown = mode === "compare" ? items[i] : [items[i]];
    // onShown(item): that item's full media loaded while it is still the one on screen.
    const panes = shown.map((it) => {
      const pane = mediaPane(it, () => {
        if (onShown && !closed && pane.isConnected && shown.includes(it)) onShown(it);
      });
      return pane;
    });
    // Mirip pernah dibuang (D-070): what the owner discarded earlier, left of the photo to decide.
    const match = mode === "single" && items[i].match;
    if (match) {
      const old = mediaPane({ media: match.media, primary: { name: match.name } }, () => {});
      old.append(el("span", { class: "vw-tag is-old" }, `Dulu dibuang · ${match.source_label || "asal tidak diketahui"}`));
      panes[0].append(el("span", { class: "vw-tag" }, "Sekarang"));
      panes.unshift(old);
    }
    panes.forEach((p) => stage.append(p));
    const zoomable = panes.filter((p) => !p.isVideo);
    zoom = zoomable.length ? createZoom(zoomable) : null;
    renderSide();
    counter.textContent = `${i + 1} / ${items.length}`;
    for (const j of [i + 1, i - 1]) {
      const x = items[j];
      if (x) (mode === "compare" ? x : [x]).forEach(preload);
    }
  }

  // Every decision path (S/D/Enter and the inspector buttons) goes through here: wait for the
  // owner's onDecide, and only advance (Enter) once it reports the decision as saved.
  // One decision at a time: a key pressed while the previous one is saving (or hopping on) is
  // refused, so it can never land on another photo.
  let working = false;
  async function safeDecide(item, kind, advance = false) {
    if (!onDecide) return false;
    if (working) { toast(BUSY_TEXT); return false; }
    working = true;
    try {
      const at = i;
      let ok = false;
      try { ok = Boolean(await onDecide(item, kind)); }
      catch (e) { toast(e && e.message ? e.message : "Keputusan gagal disimpan.", { kind: "error" }); }
      if (closed || i !== at) return ok;
      if (ok && advance && i + 1 < items.length) { go(i + 1); return ok; }
      renderSide();
      if (ok && autoAdvance && mode === "single" && (kind === "keep" || kind === "discard")) {
        const n = await findNext(at);
        if (!closed && i === at) { if (n >= 0) go(n); else if (n === -1) toast(NONE_LEFT); else if (n === -2) toast(FAR_LEFT); }
      }
      return ok;
    } finally { working = false; }
  }

  async function findNext(from) {
    if (nextUndecided) return nextUndecided(from);
    for (let j = from + 1; j < items.length; j += 1) if (!items[j].decision) return j;
    return -1;
  }

  async function safeUndo() {
    if (!undoOn) return;
    if (working) { toast(BUSY_TEXT); return; }
    working = true;
    try {
      if (await onUndo() && !closed) renderSide();
    } catch (e) { toast(e && e.message ? e.message : "Keputusan gagal dikembalikan.", { kind: "error" }); }
    finally { working = false; }
  }

  async function safeChangeGroup(item, grp) {
    try { await onChangeGroup(item, grp); }
    catch (e) { toast(e && e.message ? e.message : "Kelompok gagal disimpan.", { kind: "error" }); }
  }

  function go(n) {
    if (n < 0 || n >= items.length) return;
    i = n;
    render();
    if (onIndex) onIndex(i);
  }

  const unbind = bindKeys({
    ArrowLeft: () => go(i - 1),
    ArrowRight: () => go(i + 1),
    a: () => go(i - 1), // left hand: A back, F forward
    f: () => go(i + 1),
    s: () => { safeDecide(current(), "keep"); },
    d: (e) => { if (e && e.shiftKey) return; safeDecide(current(), "discard"); }, // Shift+D is a grid-only bulk action
    r: () => { safeDecide(current(), null); }, // back to neutral
    Backspace: () => { safeUndo(); },
    Enter: () => {
      if (mode === "compare") safeDecide(current(), "suggest", true);
      else go(i + 1); // single/grid: never changes a decision
    },
    Escape: () => close(),
    " ": (e) => {
      if (e && e.target && e.target.closest && e.target.closest("button")) return;
      const all = stage.querySelectorAll("video");
      const v = mode === "single" ? all[all.length - 1] : all[0]; // beside an old discard: the new one
      if (v) { if (v.paused) v.play(); else v.pause(); }
    },
  });

  // Viewer keys for the "?" dialog (the page's own sections stay below).
  const hopText = autoAdvance && mode === "single" ? ", lalu lanjut ke foto berikutnya yang belum diputuskan" : "";
  const unhelp = pushHelp([{ title: "Layar penuh", keys: [
    ["A F / ← →", "Foto sebelumnya / berikutnya"],
    ...(onDecide ? [["S", `Simpan foto ini${hopText}`], ["D", `Buang foto ini${hopText}`], ["R", "Kembalikan ke belum diputuskan"],
      ...(undoOn ? [["Backspace", "Batalkan keputusan terakhir"]] : [])] : []),
    mode === "compare" ? ["Enter", "Ikuti saran, lalu ke foto berikutnya"] : ["Enter", "Lanjut ke foto berikutnya"],
    ...(hasVideo ? [["Spasi", "Putar / jeda video"]] : []),
    ...(hasImage ? [["Roda mouse", "Zoom foto"], ["Seret", "Geser foto yang di-zoom"], ["Klik ganda", "Kembalikan zoom"]] : []),
    ["Esc", "Tutup layar penuh"], ["?", "Bantuan ini"]] }]);

  let closed = false;
  function close() {
    if (closed) return;
    closed = true;
    unhelp();
    unbind();
    if (zoom) zoom.destroy();
    overlay.remove();
    if (onClose) onClose();
  }

  render();
  return { close, go, refresh: renderSide, get index() { return i; } };
}
