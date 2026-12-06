/* BondCert dashboard. Dependency-free. All text is inserted with textContent (no innerHTML),
   so nothing returned by the API can inject markup. */
"use strict";

const $ = (id) => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";
const state = { samples: [], req: null, curve: null, last: null, timer: null };

// ------------------------------------------------------------------ helpers
function svgEl(tag, attrs, text) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  if (text !== undefined) e.textContent = text;
  return e;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
function setMsg(text, err) { const m = $("msg"); m.textContent = text || ""; m.className = "msg" + (err ? " err" : ""); }
async function api(path, body) {
  const t0 = performance.now();
  const res = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  const data = await res.json();
  $("chip-latency").textContent = (performance.now() - t0).toFixed(0) + " ms round trip";
  if (!res.ok) {
    const e = new Error(data.message || data.error || "request failed");
    e.code = data.code; e.details = data;
    throw e;
  }
  return data;
}
function fmtInt(x) { return Number(x).toLocaleString("en-IN", { maximumFractionDigits: 0 }); }
function fmtMoney(s) {
  // s is a decimal string from the engine; add grouping without ever converting through float
  const neg = s.startsWith("-"); const [i, f] = (neg ? s.slice(1) : s).split(".");
  return (neg ? "-" : "") + i.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (f ? "." + f : "");
}
function scale(d0, d1, r0, r1) { return (v) => r0 + ((v - d0) / (d1 - d0 || 1)) * (r1 - r0); }
function ticks(lo, hi, n) {
  const span = hi - lo || 1, raw = span / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || raw;
  const out = []; for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(v);
  return out;
}
function frame(svg, W, H, m) { clear(svg); svg.setAttribute("viewBox", `0 0 ${W} ${H}`); return { W, H, m, x0: m.l, x1: W - m.r, y0: H - m.b, y1: m.t }; }
function axes(svg, f, xs, ys, xfmt, yfmt) {
  for (const v of ys.t) { const y = ys.s(v); svg.append(svgEl("line", { class: "grid", x1: f.x0, x2: f.x1, y1: y, y2: y }), svgEl("text", { x: f.x0 - 6, y: y + 4, "text-anchor": "end" }, yfmt(v))); }
  for (const v of xs.t) { const x = xs.s(v); svg.append(svgEl("line", { class: "grid", x1: x, x2: x, y1: f.y0, y2: f.y1 }), svgEl("text", { x, y: f.y0 + 16, "text-anchor": "middle" }, xfmt(v))); }
  svg.append(svgEl("line", { class: "axis", x1: f.x0, x2: f.x1, y1: f.y0, y2: f.y0 }));
}
function path(xs, ys, X, Y) { return xs.map((x, i) => (i ? "L" : "M") + X(x).toFixed(1) + " " + Y(ys[i]).toFixed(1)).join(""); }
function row(label, value, cls) { const d = document.createElement("div"); d.className = "stat " + (cls || ""); const s = document.createElement("small"); s.textContent = label; const b = document.createElement("b"); b.textContent = value; d.append(s, b); return d; }
function currentReq() { return state.req; }
function withYield(req, ypct) { return { ...req, yield_pct: String(ypct) }; }
function ordinal(iso) { return Date.UTC(+iso.slice(0, 4), +iso.slice(5, 7) - 1, +iso.slice(8, 10)) / 864e5; }

