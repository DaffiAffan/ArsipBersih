// Review grid filters (D-065): Jenis as a segment control (Semua/Foto/Video) and Tanggal as a
// dropdown (all, one year, undated, or a month range). Values go to /order as kind/from/to/undated.
import { el } from "/static/core/api.js";
import { fmtNum } from "/static/core/format.js";
import { toast } from "/static/components/toast.js";
import { onClick } from "/static/core/keys.js";

export const KINDS = [["all", "Semua"], ["photo", "Foto"], ["video", "Video"]];
export const NO_FILTER = { kind: "all", from: "", to: "", undated: false };
const MONTH = /^\d{4}-(0[1-9]|1[0-2])$/;
const RANGE_PICK = "__range";

// A stored or typed value that is safe to send; a year or "Tanpa tanggal" that no longer exists
// in this category falls back to "Semua".
export function cleanFilter(v, years = null) {
  const out = { ...NO_FILTER };
  if (!v || typeof v !== "object") return out;
  if (KINDS.some(([k]) => k === v.kind)) out.kind = v.kind;
  if (v.undated === true) out.undated = true;
  else {
    if (typeof v.from === "string" && MONTH.test(v.from)) out.from = v.from;
    if (typeof v.to === "string" && MONTH.test(v.to)) out.to = v.to;
    if (out.from && out.to && out.from > out.to) { out.from = ""; out.to = ""; }
  }
  if (years) {
    if (out.undated && !years.undated) out.undated = false;
    const y = yearOf(out);
    if (y && !years.years.some((r) => r.year === y)) { out.from = ""; out.to = ""; }
  }
  return out;
}

// "2023" when the value is exactly January to December of one year, else "".
function yearOf(v) {
  return v.from && v.from.endsWith("-01") && v.to && v.to === `${v.from.slice(0, 4)}-12` ? v.from.slice(0, 4) : "";
}

export function isFiltered(v) { return v.kind !== "all" || v.undated || Boolean(v.from || v.to); }

// years: { years: [{year, count}], undated }; onChange(value) after every change by the owner.
// `years` stays null until setYears brings the real list: a saved year or "Tanpa tanggal" is kept
// (not validated) until then.
export function mountGridFilters({ years = null, value = NO_FILTER, onChange }) {
  let cur = cleanFilter(value, years);
  let data = years;

  const kindBtns = KINDS.map(([k, text]) => el("button", { type: "button", "data-value": k,
    onclick: onClick(() => { if (cur.kind !== k) { cur = { ...cur, kind: k }; rangeBox.hidden = true; paint(); onChange(cur); } }) }, text));
  const kindSeg = el("div", { class: "segment", role: "group", "aria-label": "Jenis" }, ...kindBtns);

  const dateSel = el("select", { class: "toolbar-select", "aria-label": "Tanggal", onchange: (e) => {
    const v = e.target.value;
    e.target.blur(); // keys (S/D/A) go back to the grid
    if (v === RANGE_PICK) { openRange(); return; }
    rangeBox.hidden = true;
    if (v === "all") cur = { ...cur, from: "", to: "", undated: false };
    else if (v === "undated") cur = { ...cur, from: "", to: "", undated: true };
    else cur = { ...cur, from: `${v}-01`, to: `${v}-12`, undated: false };
    paint();
    onChange(cur);
  } });

  // Enter applies, Escape cancels (the global keys ignore typing in inputs).
  const rangeKeys = (e) => {
    if (e.key === "Enter") { e.preventDefault(); apply(); } else if (e.key === "Escape") { e.preventDefault(); cancelRange(); }
  };
  const fromIn = el("input", { type: "month", class: "toolbar-select", "aria-label": "Dari bulan", onkeydown: rangeKeys });
  const toIn = el("input", { type: "month", class: "toolbar-select", "aria-label": "Sampai bulan", onkeydown: rangeKeys });
  function openRange() { rangeBox.hidden = false; editBtn.hidden = true; fromIn.value = cur.from; toIn.value = cur.to; fromIn.focus(); }
  function cancelRange() { rangeBox.hidden = true; paint(); }
  // An active range is already selected in the dropdown, so it needs its own way back in.
  const editBtn = el("button", { type: "button", class: "btn btn-ghost", hidden: true, onclick: onClick(openRange) }, "Ubah");
  const apply = () => {
    if (!fromIn.value && !toIn.value) { toast("Isi bulan awal atau bulan akhir."); return; }
    if (fromIn.value && toIn.value && fromIn.value > toIn.value) { toast("Bulan awal tidak boleh sesudah bulan akhir.", { kind: "error" }); return; }
    cur = { ...cur, from: fromIn.value, to: toIn.value, undated: false };
    rangeBox.hidden = true;
    paint();
    onChange(cur);
  };
  const rangeBox = el("span", { class: "grid-range", hidden: true },
    el("label", {}, "Dari ", fromIn), el("label", {}, "Sampai ", toIn),
    el("button", { type: "button", class: "btn btn-secondary", onclick: onClick(apply) }, "Pakai"),
    el("button", { type: "button", class: "btn btn-ghost", onclick: onClick(cancelRange) }, "Batal"));

  function paintDate() {
    const picked = cur.undated ? "undated" : !cur.from && !cur.to ? "all" : yearOf(cur) || RANGE_PICK;
    const known = data || { years: [], undated: 0 };
    const opts = [el("option", { value: "all" }, "Semua tanggal"),
      ...known.years.map((r) => el("option", { value: r.year }, `${r.year} (${fmtNum(r.count)})`)),
      ...(known.undated ? [el("option", { value: "undated" }, `Tanpa tanggal (${fmtNum(known.undated)})`)] : [])];
    // years not loaded yet: show the saved choice without counts
    if (!data && picked === "undated") opts.push(el("option", { value: "undated" }, "Tanpa tanggal"));
    else if (!data && picked !== "all" && picked !== RANGE_PICK) opts.push(el("option", { value: picked }, picked));
    const rangeText = picked === RANGE_PICK ? `Rentang ${cur.from || "…"} sampai ${cur.to || "…"}` : "Atur rentang…";
    opts.push(el("option", { value: RANGE_PICK }, rangeText));
    dateSel.replaceChildren(...opts);
    dateSel.value = picked;
    dateSel.classList.toggle("is-filtered", picked !== "all");
    editBtn.hidden = picked !== RANGE_PICK || !rangeBox.hidden;
  }

  function paint() {
    for (const b of kindBtns) b.setAttribute("aria-pressed", String(b.dataset.value === cur.kind));
    paintDate();
  }
  paint();

  return {
    el: el("span", { class: "toolbar-filters" }, kindSeg, dateSel, editBtn, rangeBox),
    isActive: () => isFiltered(cur),
    get value() { return cur; },
    setValue(v) { cur = cleanFilter(v, data); paint(); },
    setYears(y) { data = y; const was = cur; cur = cleanFilter(cur, data); paint(); return was !== cur && JSON.stringify(was) !== JSON.stringify(cur); },
  };
}
