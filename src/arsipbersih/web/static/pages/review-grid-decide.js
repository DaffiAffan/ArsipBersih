// Review grid decisions: one photo (S/D/inspector), the bulk discard of the cells on screen
// (D-033) with its undo toast (D-036), and the AI group correction. The page owns the shell.
import { api } from "/static/core/api.js";
import { fmtNum } from "/static/core/format.js";
import { CATEGORY_LABELS } from "/static/components/labels.js";
import { confirmDialog } from "/static/components/dialog.js";
import { toast } from "/static/components/toast.js";
import { offerUndo, clearDecisions } from "/static/components/undo.js";
import { NONE_LEFT, FAR_LEFT } from "/static/components/photo-grid.js";

const BULK_MAX = 500; // POST /api/review/decisions limit
export const BULK_LABEL = "Buang yang belum disimpan di layar ini";
const BUSY_APPLY = "Terapkan sedang berjalan, tunggu sampai selesai.";
const BUSY_SAVE = "Masih menyimpan keputusan sebelumnya, coba lagi sebentar.";

const LEFT_REVIEW_TEXT = "Tidak masuk kategori review mana pun lagi. Foto ini pindah ke Arsip saat Rapikan berikutnya.";

// grid, bar, toolbar, insp: the page's parts; viewer(): the fullscreen viewer (created later);
// scroller: the scrolling box; noBulk: text when the bulk discard is off here (else null);
// onChanged(): counts changed; showInspector(): repaint the info panel; onFail(err);
// autoAdvance(): after S/D the focus hops to the next undecided photo (setting, D-063).
export function createDecider({ category, grid, bar, toolbar, insp, viewer, scroller, noBulk, onChanged, showInspector, onFail,
  autoAdvance = () => false }) {
  let busy = false;
  let hopping = false; // saved, but the focus is still on its way to the next photo
  let last = null; // { unitId, before }: the last decision, for Backspace (one step)

  function blocked() {
    if (bar.applying) { toast(BUSY_APPLY); return true; }
    if (busy || hopping) { toast(BUSY_SAVE); return true; }
    return false;
  }

  async function decide(unitId, decision, { record = true } = {}) {
    const item = grid.byId(unitId);
    if (!item || blocked()) return false;
    busy = true;
    try {
      const before = item.decision || null;
      await api("POST", "/api/review/decision", { unit_id: unitId, decision });
      if (record) last = { unitId, before };
      item.decision = decision;
      grid.repaint(item);
      if (grid.focused() === item) showInspector();
      onChanged();
      return true;
    } catch (e) { onFail(e); return false; } finally { busy = false; }
  }

  // S/D on the focused photo: save, then (setting on, focus still there) move to the next photo
  // without a decision. Keys pressed meanwhile are refused (`hopping`), never applied elsewhere.
  async function decideAndAdvance(unitId, decision) {
    const item = grid.byId(unitId);
    const ok = await decide(unitId, decision);
    if (!ok || !item || !decision || !autoAdvance() || grid.focused() !== item) return ok;
    hopping = true;
    try {
      const n = await grid.nextUndecided(item.idx);
      if (n >= 0 && grid.focused() === item) grid.setFocus(n);
      else if (n === -1) toast(NONE_LEFT);
      else if (n === -2) toast(FAR_LEFT);
    } catch (e) { onFail(e); } finally { hopping = false; }
    return ok;
  }

  // Backspace: put the previous decision back (one step). The photo is focused again when loaded.
  async function undoLast() {
    if (!last) { toast("Belum ada keputusan yang bisa dikembalikan."); return false; }
    const { unitId, before } = last;
    const item = grid.byId(unitId);
    let ok = false;
    if (item) ok = await decide(unitId, before, { record: false });
    else {
      if (blocked()) return false;
      busy = true;
      try {
        await api("POST", "/api/review/decision", { unit_id: unitId, decision: before });
        ok = true;
      } catch (e) { onFail(e); } finally { busy = false; onChanged(); }
    }
    if (!ok) return false;
    last = null;
    if (item) grid.setFocus(item.idx);
    toast("Keputusan dikembalikan");
    return true;
  }

  // Saves the owner's AI group correction; the unit is reclassified on the server (no file moves).
  // Resolves to the server reply, or null when nothing was saved.
  async function changeGroup(unitId, grp) {
    if (!grid.byId(unitId) || blocked()) return null;
    busy = true;
    let res = null;
    try {
      res = await api("POST", "/api/review/ai-group", { unit_id: unitId, grp });
    } catch (e) { onFail(e); return null; } finally { busy = false; }
    insp.forget(unitId);
    if (res.primary_category !== category) {
      const i = grid.remove(unitId);
      viewer().removed(i);
      toast(res.primary_category ? `Dipindah ke ${CATEGORY_LABELS[res.primary_category] || res.label || res.primary_category}` : LEFT_REVIEW_TEXT);
    } else {
      toast(`Kelompok diubah: ${res.ai ? res.ai.label : grp}. Tetap di kategori ini.`);
      if (grid.focused() && grid.focused().unit_id === unitId) showInspector();
      viewer().reloadCard(unitId);
    }
    onChanged();
    return res;
  }

  // The visible band of the grid: below the toolbar, above the status bar.
  function visibleBand() {
    const box = scroller ? scroller.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
    const top = Math.max(box.top, toolbar.el.getBoundingClientRect().bottom);
    const bottom = Math.min(box.bottom, window.innerHeight, bar.el.getBoundingClientRect().top);
    return { top, bottom };
  }

  function markAll(ids, decision) {
    for (const id of ids) {
      const it = grid.byId(id);
      if (it) { it.decision = decision; grid.repaint(it); }
    }
    showInspector();
  }

  // Batalkan after Shift+D: only ids still discarded by it; while busy the toast comes back.
  const UNDO = {
    busyText: () => (bar.applying ? BUSY_APPLY : busy ? BUSY_SAVE : null),
    // Ids not loaded now (tab switch, reload) are assumed to still hold the bulk decision;
    // the server only clears units that are still discarded (applied=0 filter).
    stillIds: (ids) => ids.filter((id) => { const it = grid.byId(id); return !it || it.decision === "discard"; }),
    run: async (ids) => {
      busy = true;
      try {
        const cleared = await clearDecisions(ids, (part) => markAll(part, null), "discard");
        toast(`${fmtNum(cleared)} keputusan dibatalkan`);
      } catch (e) { onFail(e); } finally { busy = false; onChanged(); }
    },
  };

  async function bulkDiscardOnScreen() {
    if (viewer().isOpen || document.querySelector("dialog[open]")) return;
    if (noBulk) { toast(noBulk); return; }
    if (blocked()) return;
    const targets = grid.onScreen(visibleBand()).slice(0, BULK_MAX);
    if (!targets.length) { toast("Tidak ada foto di layar yang bisa dibuang."); return; }
    const n = fmtNum(targets.length);
    const ok = await confirmDialog({
      title: BULK_LABEL,
      body: `Buang ${n} foto yang tampil di layar? Yang sudah disimpan tidak berubah. Semua bisa dibatalkan, juga setelah Terapkan.`,
      okLabel: `Buang ${n} foto`,
      danger: true,
    });
    if (!ok || blocked()) return;
    busy = true;
    try {
      // The server skips units decided elsewhere meanwhile and returns the ids it really stored.
      const res = await api("POST", "/api/review/decisions", { unit_ids: targets.map((it) => it.unit_id), decision: "discard", category });
      markAll(res.unit_ids, "discard");
      offerUndo(`${fmtNum(res.recorded)} foto dibuang`, res.unit_ids, UNDO);
    } finally { busy = false; onChanged(); }
  }

  // "Buang semua" (Sudah di Arsip, Pernah dibuang; D-070): everything undecided in the current
  // filter, asked fresh from the server, one question. The server skips units that left this
  // category or got a decision meanwhile and returns the ids it really stored.
  async function bulkDiscardAll(view) {
    if (viewer().isOpen || document.querySelector("dialog[open]") || blocked()) return;
    if (view === "keep" || view === "discard") { toast("Pilih Status Semua dulu, lalu Buang semua."); return; }
    const lists = await Promise.all((view === "all" ? ["unseen", "seen"] : [view]).map((v) => grid.idsFor(v)));
    const ids = lists.flat();
    if (!ids.length) { toast("Tidak ada lagi yang belum diputuskan di daftar ini."); return; }
    const ok = await confirmDialog({
      title: `Buang semua ${fmtNum(ids.length)} foto dan video ini?`,
      body: "Berlaku untuk semua yang belum diputuskan sesuai filter, juga yang belum terlihat di layar. Yang sudah disimpan tidak berubah. File baru pindah ke Sampah saat Terapkan.",
      okLabel: "Buang semua",
      danger: true,
    });
    if (!ok || blocked()) return;
    busy = true;
    const done = [];
    try {
      for (let at = 0; at < ids.length; at += BULK_MAX) {
        const res = await api("POST", "/api/review/decisions", { unit_ids: ids.slice(at, at + BULK_MAX), decision: "discard", category });
        markAll(res.unit_ids, "discard");
        done.push(...res.unit_ids);
      }
    } finally {
      busy = false;
      onChanged();
      offerUndo(done.length ? `${fmtNum(done.length)} foto dan video ditandai Buang` : "Tidak ada yang ditandai. Muat ulang halaman ini.", done, UNDO);
    }
  }

  // Backspace must not reach decisions Terapkan has since applied (the server refuses those).
  function forgetLast() { last = null; }

  return { decide, decideAndAdvance, undoLast, forgetLast, changeGroup, bulkDiscardOnScreen, bulkDiscardAll, blocked, get busy() { return busy || hopping; }, BUSY_APPLY };
}
