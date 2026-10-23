"use strict";

const SERIES = [
  { key: "route-http", label: "Web (Route :80)", color: "--series-1" },
  { key: "nodeport-http", label: "NodePort HTTP :30080", color: "--series-2" },
  { key: "nodeport-tcp", label: "NodePort TCP :30400", color: "--series-3" },
];
// Timeline rows: the probe targets plus the stateful store's writes.
const TIMELINE_ROWS = [...SERIES, { key: "store-write", label: "Store writes :30500" }];
const EVENTS = {
  "store-failover": "Stateful: failover while writing",
  "store-failback": "Stateful: failback (catch-up)",
  failover: "Failover: stop MicroShift on Node 01",
  failback: "Failback: start MicroShift on Node 01",
  maintenance: "Both nodes restarted at once",
  "keepalived-stop": "Extra: keepalived stopped on Node 01",
  "link-loss": "Extra: Node 01 VIP NIC link down 20 s",
};
const STATUS_LABEL = { pass: "Pass", fail: "Fail", warn: "Warning", skip: "Skipped", info: "Info" };
const STATUS_ICON = { pass: "✓", fail: "✕", warn: "!", skip: "–", info: "i" };
const SVGNS = "http://www.w3.org/2000/svg";

let INDEX = { runs: [] };
let RUN = null;

const $ = (sel) => document.querySelector(sel);
const css = (name) => getComputedStyle($(".viz-root")).getPropertyValue(name).trim();

function el(tag, attrs = {}, text) {
  const isSvg = ["svg", "g", "line", "path", "rect", "circle", "text", "polyline"].includes(tag);
  const n = isSvg ? document.createElementNS(SVGNS, tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) n.setAttribute(k, v);
  }
  if (text !== undefined) n.textContent = text;
  return n;
}

function badge(status) {
  const b = el("span", { class: `badge ${status}` });
  b.append(el("span", { class: "ico", "aria-hidden": "true" }, STATUS_ICON[status] || "?"));
  b.append(document.createTextNode(STATUS_LABEL[status] || status));
  return b;
}

const fmt = (v, unit = "s") => (v === null || v === undefined ? "—" : `${Number(v).toFixed(2)} ${unit}`.trim());
const shortSha = (s) => (s ? s.slice(0, 7) : "local");

// ------------------------------------------------------------- tooltip

const tip = () => $("#tooltip");
function showTip(evt, head, rows) {
  const t = tip();
  t.replaceChildren(el("div", { class: "t-head" }, head));
  for (const r of rows) {
    const row = el("div", { class: "t-row" });
    if (r.color) row.append(el("span", { class: "t-key", style: `background:${r.color}` }));
    row.append(el("b", {}, r.value));
    row.append(el("span", {}, r.label));
    t.append(row);
  }
  t.hidden = false;
  const pad = 14;
  let x = evt.clientX + pad;
  let y = evt.clientY + pad;
  const w = t.offsetWidth;
  const h = t.offsetHeight;
  if (x + w > window.innerWidth - 8) x = evt.clientX - w - pad;
  if (y + h > window.innerHeight - 8) y = evt.clientY - h - pad;
  t.style.left = `${x}px`;
  t.style.top = `${y}px`;
}
const hideTip = () => { tip().hidden = true; };

// ------------------------------------------------------------- sections

function renderVerdict() {
  const v = $("#verdict");
  v.replaceChildren();
  if (!RUN) {
    v.append(el("span", { class: "empty" }, "No runs published yet."));
    return;
  }
  const counts = {};
  RUN.tests.forEach((t) => { counts[t.status] = (counts[t.status] || 0) + 1; });
  const b = badge(RUN.verdict);
  b.classList.add("big");
  v.append(b);
  v.append(el("span", {}, `${counts.pass || 0} pass · ${counts.fail || 0} fail · ${counts.warn || 0} warning · ${(counts.info || 0) + (counts.skip || 0)} info/skipped`));
  const env = RUN.environment || {};
  v.append(el("span", { class: "muted" }, `MicroShift ${env.microshift || "?"} · keepalived ${env.keepalived || "?"} · ${env.rhel || ""}`));
}

function renderRunMeta() {
  const m = $("#run-meta");
  m.replaceChildren();
  if (!RUN) return;
  m.append(document.createTextNode(`${RUN.started.replace("T", " ").replace("+00:00", "")} UTC · ${RUN.event} · commit ${shortSha(RUN.sha)} · `));
  if (RUN.run_url) m.append(el("a", { href: RUN.run_url }, "workflow run & artifacts"));
}

