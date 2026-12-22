// Review grid filters (D-065): Jenis as a segment control (Semua/Foto/Video) and Tanggal as a
// dropdown (all, one year, undated, or a month range), plus Perangkat once a category holds more
// than one device. Values go to /order as kind/from/to/undated/device.
import { el } from "/static/core/api.js";
import { fmtNum } from "/static/core/format.js";
import { toast } from "/static/components/toast.js";
import { onClick } from "/static/core/keys.js";

export const KINDS = [["all", "Semua"], ["photo", "Foto"], ["video", "Video"]];
export const NO_FILTER = { kind: "all", from: "", to: "", undated: false, device: "" };
const MONTH = /^\d{4}-(0[1-9]|1[0-2])$/;
const RANGE_PICK = "__range";

// A stored or typed value that is safe to send; a year or "Tanpa tanggal" that no longer exists
// in this category falls back to "Semua".
export function cleanFilter(v, years = null) {
  const out = { ...NO_FILTER };
  if (!v || typeof v !== "object") return out;
  if (KINDS.some(([k]) => k === v.kind)) out.kind = v.kind;
  if (typeof v.device === "string") out.device = v.device;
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

export function isFiltered(v) { return v.kind !== "all" || v.undated || Boolean(v.from || v.to || v.device); }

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

  const deviceSel = el("select", { class: "toolbar-select toolbar-device", "aria-label": "Perangkat", hidden: true, onchange: (e) => {
    cur = { ...cur, device: e.target.value };
    e.target.blur();
    paint();
    onChange(cur);
  } });
  let devices = null; // null until setDevices: a saved device is kept (not validated) until then

  function paintDevice() {
    const known = devices || (cur.device ? [{ device: cur.device }] : []);
    deviceSel.replaceChildren(el("option", { value: "" }, "Semua perangkat"),
      ...known.map((d) => el("option", { value: d.device }, d.count == null ? d.device : `${d.device} (${fmtNum(d.count)})`)));
    deviceSel.value = cur.device;
    deviceSel.hidden = known.length < 2 && !cur.device;
    deviceSel.classList.toggle("is-filtered", Boolean(cur.device));
  }

  // Enter applies, Escape cancels (the global keys ignore typing in inputs and selects).
  const rangeKeys = (e) => {
    if (e.key === "Enter") { e.preventDefault(); apply(); } else if (e.key === "Escape") { e.preventDefault(); cancelRange(); }
  };
  // Month + year dropdowns (Firefox shows <input type="month"> as a blank text box).
  const fromIn = monthPicker("Dari", "01", rangeKeys);
  const toIn = monthPicker("Sampai", "12", rangeKeys);
  function openRange() {
    const ys = yearChoices(data, cur);
    fromIn.setYears(ys); toIn.setYears(ys);
    rangeBox.hidden = false; editBtn.hidden = true; fromIn.value = cur.from; toIn.value = cur.to; fromIn.focus();
  }
  function cancelRange() { rangeBox.hidden = true; paint(); }
  // An active range is already selected in the dropdown, so it needs its own way back in.
  const editBtn = el("button", { type: "button", class: "btn btn-ghost", hidden: true, onclick: onClick(openRange) }, "Ubah");
  const apply = () => {
    if (fromIn.missingYear || toIn.missingYear) { toast("Pilih tahunnya juga.", { kind: "error" }); return; }
    if (!fromIn.value && !toIn.value) { toast("Pilih tahun awal atau tahun akhir."); return; }
    if (fromIn.value && toIn.value && fromIn.value > toIn.value) { toast("Bulan awal tidak boleh sesudah bulan akhir.", { kind: "error" }); return; }
    cur = { ...cur, from: fromIn.value, to: toIn.value, undated: false };
    rangeBox.hidden = true;
    paint();
    onChange(cur);
  };
  const rangeBox = el("span", { class: "grid-range", hidden: true },
    fromIn.el, toIn.el,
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
    const rangeText = picked === RANGE_PICK ? `${monthText(cur.from) || "…"} sampai ${monthText(cur.to) || "…"}` : "Atur rentang…";
    opts.push(el("option", { value: RANGE_PICK }, rangeText));
    dateSel.replaceChildren(...opts);
    dateSel.value = picked;
    dateSel.classList.toggle("is-filtered", picked !== "all");
    editBtn.hidden = picked !== RANGE_PICK || !rangeBox.hidden;
  }

  function paint() {
    for (const b of kindBtns) b.setAttribute("aria-pressed", String(b.dataset.value === cur.kind));
    paintDate();
    paintDevice();
  }
  paint();

  return {
    el: el("span", { class: "toolbar-filters" }, kindSeg, dateSel, editBtn, rangeBox, deviceSel),
    isActive: () => isFiltered(cur),
    get value() { return cur; },
    setValue(v) { cur = cleanFilter(v, data); paint(); },
    // Resolves a saved device that no longer has photos here back to "Semua perangkat".
    setDevices(list) {
      devices = list;
      const gone = Boolean(cur.device) && !list.some((d) => d.device === cur.device);
      if (gone) cur = { ...cur, device: "" };
      paint();
      return gone;
    },
    setYears(y) { data = y; const was = cur; cur = cleanFilter(cur, data); paint(); return was !== cur && JSON.stringify(was) !== JSON.stringify(cur); },
  };
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"];

// "2023-03" -> "Mar 2023"
function monthText(v) { return v ? `${MONTHS[Number(v.slice(5, 7)) - 1]} ${v.slice(0, 4)}` : ""; }

// Years to offer in the range pickers: the category's years plus any in the current range, newest first.
function yearChoices(data, v) {
  const set = new Set((data ? data.years : []).map((r) => String(r.year)));
  for (const m of [v.from, v.to]) if (m) set.add(m.slice(0, 4));
  return [...set].sort().reverse();
}

// "Dari [bulan] [tahun]". value is "YYYY-MM" or "" (no year); a year without a month means
// `blankMonth` ("01" for Dari, "12" for Sampai), so picking only a year covers the whole year.
function monthPicker(label, blankMonth, onkeydown) {
  const month = el("select", { class: "toolbar-select", "aria-label": `${label} bulan`, onkeydown },
    el("option", { value: "" }, "Bulan"), ...MONTHS.map((m, i) => el("option", { value: String(i + 1).padStart(2, "0") }, m)));
  const year = el("select", { class: "toolbar-select", "aria-label": `${label} tahun`, onkeydown });
  const setYears = (ys) => {
    const keep = year.value;
    year.replaceChildren(el("option", { value: "" }, "Tahun"), ...ys.map((y) => el("option", { value: y }, y)));
    year.value = ys.includes(keep) ? keep : "";
  };
  setYears([]);
  return {
    el: el("label", {}, `${label} `, month, year),
    setYears,
    focus: () => month.focus(),
    get missingYear() { return Boolean(month.value) && !year.value; },
    get value() { return year.value ? `${year.value}-${month.value || blankMonth}` : ""; },
    set value(v) {
      const ok = typeof v === "string" && MONTH.test(v);
      year.value = ok ? v.slice(0, 4) : "";
      month.value = ok ? v.slice(5, 7) : "";
    },
  };
}
