// X on the group page (D-068): every photo of the shown group to Buang, also one marked Simpan,
// then on to the next group. The toast's Batalkan gives each photo back what it had before.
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
    if (!todo.length) { ctx.next(); return; }
    const before = new Map(todo.map((m) => [m.unit_id, m.decision ?? null]));
    const done = [];
    ctx.setBusy(true);
    try {
      for (const m of todo) { await save(d.id, m.unit_id, "discard"); done.push(m.unit_id); }
    } catch (e) { ctx.fail(e); } finally { ctx.setBusy(false); ctx.repaint(); ctx.changed(); }
    if (!done.length) return;
    offerUndo(`${fmtNum(done.length)} foto di grup ini dibuang`, done, {
      busyText: ctx.busyText,
      // Only photos still on Buang: one changed by hand afterwards keeps that choice.
      stillIds: (ids) => ids.filter((uid) => ctx.decisionOf(d.id, uid) === "discard"),
      run: (ids) => { restore(d.id, ids, before).catch(ctx.fail); },
    });
    if (done.length === todo.length) ctx.next(); // a failed save keeps the group on screen
  };
}