function renderTiles() {
  const box = $("#tiles");
  box.replaceChildren();
  if (!RUN) return;
  const tests = Object.fromEntries(RUN.tests.map((t) => [t.id, t]));
  const targets = { ...(tests.T05?.targets || {}), ...(tests.T06?.targets || {}) };
  const claimed = RUN.client?.claimed_s ?? 3;
  for (const s of SERIES) {
    const m = targets[s.key];
    const tile = el("div", { class: "tile" });
    const label = el("div", { class: "label" });
    label.append(el("span", { class: "key", style: `background:var(${s.color})` }));
    label.append(document.createTextNode(`${s.label} downtime`));
    tile.append(label);
    const val = el("div", { class: "value" }, m ? m.downtime_s.toFixed(2) : "—");
    val.append(el("small", {}, " s"));
    tile.append(val);
    tile.append(el("div", { class: "note" }, m ? `doc claims ~${claimed} s · switch after ${fmt(m.switch_s)}` : "not measured"));
    box.append(tile);
  }
  const fb = tests.T08;
  const t = el("div", { class: "tile" });
  t.append(el("div", { class: "label" }, "Failback downtime (worst target)"));
  const v = el("div", { class: "value" }, fb?.value !== undefined ? Number(fb.value).toFixed(2) : "—");
  v.append(el("small", {}, " s"));
  t.append(v);
  t.append(el("div", { class: "note" }, `client RTT ${RUN.client?.rtt_ms ?? "?"} ms · probe every ${RUN.client?.probe_interval_ms ?? 100} ms`));
  box.append(t);
}

function renderStore() {
  const card = $("#store-card");
  const box = $("#store-tiles");
  box.replaceChildren();
  const st = RUN?.store;
  card.hidden = !st || !Object.keys(st).length;
  if (card.hidden) return;
  const tile = (label, value, unit, note, status) => {
    const t = el("div", { class: "tile" });
    const l = el("div", { class: "label" });
    if (status) l.append(badge(status), document.createTextNode(" "));
    l.append(document.createTextNode(label));
    t.append(l);
    const v = el("div", { class: "value" }, value === undefined || value === null ? "—" : String(value));
    if (unit) v.append(el("small", {}, ` ${unit}`));
    t.append(v);
    if (note) t.append(el("div", { class: "note" }, note));
    return t;
  };
  box.append(
    tile("Lost acknowledged writes", st.lost, "", `of ${st.acked ?? "?"} acked`, st.lost === 0 ? "pass" : "fail"),
    tile("Duplicates", st.duplicates, "", `conflicts ${st.conflicts ?? 0}`, st.duplicates === 0 ? "pass" : "fail"),
    tile("Writes unavailable on failover", st.failover_unavailable_s?.toFixed?.(2), "s", "client retries the same record"),
    tile("Writes unavailable on failback", st.failback_unavailable_s?.toFixed?.(2), "s", `catch-up ${st.catchup_s ?? "—"} s`),
    tile("Max replication lag", st.max_lag_records, "records", "steady state, 20 writes/s"),
    tile("Pod restart keeps data", st.restart_preserved === undefined ? "—" : st.restart_preserved ? "yes" : "no", "",
      "LVMS PVC", st.restart_preserved ? "pass" : st.restart_preserved === false ? "fail" : null),
  );
}

function renderClaims() {
  const body = $("#claims tbody");
  body.replaceChildren();
  if (!RUN) return;
  for (const t of RUN.tests) {
    const tr = el("tr");
    const id = el("td");
    id.append(el("b", {}, t.id));
    id.append(el("br"));
    id.append(el("span", { class: "muted" }, t.title));
    tr.append(id);
    const c = el("td", { class: "claim" }, t.claim ? `“${t.claim}”` : "");
    if (t.doc && t.doc !== "-") {
      c.append(el("br"));
      c.append(el("span", { class: "muted" }, t.doc));
    }
    tr.append(c);
    const st = el("td");
    st.append(badge(t.status));
    tr.append(st);
    tr.append(el("td", { class: "num" }, t.value !== undefined ? fmt(t.value, t.unit) : "—"));
    const d = el("td", { class: "details" });
    d.append(document.createTextNode(t.details || ""));
    if (t.evidence?.length) {
      const det = el("details");
      det.append(el("summary", {}, "evidence"));
      det.append(el("pre", {}, t.evidence.join("\n")));
      d.append(det);
    }
    tr.append(d);
    body.append(tr);
  }
}

