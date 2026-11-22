// Tells the owner once when background training changed the AI model (Fase 1.6).
// Polls lightly while the tab is visible; never reloads the page or the grid.
import { api } from "/static/core/api.js";
import { load, save } from "/static/core/storage.js";
import { toast } from "/static/components/toast.js";

const KEY = "ai-notice-last-run";
const EVERY_MS = 20000;

async function check() {
  if (document.hidden) return;
  let run;
  try { run = await api("GET", "/api/latihan/latest"); } catch (_) { return; }
  if (!run) return;
  const last = load("local", KEY);
  save("local", KEY, run.id);
  if (last === null || last === run.id) return; // first visit: remember, don't announce old news
  if (run.outcome === "adopted") toast(`AI diperbarui: ${run.moved} foto pindah kategori`);
  else if (run.outcome === "held") toast("Ada model AI baru yang menunggu persetujuan di Latihan AI");
}

check();
setInterval(check, EVERY_MS);