// ------------------------------------------------------------------ certificate card
function renderCert(r) {
  state.last = r;
  const p = r.prices, c = r.certificate;
  $("p-dirty").textContent = fmtMoney(p.dirty_amount);
  $("p-acc").textContent = fmtMoney(p.accrued_amount);
  $("p-clean").textContent = fmtMoney(p.clean_amount) + " " + p.currency;
  $("q-dirty").textContent = p.dirty_per100; $("q-clean").textContent = p.clean_per100; $("q-acc").textContent = p.accrued_per100;
  const t = $("tier"); t.textContent = c.tier; t.className = "tier " + c.tier;
  $("tier-why").textContent = c.tier_meaning + (c.interval_bits ? ` (${c.interval_bits}-bit interval)` : "") +
    (c.float_rel_error_bound ? ` · proven relative error ≤ ${c.float_rel_error_bound.toExponential(2)}` : "");
  $("h-id").textContent = c.certificate_id;
  $("h-in").textContent = c.input_sha256; $("h-out").textContent = c.result_sha256;
  const k = r.risk, a = r.accrual;
  const facts = [["Modified duration", k.modified_duration.toFixed(4) + " y"], ["Macaulay duration", k.macaulay_duration_years.toFixed(4) + " y"],
    ["Convexity", k.convexity.toFixed(3)], ["DV01 (per 1bp)", k.dv01_amount.toFixed(2)], ["Days accrued", String(a.days_accrued)],
    ["Next coupon", a.next_scheduled_date], ["Day count", c.conventions.day_count], ["Business day", c.conventions.business_day]];
  const dl = $("facts"); clear(dl);
  for (const [n, v] of facts) { const d = document.createElement("div"); const dt = document.createElement("dt"); dt.textContent = n; const dd = document.createElement("dd"); dd.textContent = v; d.append(dt, dd); dl.append(d); }
  const w = c.warnings && c.warnings.length ? "⚠ " + c.warnings.join(" · ") : "";
  if (w) setMsg(w, false);
  renderWaterfall(r);
  if (state.curve) renderPY(parseFloat(r.yield_pct));
}
async function verifyOracle() {
  $("h-oracle").textContent = "checking…";
  try {
    const r = await api("/v1/price?verify=true", currentReq());
    const o = r.certificate.oracle || r.oracle;
    $("h-oracle").textContent = o ? `${o.status} (${o.oracle_digits}-digit direct power formula)` : "n/a";
  } catch (e) { $("h-oracle").textContent = "error: " + e.message; }
}