// Line chart: downtime per run, one line per target, crosshair tooltip.
function renderTrend() {
  const box = $("#trend");
  box.replaceChildren();
  const runs = INDEX.runs.filter((r) => r.downtime_s && Object.keys(r.downtime_s).length);
  if (!runs.length) {
    box.append(el("div", { class: "empty" }, "No failover measurements yet."));
    return;
  }
  const legend = el("div", { class: "legend" });
  for (const s of SERIES) {
    const item = el("span");
    item.append(el("span", { class: "sw", style: `background:var(${s.color})` }));
    item.append(document.createTextNode(s.label));
    legend.append(item);
  }
  box.append(legend);

  const W = Math.max(box.clientWidth, 480);
  const H = 280;
  const M = { t: 12, r: 96, b: 34, l: 44 };
  const iw = W - M.l - M.r;
  const ih = H - M.t - M.b;
  const claimed = RUN?.client?.claimed_s ?? 3;
  const threshold = RUN?.client?.threshold_s ?? 5;
  const maxV = Math.max(threshold * 1.2, ...runs.flatMap((r) => SERIES.map((s) => r.downtime_s[s.key] ?? 0))) * 1.05;
  const yMax = Math.ceil(maxV);
  const x = (i) => M.l + (runs.length === 1 ? iw / 2 : (i / (runs.length - 1)) * iw);
  const y = (v) => M.t + ih - (v / yMax) * ih;

  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Failover downtime per run, by target" });
  const step = yMax <= 8 ? 1 : Math.ceil(yMax / 6);
  for (let v = 0; v <= yMax; v += step) {
    svg.append(el("line", { class: v === 0 ? "baseline" : "grid", x1: M.l, x2: M.l + iw, y1: y(v), y2: y(v) }));
    svg.append(el("text", { x: M.l - 8, y: y(v) + 4, "text-anchor": "end" }, `${v}s`));
  }
  for (const [v, label] of [[claimed, `doc claim ~${claimed}s`], [threshold, `threshold ${threshold}s`]]) {
    svg.append(el("line", { class: "ref", x1: M.l, x2: M.l + iw, y1: y(v), y2: y(v) }));
    svg.append(el("text", { x: M.l + iw + 6, y: y(v) + 4, class: "axis-label" }, label));
  }
  const tickEvery = Math.max(1, Math.ceil(runs.length / 8));
  runs.forEach((r, i) => {
    if (i % tickEvery === 0 || i === runs.length - 1) {
      svg.append(el("text", { x: x(i), y: H - 12, "text-anchor": "middle", class: "axis-label" }, `#${r.run_number || i + 1}`));
    }
  });
  const surface = css("--surface-1");
  for (const s of SERIES) {
    const pts = runs.map((r, i) => [i, r.downtime_s[s.key]]).filter(([, v]) => v !== undefined && v !== null);
    if (pts.length > 1) {
      svg.append(el("polyline", {
        points: pts.map(([i, v]) => `${x(i)},${y(v)}`).join(" "),
        fill: "none", stroke: `var(${s.color})`, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round",
      }));
    }
    const [li, lv] = pts[pts.length - 1];
    svg.append(el("circle", { cx: x(li), cy: y(lv), r: 4, fill: `var(${s.color})`, stroke: surface, "stroke-width": 2 }));
  }
  const cross = el("line", { class: "crosshair", y1: M.t, y2: M.t + ih, visibility: "hidden" });
  svg.append(cross);
  const hit = el("rect", { x: M.l, y: M.t, width: iw, height: ih, fill: "transparent", tabindex: 0 });
  const onMove = (evt) => {
    const rect = svg.getBoundingClientRect();
    const px = ((evt.clientX - rect.left) / rect.width) * W;
    const i = runs.length === 1 ? 0 : Math.max(0, Math.min(runs.length - 1, Math.round(((px - M.l) / iw) * (runs.length - 1))));
    cross.setAttribute("x1", x(i));
    cross.setAttribute("x2", x(i));
    cross.setAttribute("visibility", "visible");
    const r = runs[i];
    showTip(evt, `Run #${r.run_number || i + 1} · ${r.started.slice(0, 16).replace("T", " ")} · ${STATUS_LABEL[r.verdict]}`,
      SERIES.map((s) => ({ color: `var(${s.color})`, value: fmt(r.downtime_s[s.key]), label: s.label })));
  };
  hit.addEventListener("pointermove", onMove);
  hit.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); hideTip(); });
  hit.addEventListener("click", () => {
    const i = Number(cross.getAttribute("x1")) ? runs.findIndex((_, k) => x(k) === Number(cross.getAttribute("x1"))) : -1;
    if (i >= 0) selectRun(runs[i].run_id);
  });
  svg.append(hit);
  box.append(svg);
}

