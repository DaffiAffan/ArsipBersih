// X on the group page (D-068): every photo of the shown group to Buang, also one marked Simpan,
// then on to the next group. A photo the owner kept and applied stays in Arsip; one that Rapikan
// moved there without a review is discarded with its copies, and the toast says so (D-069).
// The toast's Batalkan gives each photo back what it had before.
import { api } from "/static/core/api.js";
import { fmtNum } from "/static/core/format.js";
import { toast } from "/static/components/toast.js";
import { offerUndo } from "/static/components/undo.js";
import { locked } from "/static/components/compare.js";

// ctx: readyGroup() -> detail|null, blocked() -> bool, setBusy(bool), busyText() -> string|null,
// record(gid, uid, decision), repaint(), changed(), decisionOf(gid, uid), next(), fail(err).
export function createGroupDiscard(ctx) {
  async function save(gid, uid, decision) {
    await api("POST", "/api/review/decision", { unit_id: uid, decision });
    ctx.record(gid, uid, decision);
  }

  async function restore(gid, ids, before) {
    ctx.setBusy(true);
    let n = 0;
    try {
      for (const uid of ids) { await save(gid, uid, before.get(uid)); n += 1; }
      toast(`${fmtNum(n)} keputusan dikembalikan`);
    } finally { ctx.setBusy(false); ctx.repaint(); ctx.changed(); }
  }

  return async function discardAll() {
    const d = ctx.readyGroup();
    if (!d || ctx.blocked()) return;
    // An applied photo is gone from review already; a discarded one needs nothing.
    const todo = d.members.filter((m) => !locked(m) && m.decision !== "discard");
    const safe = d.members.filter((m) => locked(m) && m.location === "archive").length;
    const safeText = safe ? `${fmtNum(safe)} foto yang pernah kamu simpan tetap di Arsip` : "";
    const inArchive = new Set(todo.filter((m) => m.location === "archive").map((m) => m.unit_id));
    if (!todo.length) { if (safeText) toast(safeText); ctx.next(); return; }
    const before = new Map(todo.map((m) => [m.unit_id, m.decision ?? null]));
    const done = [];
    ctx.setBusy(true);
    try {
      for (const m of todo) { await save(d.id, m.unit_id, "discard"); done.push(m.unit_id); }
    } catch (e) { ctx.fail(e); } finally { ctx.setBusy(false); ctx.repaint(); ctx.changed(); }
    if (!done.length) return;
    const fromArchive = done.filter((uid) => inArchive.has(uid)).length;
    const text = [`${fmtNum(done.length)} foto di grup ini dibuang${fromArchive ? `, termasuk ${fmtNum(fromArchive)} dari Arsip` : ""}`, safeText];
    offerUndo(text.filter(Boolean).join(" · "), done, {
      busyText: ctx.busyText,
      // Only photos still on Buang: one changed by hand afterwards keeps that choice.
      stillIds: (ids) => ids.filter((uid) => ctx.decisionOf(d.id, uid) === "discard"),
      run: (ids) => { restore(d.id, ids, before).catch(ctx.fail); },
    });
    if (done.length === todo.length) ctx.next(); // a failed save keeps the group on screen
  };
}
