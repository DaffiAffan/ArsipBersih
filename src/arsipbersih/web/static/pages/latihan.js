// Latihan AI (Fase 1.6): active model, examples per group, history, held model, misrouted photos.
import { api, el } from "/static/core/api.js";
import { fmtNum, fmtTime } from "/static/core/format.js";
import { confirmDialog } from "/static/components/dialog.js";
import { toast } from "/static/components/toast.js";

const GROUP_NAMES = {
  identitas: "Identitas", keuangan: "Keuangan", kertas: "Kertas & catatan",
  grafis: "Grafis", layar: "Layar", lainnya: "Foto biasa",
};
const OUTCOMES = {
  adopted: "dipakai", rejected: "tidak dipakai", skipped: "belum bisa dilatih",
  held: "menunggu persetujuan", reverted: "dikembalikan",
};
const pct = (a, b) => (b ? `${Math.round((100 * a) / b)}%` : "-");
const headName = (h) => (h === "zeroshot" ? "bawaan" : h.replace("trained-v", "terlatih v"));

async function act(method, url, done) {
  try {
    const r = await api(method, url);
    toast(done(r));
    load();
  } catch (e) { toast(e.message, { kind: "error" }); }
}

function modelSection(d) {
  const a = d.active;
  const line = a
    ? el("p", {}, `Model aktif: ${headName(a.head)} · dilatih ${fmtTime(a.created_at)} · tebakan benar di soal uji `,
        el("strong", {}, pct(a.correct, a.total)), ` (${fmtNum(a.total)} foto), ${headName(a.baseline_head)}: ${pct(a.baseline_correct, a.total)}`)
    : el("p", {}, "Model aktif: bawaan (belum pernah dilatih).");
  const buttons = [];
  if (a) {
    buttons.push(el("button", { type: "button", class: "btn btn-secondary", onclick: async () => {
      const ok = await confirmDialog({
        title: "Kembalikan model sebelumnya?",
        body: ["Foto yang belum kamu sentuh bisa pindah kategori lagi. Penggantian model otomatis dijeda sampai kamu menekan Lanjutkan otomatis."],
        okLabel: "Kembalikan",
      });
      if (ok) act("POST", "/api/latihan/revert", (r) => `Model dikembalikan: ${fmtNum(r.moved)} foto pindah kategori`);
    } }, "Kembalikan model sebelumnya"));
  }
  if (d.paused) {
    buttons.push(el("button", { type: "button", class: "btn btn-secondary", onclick: () =>
      act("POST", "/api/latihan/resume", () => "Penggantian model otomatis berjalan lagi") }, "Lanjutkan otomatis"));
  }
  const held = d.held && el("div", { class: "latihan-held" },
    el("p", {}, `Model ${headName(d.held.version)} lebih baik di soal uji (${pct(d.held.correct_new, d.held.n_holdout)} vs ${pct(d.held.correct_active, d.held.n_holdout)}), tetapi akan memindah ${fmtNum(d.held.would_move)} foto ke kategori AI.`),
    el("button", { type: "button", class: "btn btn-primary", onclick: () =>
      act("POST", `/api/latihan/adopt/${d.held.id}`, (r) => `Model dipakai: ${fmtNum(r.moved)} foto pindah kategori`) }, "Pakai"));
  return el("section", { class: "latihan-section" },
    line,
    d.paused ? el("p", { class: "muted" }, "Penggantian model otomatis sedang dijeda.") : null,
    held || null,
    buttons.length ? el("div", { class: "latihan-actions" }, buttons) : null);
}