// ------------------------------------------------------------------ waterfall
function renderWaterfall(r) {
  const svg = $("svg-wf"), cf = r.cashflows;
  const f = frame(svg, 760, 260, { l: 72, r: 12, t: 12, b: 34 });
  let cum = 0; const bars = cf.map((c) => { const b = { lo: cum, hi: cum + c.pv_float, c }; cum += c.pv_float; return b; });
  const Y = scale(0, cum, f.y0, f.y1), n = bars.length, bw = (f.x1 - f.x0) / (n + 1);
  const yt = ticks(0, cum, 4);
  axes(svg, f, { t: [], s: () => 0 }, { t: yt, s: Y }, () => "", (v) => fmtInt(v));
  const defs = svgEl("defs"); const pat = svgEl("pattern", { id: "hatch", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" });
  pat.append(svgEl("rect", { width: 6, height: 6, fill: "#ffb454", opacity: 0.25 }), svgEl("line", { x1: 0, y1: 0, x2: 0, y2: 6, stroke: "#ffb454", "stroke-width": 2 }));
  defs.append(pat); svg.append(defs);
  bars.forEach((b, i) => {
    const x = f.x0 + i * bw + bw * 0.12, w = Math.max(1.2, bw * 0.76);
    const last = b.c.kind !== "coupon";
    const g = svgEl("rect", { x, y: Y(b.hi), width: w, height: Math.max(0.8, Y(b.lo) - Y(b.hi)), rx: 1.5, fill: last ? "#6cb6ff" : "#7CFFB2", opacity: 0.85 });
    const tt = svgEl("title", {}, `${b.c.kind} ${b.c.scheduled_date}${b.c.shifted ? " → paid " + b.c.pay_date : ""}\namount ${b.c.amount}\nPV ${b.c.pv_float.toFixed(2)}`);
    g.append(tt); svg.append(g);
    if (b.c.shifted) svg.append(svgEl("rect", { x, y: Y(b.hi), width: w, height: Math.max(0.8, Y(b.lo) - Y(b.hi)), fill: "url(#hatch)", stroke: "#ffb454", "stroke-width": 0.8 }));
    if (n <= 14 || i % Math.ceil(n / 8) === 0) svg.append(svgEl("text", { x: x + w / 2, y: f.y0 + 16, "text-anchor": "middle" }, b.c.scheduled_date.slice(2, 7)));
  });
  svg.append(svgEl("text", { x: f.x0 + 8, y: f.y1 + 10, style: "fill:#7CFFB2" }, "Σ PV = " + fmtInt(cum) + "  (= dirty price)"));
}

// ------------------------------------------------------------------ price–yield with draggable marker
async function loadCurve() {
  const r = await api("/v1/chart/price-yield", currentReq());
  state.curve = r; renderPY(+state.req.yield_pct);
}
function interp(xs, ys, x) {
  if (x <= xs[0]) return ys[0]; if (x >= xs[xs.length - 1]) return ys[ys.length - 1];
  let lo = 0, hi = xs.length - 1; while (hi - lo > 1) { const m = (lo + hi) >> 1; if (xs[m] <= x) lo = m; else hi = m; }
  return ys[lo] + ((ys[hi] - ys[lo]) * (x - xs[lo])) / (xs[hi] - xs[lo]);
}
function renderPY(y0) {
  const c = state.curve; if (!c) return;
  const svg = $("svg-py"), f = frame(svg, 760, 300, { l: 72, r: 14, t: 14, b: 34 });
  const xs = c.yields_pct, ys = c.dirty_amount, face = c.face;
  // When the engine has priced exactly this yield, use its certified numbers; while dragging, estimate from the curve.
  const exact = state.last && Math.abs(parseFloat(state.last.yield_pct) - y0) < 1e-9;
  let P0 = interp(xs, ys, y0), D, C;
  if (exact) { P0 = state.last.risk.dirty_float; D = state.last.risk.modified_duration; C = state.last.risk.convexity; }
  else {
    const h = xs[1] - xs[0], pm = interp(xs, ys, y0 - h), pp = interp(xs, ys, y0 + h), hh = h / 100;
    D = -(pp - pm) / (2 * hh * P0); C = (pp + pm - 2 * P0) / (hh * hh * P0);
  }
  const A = { modified_duration: D, convexity: C };
  const dur = (dy) => P0 * (1 - D * dy);
  const cvx = (dy) => P0 * (1 - D * dy + 0.5 * C * dy * dy);
  const X = scale(xs[0], xs[xs.length - 1], f.x0, f.x1);
  const lo = Math.min(...ys), hi = Math.max(...ys), Y = scale(lo, hi, f.y0, f.y1);
  axes(svg, f, { t: ticks(xs[0], xs[xs.length - 1], 8), s: X }, { t: ticks(lo, hi, 5), s: Y }, (v) => v.toFixed(0) + "%", (v) => fmtInt(v));
  svg.append(svgEl("path", { d: path(xs, ys, X, Y), fill: "none", stroke: "#e8ecf3", "stroke-width": 2.4 }));
  const dy = xs.map((x) => (x - y0) / 100);
  const inside = (v) => v >= lo - (hi - lo) * 0.04 && v <= hi + (hi - lo) * 0.04;
  const segment = (fn) => { const px = [], py = []; xs.forEach((x, i) => { const v = fn(dy[i]); if (inside(v)) { px.push(x); py.push(v); } }); return path(px, py, X, Y); };
  svg.append(svgEl("path", { d: segment(dur), fill: "none", stroke: "#ffb454", "stroke-width": 1.5, "stroke-dasharray": "5 4" }));
  svg.append(svgEl("path", { d: segment(cvx), fill: "none", stroke: "#b794f6", "stroke-width": 1.8 }));
  const mx = X(y0), my = Y(P0);
  svg.append(svgEl("line", { x1: mx, x2: mx, y1: f.y0, y2: f.y1, stroke: "#7CFFB2", "stroke-dasharray": "3 4", opacity: 0.6 }));
  const knob = svgEl("circle", { class: "drag", cx: mx, cy: my, r: 8, fill: "#7CFFB2", stroke: "#0b0e14", "stroke-width": 2 }); svg.append(knob);
  svg.append(svgEl("text", { x: Math.min(mx + 12, f.x1 - 150), y: Math.max(my - 12, f.y1 + 12) }, exact ? `y ${y0.toFixed(2)}%  dirty ${state.last.prices.dirty_per100} (certified)` : `y ${y0.toFixed(2)}%  dirty ≈ ${(P0 / face * 100).toFixed(4)}`));
  const hit = svgEl("rect", { x: f.x0, y: f.y1, width: f.x1 - f.x0, height: f.y0 - f.y1, fill: "transparent", class: "drag" });
  svg.append(hit);
  const move = (ev) => {
    const r = svg.getBoundingClientRect(), px = ((ev.clientX - r.left) / r.width) * 760;
    const y = xs[0] + ((px - f.x0) / (f.x1 - f.x0)) * (xs[xs.length - 1] - xs[0]);
    setYield(Math.max(xs[0], Math.min(xs[xs.length - 1], y)), false);
  };
  hit.addEventListener("pointerdown", (ev) => { hit.setPointerCapture(ev.pointerId); move(ev); hit.onpointermove = move; });
  hit.addEventListener("pointerup", () => { hit.onpointermove = null; });
  const g = (dyb) => (cvx(dyb) - P0) / face * 100;
  $("lg-py").textContent = "";
  const items = [["#e8ecf3", "exact price curve"], ["#ffb454", "duration only"], ["#b794f6", "duration + convexity"]];
  for (const [col, name] of items) { const s = document.createElement("span"); const i = document.createElement("i"); i.style.background = col; s.append(i, name); $("lg-py").append(s); }
  const s2 = document.createElement("span"); s2.textContent = `convexity gain at +100bp: ${(0.5 * A.convexity * P0 * 1e-4 / face * 100).toFixed(4)} per 100`; $("lg-py").append(s2);
  void g;
}
function setYield(y, immediate) {
  const txt = y.toFixed(2);
  $("in-yield").value = txt; $("rng-yield").value = String(Math.min(30, Math.max(0, y)));
  state.req = withYield(state.req, txt);
  renderPY(+txt);
  clearTimeout(state.timer);
  state.timer = setTimeout(priceNow, immediate ? 0 : 140);
}

// ------------------------------------------------------------------ time machine
async function loadTimeline() {
  const r = await api("/v1/chart/timeline", currentReq());
  const svg = $("svg-tm"), f = frame(svg, 760, 290, { l: 52, r: 14, t: 30, b: 34 });
  const xs = r.dates.map(ordinal), X = scale(xs[0], xs[xs.length - 1], f.x0, f.x1);
  const all = r.dirty_per100.concat(r.clean_per100); let lo = Math.min(...all), hi = Math.max(...all);
  const pad = (hi - lo) * 0.08 || 0.5; lo -= pad; hi += pad;
  const Y = scale(lo, hi, f.y0, f.y1);
  axes(svg, f, { t: ticks(xs[0], xs[xs.length - 1], 6), s: X }, { t: ticks(lo, hi, 5), s: Y },
    (v) => new Date(v * 864e5).toISOString().slice(0, 7), (v) => v.toFixed(2));
  const area = path(xs, r.dirty_per100, X, Y) + `L${X(xs[xs.length - 1])} ${Y(lo)}L${X(xs[0])} ${Y(lo)}Z`;
  svg.append(svgEl("path", { d: area, fill: "#b794f6", opacity: 0.08 }));
  for (const d of r.record_dates) { const x = X(ordinal(d)); if (x >= f.x0 && x <= f.x1) svg.append(svgEl("line", { x1: x, x2: x, y1: f.y1, y2: f.y0, stroke: "#6cb6ff", "stroke-dasharray": "2 4" })); }
  for (const d of r.coupon_dates) { const x = X(ordinal(d)); if (x >= f.x0 && x <= f.x1) svg.append(svgEl("line", { x1: x, x2: x, y1: f.y1, y2: f.y0, stroke: "#7CFFB2", opacity: 0.5 })); }
  svg.append(svgEl("path", { d: path(xs, r.clean_per100, X, Y), fill: "none", stroke: "#7CFFB2", "stroke-width": 2 }));
  svg.append(svgEl("path", { d: path(xs, r.dirty_per100, X, Y), fill: "none", stroke: "#e8ecf3", "stroke-width": 2 }));
  for (const s of r.shifted_payments) { const x = X(ordinal(s.paid)); if (x >= f.x0 && x <= f.x1) { const d = svgEl("path", { d: `M${x} ${f.y0 - 12}l6 6l-6 6l-6 -6z`, fill: "#ffb454" }); d.append(svgEl("title", {}, `scheduled ${s.scheduled} → paid ${s.paid}`)); svg.append(d); } }
  svg.append(svgEl("text", { x: f.x0 + 6, y: 14, style: "fill:#e8ecf3" }, "— dirty"), svgEl("text", { x: f.x0 + 70, y: 14, style: "fill:#7CFFB2" }, "— clean"),
    svgEl("text", { x: f.x0 + 134, y: 14, style: "fill:#6cb6ff" }, "┆ record date"), svgEl("text", { x: f.x0 + 240, y: 14, style: "fill:#ffb454" }, "◆ holiday shift"));
}

// ------------------------------------------------------------------ demand
async function loadDemand() {
  const r = await api("/v1/demand", {});
  const st = $("dm-stats"); clear(st);
  const ci = (a) => `[${a[0].toFixed(1)}, ${a[1].toFixed(1)}]`;
  st.append(row("Elasticity (global)", r.elasticity_global.toFixed(2), ""), row("95% CI", ci(r.elasticity_global_ci95), ""),
    row("Elasticity at reference", r.elasticity_at_reference.toFixed(2), ""), row("Cutoff price", r.cutoff_price.toFixed(4), "ok"),
    row("Coverage", (r.coverage_at_reference * 100).toFixed(0) + "%  " + r.book_status, r.book_status === "COVERED" ? "ok" : "bad"));
  const svg = $("svg-dm"), f = frame(svg, 760, 280, { l: 56, r: 14, t: 14, b: 38 });
  const q = r.demand_curve.quantity.map((v) => v / 1e6), p = r.demand_curve.price;
  const X = scale(0, Math.max(...q), f.x0, f.x1), Y = scale(Math.min(...p), Math.max(...p), f.y0, f.y1);
  axes(svg, f, { t: ticks(0, Math.max(...q), 6), s: X }, { t: ticks(Math.min(...p), Math.max(...p), 5), s: Y }, (v) => fmtInt(v) + "M", (v) => v.toFixed(1));
  svg.append(svgEl("path", { d: path(q, p, X, Y), fill: "none", stroke: "#e8ecf3", "stroke-width": 2.2 }));
  const fq = r.fit_grid.quantity.map((v) => v / 1e6);
  r.fit_grid.price.forEach((pv, i) => svg.append(svgEl("circle", { cx: X(fq[i]), cy: Y(pv), r: 2.6, fill: "#b794f6" })));
  const iss = X(r.issue_size / 1e6), cy = Y(r.cutoff_price);
  svg.append(svgEl("line", { x1: iss, x2: iss, y1: f.y1, y2: f.y0, stroke: "#ffb454", "stroke-dasharray": "4 4" }),
    svgEl("line", { x1: f.x0, x2: f.x1, y1: cy, y2: cy, stroke: "#7CFFB2", "stroke-dasharray": "4 4" }),
    svgEl("text", { x: iss + 4, y: f.y1 + 10, style: "fill:#ffb454" }, "issue size"), svgEl("text", { x: f.x0 + 6, y: cy - 5, style: "fill:#7CFFB2" }, "cutoff"),
    svgEl("text", { x: (f.x0 + f.x1) / 2, y: f.y0 + 32, "text-anchor": "middle" }, "cumulative quantity demanded (millions)"));
}

// ------------------------------------------------------------------ constraint lab
const PRESETS = [
  ["Day count → ACT/365F", { terms: { day_count: "ACT_365F" } }],
  ["Disable holiday shifts", { terms: { business_day: "NONE" } }],
  ["Yield +100 bp", null],
  ["Coupon rate −1%", null],
  ["Ex-coupon window 15 days", { terms: { ex_coupon_days: 15 } }],
  ["Settle 30 days later", null],
];
function setupPresets() {
  const box = $("presets");
  for (const [name, patch] of PRESETS) {
    const b = document.createElement("button"); b.textContent = name;
    b.addEventListener("click", () => {
      let p = patch;
      const r = currentReq();
      if (name.startsWith("Yield")) p = { yield_pct: (parseFloat(r.yield_pct) + 1).toFixed(2) };
      if (name.startsWith("Coupon") && r.terms.coupon.rate_pct) p = { terms: { coupon: { rate_pct: (parseFloat(r.terms.coupon.rate_pct) - 1).toFixed(2) } } };
      if (name.startsWith("Settle")) { const d = new Date(ordinal(r.settlement) * 864e5 + 30 * 864e5); while ([0, 6].includes(d.getUTCDay())) d.setUTCDate(d.getUTCDate() + 1); p = { settlement: d.toISOString().slice(0, 10) }; }
      $("ta-patch").value = JSON.stringify(p); runLab();
    });
    box.append(b);
  }
}
async function runLab() {
  const out = $("lab-out"); clear(out);
  let patch; try { patch = JSON.parse($("ta-patch").value); } catch (e) { out.textContent = "Patch is not valid JSON: " + e.message; return; }
  try {
    const r = await api("/v1/lab/diff", { request: currentReq(), patch });
    const note = document.createElement("p"); note.className = "hint";
    note.textContent = r.changed.length ? `${r.changed.length} fields changed` + (r.cashflows_changed ? " · the cash-flow schedule itself changed" : " · cash-flow schedule unchanged") : "Nothing changed.";
    out.append(note);
    if (r.changed.length) {
      const t = document.createElement("table"); const th = document.createElement("tr");
      for (const h of ["field", "before", "after", "Δ"]) { const c = document.createElement("th"); c.textContent = h; th.append(c); }
      t.append(th);
      for (const c of r.changed.slice(0, 40)) {
        const tr = document.createElement("tr"); const cells = [c.field, String(c.before), String(c.after), c.delta === undefined ? "" : (c.delta > 0 ? "+" : "") + c.delta.toPrecision(5)];
        cells.forEach((v, i) => { const td = document.createElement("td"); td.textContent = v; if (i) td.className = "num"; if (i === 3 && v) td.className += c.delta > 0 ? " pos" : " neg"; tr.append(td); });
        t.append(tr);
      }
      out.append(t);
    }
  } catch (e) { out.textContent = "Rejected: " + e.message + (e.code ? " [" + e.code + "]" : ""); }
}

// ------------------------------------------------------------------ audit & bench
async function runAudit() {
  const box = $("score"); clear(box); box.append(row("running", "…", ""));
  try {
    const a = await api("/v1/audit?n=400&seed=" + Math.floor(Math.random() * 1e6));
    clear(box);
    box.append(row("bonds priced", String(a.priced), ""), row("oracle agreement", `${a.agree}/${a.priced}`, a.pass ? "ok" : "bad"),
      row("disagreements", String(a.disagree), a.disagree ? "bad" : "ok"), row("error bound held", a.bound_holds ? "yes" : "NO", a.bound_holds ? "ok" : "bad"),
      row("worst actual/bound", a.max_error_ratio.toFixed(3), ""), row("tiers", Object.entries(a.tiers).map(([k, v]) => k + " " + v).join(" · "), ""),
      row("escalated to intervals", (a.escalation_rate * 100).toFixed(0) + "%", ""), row("wall time", a.seconds.toFixed(2) + " s", ""));
    const chip = $("chip-audit"); chip.textContent = a.pass ? `audit ✓ ${a.agree}/${a.priced}` : "audit ✗"; chip.className = "chip " + (a.pass ? "ok" : "bad");
  } catch (e) { clear(box); box.append(row("audit failed", e.message, "bad")); }
}
async function runBench() {
  const box = $("score"); clear(box); box.append(row("running", "…", ""));
  try {
    const b = await api("/v1/bench");
    clear(box);
    box.append(row("single p50", (b.single_request.p50_us / 1000).toFixed(2) + " ms", "ok"), row("single p95", (b.single_request.p95_us / 1000).toFixed(2) + " ms", ""),
      row("single p99", (b.single_request.p99_us / 1000).toFixed(2) + " ms", ""), row("kernel throughput", fmtInt(b.kernel_bonds_per_s) + " bonds/s", "ok"),
      row("vs 80-digit oracle", b.speedup_vs_80digit_oracle.toFixed(0) + "× faster", ""), row("cores", String(b.environment.logical_cores), ""));
  } catch (e) { clear(box); box.append(row("benchmark failed", e.message, "bad")); }
}

// ------------------------------------------------------------------ main flow
async function priceNow() {
  try {
    const body = { ...state.req, dp_amount: parseInt($("sel-dp").value, 10) };
    const r = await api("/v1/price", body); setMsg(""); renderCert(r);
    $("h-oracle").textContent = "press “Price & certify” to verify";
  } catch (e) { setMsg(e.message + (e.code ? " [" + e.code + "]" : ""), true); }
}
async function fullRefresh() {
  $("ta-req").value = JSON.stringify(state.req, null, 2);
  $("in-settle").value = state.req.settlement;
  try {
    await priceNow(); await Promise.all([loadCurve(), loadTimeline()]);
    await verifyOracle();
  } catch (e) { setMsg(e.message + (e.code ? " [" + e.code + "]" : ""), true); }
}
async function pickBond(i) {
  state.req = JSON.parse(JSON.stringify(state.samples[i]));
  $("in-yield").value = state.req.yield_pct; $("rng-yield").value = state.req.yield_pct;
  await fullRefresh();
}
async function init() {
  setupPresets();
  try {
    const h = await api("/health"); $("chip-engine").textContent = h.engine || "engine ok";
    state.samples = await api("/v1/samples");
  } catch (e) { setMsg("Cannot reach the engine: " + e.message, true); return; }
  const sel = $("sel-bond");
  state.samples.forEach((s, i) => { const o = document.createElement("option"); o.value = String(i); o.textContent = s.terms.name; sel.append(o); });
  sel.addEventListener("change", () => pickBond(+sel.value));
  $("in-yield").addEventListener("change", () => { const y = parseFloat($("in-yield").value); if (Number.isFinite(y)) setYield(y, true); });
  $("rng-yield").addEventListener("input", () => setYield(parseFloat($("rng-yield").value), false));
  $("in-settle").addEventListener("change", () => { state.req.settlement = $("in-settle").value; fullRefresh(); });
  $("sel-dp").addEventListener("change", priceNow);
  $("btn-price").addEventListener("click", fullRefresh);
  $("btn-solve").addEventListener("click", async () => {
    const clean = $("in-clean").value.trim(); if (!clean) { setMsg("Enter a clean price per 100 first.", true); return; }
    try {
      const body = { ...state.req, price: { clean_per100: clean } }; delete body.yield_pct;
      const r = await api("/v1/yield", body); state.req = { ...state.req, yield_pct: r.yield_pct };
      $("in-yield").value = r.yield_pct; await fullRefresh();
      setMsg("Solved from clean price " + clean + ": yield " + r.yield_pct + "%, yield-to-worst " + r.yield_to_worst_pct + "% (bracket certified)");
    } catch (e) { setMsg(e.message + (e.code ? " [" + e.code + "]" : ""), true); }
  });
  $("btn-json").addEventListener("click", () => { try { state.req = JSON.parse($("ta-req").value); fullRefresh(); } catch (e) { setMsg("Invalid JSON: " + e.message, true); } });
  $("btn-lab").addEventListener("click", runLab);
  $("btn-audit").addEventListener("click", runAudit);
  $("btn-bench").addEventListener("click", runBench);
  await pickBond(0);
  loadDemand().catch((e) => setMsg("Demand panel: " + e.message, true));
}
document.addEventListener("DOMContentLoaded", init);