// Strip timeline: one row per target, segments colored by the answering node.
function renderTimeline() {
  const box = $("#timeline");
  const sel = $("#event-select");
  box.replaceChildren();
  const tl = RUN?.timelines || {};
  const events = Object.keys(tl);
  const prev = sel.value;
  sel.replaceChildren(...events.map((e) => el("option", { value: e }, EVENTS[e] || e)));
  if (!events.length) {
    box.append(el("div", { class: "empty" }, "No timeline recorded for this run."));
    renderEventLogs(null);
    return;
  }
  sel.value = events.includes(prev) ? prev : events[0];
  renderEventLogs(sel.value);
  const data = tl[sel.value];
  const nodes = RUN.environment?.nodes || [];
  const nodeColor = (n) => (n === nodes[0] ? "--series-1" : n === nodes[1] ? "--series-2" : "--neutral");
  const nodeLabel = (n) => (n === nodes[0] ? "Node 01" : n === nodes[1] ? "Node 02" : n);

  const legend = el("div", { class: "legend" });
  for (const [label, color] of [[nodeLabel(nodes[0]), "--series-1"], [nodeLabel(nodes[1]), "--series-2"], ["No answer", "--critical"]]) {
    const item = el("span");
    item.append(el("span", { class: "sw rect", style: `background:var(${color})` }));
    item.append(document.createTextNode(label));
    legend.append(item);
  }
  box.append(legend);

  const rows = TIMELINE_ROWS.filter((s) => data[s.key]);
  const W = Math.max(box.clientWidth, 480);
  const rowH = 22;
  const gap = 14;
  const M = { t: 6, r: 12, b: 30, l: 150 };
  const H = M.t + rows.length * (rowH + gap) - gap + M.b;
  const all = rows.flatMap((s) => data[s.key]);
  const tMin = Math.min(...all.map((r) => r[0]));
  const tMax = Math.max(...all.map((r) => r[0])) + 0.1;
  const iw = W - M.l - M.r;
  const x = (t) => M.l + ((t - tMin) / (tMax - tMin)) * iw;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Per-request outcome timeline" });

  const span = tMax - tMin;
  const tStep = span > 120 ? 20 : span > 60 ? 10 : span > 20 ? 5 : 2;
  for (let t = Math.ceil(tMin / tStep) * tStep; t <= tMax; t += tStep) {
    svg.append(el("line", { class: t === 0 ? "baseline" : "grid", x1: x(t), x2: x(t), y1: M.t, y2: H - M.b }));
    svg.append(el("text", { x: x(t), y: H - 10, "text-anchor": "middle", class: "axis-label" }, `${t}s`));
  }
  rows.forEach((s, ri) => {
    const y0 = M.t + ri * (rowH + gap);
    svg.append(el("text", { x: M.l - 10, y: y0 + rowH / 2 + 4, "text-anchor": "end" }, s.label));
    // Merge consecutive samples with the same outcome into segments.
    const segs = [];
    for (const [t, ok, node] of data[s.key]) {
      const state = ok ? node : "__fail";
      const last = segs[segs.length - 1];
      if (last && last.state === state) {
        last.end = t + 0.1;
        last.n += 1;
      } else {
        segs.push({ state, start: t, end: t + 0.1, n: 1 });
      }
    }
    for (const sg of segs) {
      const x0 = x(sg.start) + 1;
      const w = Math.max(1, x(sg.end) - x(sg.start) - 2);  // 2px surface gap between segments
      const fill = sg.state === "__fail" ? "var(--critical)" : `var(${nodeColor(sg.state)})`;
      const r = el("rect", { x: x0, y: y0, width: w, height: rowH, rx: Math.min(4, w / 2), fill, tabindex: 0 });
      const label = sg.state === "__fail" ? "No answer" : nodeLabel(sg.state);
      const show = (evt) => showTip(evt, s.label, [
        { color: fill, value: `${(sg.end - sg.start).toFixed(1)} s`, label },
        { value: `${sg.start.toFixed(1)}s → ${sg.end.toFixed(1)}s`, label: `${sg.n} requests` },
      ]);
      r.addEventListener("pointermove", show);
      r.addEventListener("focus", (e) => {
        const b = e.target.getBoundingClientRect();
        show({ clientX: b.left + b.width / 2, clientY: b.top });
      });
      r.addEventListener("pointerleave", hideTip);
      r.addEventListener("blur", hideTip);
      svg.append(r);
    }
  });
  box.append(svg);
}