function countsSection(d) {
  const rows = d.groups.map((g) => {
    const n = d.counts[g] || 0;
    const done = n >= d.min_per_group;
    return el("div", { class: "latihan-bar-row" },
      el("span", { class: "latihan-bar-label" }, GROUP_NAMES[g] || g),
      el("span", { class: "latihan-bar", role: "img", "aria-label": `${n} dari ${d.min_per_group}` },
        el("span", { class: `latihan-bar-fill${done ? " is-done" : ""}`, style: `width:${Math.min(100, (100 * n) / d.min_per_group)}%` })),
      el("span", { class: "latihan-bar-num" }, `${fmtNum(n)}${done ? " ✓" : ""}`));
  });
  const ready = d.groups.filter((g) => (d.counts[g] || 0) >= d.min_per_group).length;
  const note = ready < 2
    ? `AI mulai belajar setelah ${d.min_per_group} contoh di 2 kelompok.`
    : `Latihan berikutnya: setelah ${fmtNum(d.next_in)} contoh baru lagi.`;
  return el("section", { class: "latihan-section" },
    el("h2", {}, "Contoh per kelompok"),
    el("p", { class: "muted" }, `Butuh ${d.min_per_group} contoh per kelompok untuk dilatih.`),
    el("div", { class: "latihan-bars" }, rows),
    el("p", {}, note));
}

function metricsSection(d) {
  const groups = Object.entries(d.metrics || {}).filter(([, m]) => m.n);
  if (!groups.length) return null;
  const f = (v) => (v == null ? "-" : `${Math.round(v * 100)}%`);
  return el("details", { class: "latihan-section" },
    el("summary", {}, "Akurasi per kelompok (model aktif)"),
    el("p", { class: "muted" }, "Angka ini bisa bias kalau kamu me-review dengan urutan \"Paling ragu dulu\"."),
    el("table", { class: "table" },
      el("thead", {}, el("tr", {}, el("th", {}, "Kelompok"), el("th", { class: "num" }, "Ketepatan"),
        el("th", { class: "num" }, "Daya tangkap"), el("th", { class: "num" }, "Contoh uji"))),
      el("tbody", {}, groups.map(([g, m]) => el("tr", {}, el("td", {}, GROUP_NAMES[g] || g),
        el("td", { class: "num" }, f(m.precision)), el("td", { class: "num" }, f(m.recall)),
        el("td", { class: "num" }, fmtNum(m.n)))))));
}

function historySection(d) {
  if (!d.runs.length) return null;
  return el("section", { class: "latihan-section" },
    el("h2", {}, "Riwayat latihan"),
    el("table", { class: "table" }, el("tbody", {}, d.runs.map((r) => el("tr", {},
      el("td", {}, fmtTime(r.created_at)),
      el("td", {}, r.version ? headName(r.version) : "-"),
      el("td", {}, OUTCOMES[r.outcome] || r.outcome),
      el("td", { class: "num" }, r.correct_new == null ? "" : `${pct(r.correct_new, r.n_holdout)} vs ${pct(r.correct_active, r.n_holdout)}`),
      el("td", { class: "num" }, r.moved ? `${fmtNum(r.moved)} foto pindah` : ""))))));
}

function misroutedSection(d) {
  const m = d.misrouted;
  if (!m.total) return null;
  return el("section", { class: "latihan-section" },
    el("h2", {}, "Sering nyasar ke \"Foto biasa\""),
    el("p", { class: "muted" }, `${fmtNum(m.total)} foto yang kamu koreksi ke Foto biasa lalu dibuang. Kalau isinya sejenis, mungkin perlu kategori baru.`),
    el("div", { class: "latihan-thumbs" }, m.items.map((it) => it.file_id
      ? el("img", { src: `/media/thumb/${it.file_id}`, alt: "", loading: "lazy", class: "latihan-thumb" })
      : el("span", { class: "latihan-thumb is-gone", title: "File sudah dihapus permanen" }))));
}

async function load() {
  const box = document.getElementById("latihan");
  try {
    const d = await api("GET", "/api/latihan");
    box.className = "";
    box.replaceChildren(...[modelSection(d), countsSection(d), metricsSection(d), historySection(d), misroutedSection(d)]
      .filter(Boolean));
  } catch (e) {
    box.textContent = e.message;
  }
}

load();