// Raw logs for the selected event: probe transitions + keepalived per node.
function renderEventLogs(event) {
  const box = $("#event-logs");
  box.replaceChildren();
  const logs = RUN?.logs?.[event];
  if (!logs) {
    box.append(el("div", { class: "empty" }, "No logs recorded for this event."));
    return;
  }
  const block = (title, lines, open) => {
    const d = el("details", open ? { open: "" } : {});
    d.append(el("summary", {}, `${title} (${lines.length} lines)`));
    d.append(el("pre", {}, lines.join("\n") || "(nothing logged)"));
    return d;
  };
  box.append(block("Client probes", [...(logs.summary || []), "", ...(logs.probe || [])], true));
  for (const [label, lines] of Object.entries(logs.keepalived || {})) {
    box.append(block(`keepalived — ${label === "node01" ? "Node 01" : label === "node02" ? "Node 02" : label}`, lines, true));
  }
}

function renderFindings(findings) {
  const ul = $("#findings");
  ul.replaceChildren();
  for (const f of findings) {
    const li = el("li");
    li.append(el("span", { class: "sev" }, f.severity));
    const body = el("div");
    body.append(el("div", {}, f.text));
    body.append(el("div", { class: "doc" }, f.doc));
    li.append(body);
    ul.append(li);
  }
}

function renderHistory() {
  const body = $("#history tbody");
  body.replaceChildren();
  for (const r of [...INDEX.runs].reverse()) {
    const tr = el("tr", { class: RUN && r.run_id === RUN.run_id ? "selected" : "" });
    const c = el("td");
    const a = el("a", { href: `#${r.run_id}` }, `#${r.run_number || r.run_id}`);
    a.addEventListener("click", (e) => { e.preventDefault(); selectRun(r.run_id); });
    c.append(a);
    if (r.run_url) {
      c.append(document.createTextNode(" "));
      c.append(el("a", { href: r.run_url, class: "muted" }, "logs"));
    }
    tr.append(c);
    tr.append(el("td", {}, r.started.slice(0, 16).replace("T", " ")));
    const st = el("td");
    st.append(badge(r.verdict));
    tr.append(st);
    for (const s of SERIES) tr.append(el("td", { class: "num" }, fmt(r.downtime_s?.[s.key], "")));
    tr.append(el("td", { class: "num" }, fmt(r.failback_s, "")));
    tr.append(el("td", { class: "num" }, r.store_lost === undefined || r.store_lost === null ? "—" : String(r.store_lost)));
    tr.append(el("td", {}, r.microshift || ""));
    tr.append(el("td", {}, shortSha(r.sha)));
    body.append(tr);
  }
}

// ------------------------------------------------------------- wiring

async function getJSON(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}

async function selectRun(id) {
  RUN = id ? await getJSON(`data/runs/${id}.json`) : null;
  $("#run-select").value = id || "";
  if (id) history.replaceState(null, "", `#${id}`);
  renderAll();
}

function renderAll() {
  renderVerdict();
  renderRunMeta();
  renderTiles();
  renderStore();
  renderClaims();
  renderTrend();
  renderTimeline();
  renderHistory();
}

async function init() {
  const stored = localStorage.getItem("theme");
  if (stored) document.documentElement.dataset.theme = stored;
  $("#theme").addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme
      ? document.documentElement.dataset.theme === "dark"
      : matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = dark ? "light" : "dark";
    localStorage.setItem("theme", document.documentElement.dataset.theme);
    renderAll();
  });
  $("#event-select").addEventListener("change", renderTimeline);
  $("#run-select").addEventListener("change", (e) => selectRun(e.target.value));
  window.addEventListener("resize", () => { renderTrend(); renderTimeline(); });

  try {
    INDEX = await getJSON("data/index.json");
  } catch {
    INDEX = { runs: [] };
  }
  getJSON("data/findings.json").then((f) => renderFindings(f.findings)).catch(() => {});
  const sel = $("#run-select");
  sel.replaceChildren(...[...INDEX.runs].reverse().map((r) =>
    el("option", { value: r.run_id }, `#${r.run_number || r.run_id} · ${r.started.slice(0, 10)} · ${STATUS_LABEL[r.verdict]}`)));
  const wanted = location.hash.slice(1);
  const latest = INDEX.runs[INDEX.runs.length - 1];
  await selectRun(INDEX.runs.some((r) => r.run_id === wanted) ? wanted : latest?.run_id);
}

init();
