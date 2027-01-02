"use strict";

const SERIES = [
  { key: "route-http", label: "Web (Route :80)", color: "--series-1" },
  { key: "nodeport-http", label: "NodePort HTTP :30080", color: "--series-2" },
  { key: "nodeport-tcp", label: "NodePort TCP :30400", color: "--series-3" },
];
// Timeline rows: the probe targets plus the stateful store's writes.
const TIMELINE_ROWS = [...SERIES, { key: "store-write", label: "Store writes :30500" },
  { key: "opcua-data", label: "OPC-UA data :30484" },
  { key: "opcua-segment-a", label: "OPC-UA segment A (Node 01)" },
  { key: "opcua-segment-b", label: "OPC-UA segment B (Node 02)" }];
// Resource layers, stacked bottom to top; together they make up the node total.
const LAYERS = [
  { key: "os", label: "OS (kernel, systemd, other services)", color: "--layer-1", parts: ["os"] },
  { key: "keepalived", label: "keepalived", color: "--layer-2", parts: ["keepalived"] },
  { key: "microshift", label: "MicroShift (with etcd)", color: "--layer-3", parts: ["microshift"] },
  { key: "runtime", label: "CRI-O and Open vSwitch", color: "--layer-4", parts: ["crio", "ovs"] },
  { key: "platform", label: "Platform pods", color: "--layer-5", parts: ["platform-pods"] },
  { key: "apps", label: "Test workloads", color: "--layer-6", prefix: "app:" },
];
const RES_UNIT = { cpu_m: "m", mem_mb: "MB", io: "KB/s" };
// Application metrics: one series per node and app (same validated slots as the layers, in order).
const APP_SERIES = [
  { key: "node01/store", label: "Node 01 store", color: "--layer-1" },
  { key: "node02/store", label: "Node 02 store", color: "--layer-2" },
  { key: "node01/plc", label: "Node 01 PLC", color: "--layer-3" },
  { key: "node02/plc", label: "Node 02 PLC", color: "--layer-4" },
];
const APP_UNIT = { lag: "", peer_sync_age_s: "s", repl_rtt_ms: "ms", writes_per_s: "/s", active: "" };
const CLIENT_LABEL = {
  store_write: "Store write (HTTP, through the VIP and segment clients)",
  plc_write: "PLC WriteSetpoint (OPC-UA method call)",
  "probe:route-http": "Web request (Route :80)",
  "probe:nodeport-http": "NodePort HTTP :30080",
  "probe:nodeport-tcp": "NodePort TCP :30400",
};
const EVENTS = {
  "opcua-failover": "OPC-UA: planned failover",
  "opcua-failback": "OPC-UA: planned failback",
  "opcua-nodeloss": "OPC-UA: silent node loss",
  "store-failover": "Stateful: failover while writing",
  "store-failback": "Stateful: failback (catch-up)",
  "opcua-appfail": "OPC-UA: PLC pod killed on Node 01",
  "split-brain": "Split brain: all traffic between the nodes dropped",
  failover: "Failover: stop MicroShift on Node 01",
  failback: "Failback: start MicroShift on Node 01",
  maintenance: "Both nodes restarted at once",
  "keepalived-stop": "Extra: keepalived stopped on Node 01",
  "link-loss": "Extra: Node 01 VIP NIC link down 20 s",
};
const STATUS_LABEL = { pass: "Pass", fail: "Fail", warn: "Warning", skip: "Skipped", info: "Info", error: "Error" };
const STATUS_ICON = { pass: "✓", fail: "✕", warn: "!", skip: "–", info: "i", error: "■" };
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

// Compact status mark for tile labels: icon with an accessible name, no extra word.
function statusIcon(status) {
  const b = el("span", { class: `badge ${status}`, role: "img", "aria-label": STATUS_LABEL[status] || status,
                          title: STATUS_LABEL[status] || status });
  b.append(el("span", { class: "ico", "aria-hidden": "true" }, STATUS_ICON[status] || "?"));
  return b;
}

// Document reference: a link when the item carries doc_url (e.g. KCS 7127121).
function docRef(item, cls) {
  if (item.doc_url) return el("a", { href: item.doc_url, class: cls }, item.doc);
  return el("span", { class: cls }, item.doc);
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
  if (RUN.verdict === "error") {
    v.append(el("span", {}, `stopped in the ${RUN.failed_stage || "?"} job before any test ran; see the workflow run`));
    return;
  }
  v.append(el("span", {}, `${counts.pass || 0} pass · ${counts.fail || 0} fail · ${counts.warn || 0} warning · ${(counts.info || 0) + (counts.skip || 0)} info/skipped`));
  const env = RUN.environment || {};
  v.append(el("span", { class: "muted" }, `MicroShift ${env.microshift || "?"} · keepalived ${env.keepalived || "?"} · ${env.rhel || ""}`));
}

function renderRunMeta() {
  const m = $("#run-meta");
  m.replaceChildren();
  if (!RUN) return;
  m.append(document.createTextNode(`${RUN.started.replace("T", " ").replace("+00:00", "")} UTC · ${RUN.event} · commit ${shortSha(RUN.sha)} · `));
  m.append(el("span", { class: "mode-tag", title: "replication mode" }, RUN.replication_mode || "single-writer"));
  m.append(document.createTextNode(" · "));
  if (logsAvailable(RUN)) m.append(el("a", { href: RUN.run_url }, "workflow run & artifacts"));
  else if (RUN.run_url) m.append(el("span", { class: "muted" }, "workflow logs no longer available"));
}

// Runs before index.run_logs_since lost their Actions history (history rewrite).
function logsAvailable(r) {
  const since = INDEX.run_logs_since;
  return Boolean(r.run_url) && (!since || Date.parse(r.started) >= Date.parse(since));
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
    if (status) l.append(statusIcon(status), document.createTextNode(" "));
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

function renderOpcua() {
  const card = $("#opcua-card");
  const body = $("#opcua-table tbody");
  body.replaceChildren();
  const o = RUN?.opcua;
  card.hidden = !o || !Object.keys(o).length;
  if (card.hidden) return;
  const sec = (v) => (v === null || v === undefined ? "—" : `${Number(v).toFixed(2)} s`);
  for (const [scenario, m] of Object.entries(o)) {
    const tr = el("tr");
    tr.append(el("td", {}, scenario));
    tr.append(el("td", { class: "num" }, sec(m.rto_s)));
    tr.append(el("td", { class: "num" }, sec(m.outage_s)));
    tr.append(el("td", { class: "num" }, sec(m.session_recovery_s)));
    const rpo = m.rpo_increments === undefined || m.rpo_increments === null ? (m.max_journal_lag !== undefined ? `lag ${m.max_journal_lag} writes` : "—")
      : `${m.rpo_increments} incr. (${Number(m.rpo_s).toFixed(1)} s)`;
    tr.append(el("td", { class: "num" }, rpo));
    tr.append(el("td", { class: "num" }, m.writes_lost === undefined ? "—" : String(m.writes_lost)));
    tr.append(el("td", { class: "num" }, m.conflicts === undefined ? "—" : String(m.conflicts)));
    body.append(tr);
  }
}

function renderSplit() {
  const card = $("#split-card");
  const box = $("#split-tiles");
  box.replaceChildren();
  const m = RUN?.splitbrain;
  card.hidden = !m || !Object.keys(m).length;
  if (card.hidden) return;
  const t24 = RUN.tests.find((t) => t.id === "T24");
  const sec = (v) => (v === null || v === undefined ? null : Number(v).toFixed(2));
  const islands = m.mode === "islands";
  box.append(
    statTile("Mode", m.mode, "", t24 ? `T24 ${STATUS_LABEL[t24.status]}` : "", t24?.status),
    statTile("Both islands served", m.both_active_plc ? "yes" : "no", "",
      `segment A ${m.segment_a_writes} · segment B ${m.segment_b_writes} writes during the split`,
      m.both_active_plc ? "pass" : "fail"),
    statTile("Segment B served after", sec(m.segment_b_serving_after_s), "s", "Node 02 promoted itself (VRRP)"),
    statTile("Writes lost after heal", (m.plc_writes_lost ?? 0) + (m.store_lost ?? 0), "",
      `PLC ${m.plc_writes_lost} · store ${m.store_lost}`, islands ? ((m.plc_writes_lost || m.store_lost) ? "fail" : "pass") : null),
    statTile("Writes discarded", (m.plc_discarded ?? 0) + (m.store_discarded ?? 0), "",
      islands ? "islands merge instead of discarding" : "reported by the losing side"),
    statTile("Setpoint conflicts", m.setpoint_conflicts ?? (islands ? 0 : null), "", islands ? "last write wins, logged" : "n/a in single-writer"),
    statTile("Single ACTIVE after heal", sec(m.single_active_after_s), "s", "Node 01 preempts"),
    statTile("Reconverged after heal", sec(m.reconverged_after_s), "s",
      `PLC identical ${m.plc_identical} · store identical ${m.store_identical}`),
  );
}

// Sum of a display layer at sample i (a layer may group several raw layers).
function layerAt(layers, L, metric, i) {
  const keys = L.prefix ? Object.keys(layers).filter((k) => k.startsWith(L.prefix)) : L.parts;
  let sum = 0;
  for (const k of keys) {
    const d = layers[k];
    if (!d) continue;
    sum += metric === "io" ? (d.io_r?.[i] ?? 0) + (d.io_w?.[i] ?? 0) : (d[metric]?.[i] ?? 0);
  }
  return sum;
}

function renderResources() {
  const card = $("#res-card");
  const res = RUN?.resources?.nodes || {};
  const nodes = Object.keys(res).sort();
  card.hidden = !nodes.length;
  if (card.hidden) return;
  const nsel = $("#res-node");
  const prev = nsel.value;
  nsel.replaceChildren(...nodes.map((n) => el("option", { value: n }, n)));
  nsel.value = nodes.includes(prev) ? prev : nodes[0];
  const d = res[nsel.value];
  renderResChart(d, $("#res-metric").value);
  renderResTable(d);
}

function renderResChart(d, metric) {
  const box = $("#res-chart");
  box.replaceChildren();
  const t = d.series?.t || [];
  if (t.length < 2) {
    box.append(el("div", { class: "empty" }, "Not enough samples."));
    return;
  }
  const legend = el("div", { class: "legend" });
  for (const L of LAYERS) {
    const item = el("span");
    item.append(el("span", { class: "sw", style: `background:var(${L.color})` }), document.createTextNode(L.label));
    legend.append(item);
  }
  box.append(legend);
  const W = Math.max(box.clientWidth, 480);
  const H = 260;
  const M = { t: 12, r: 16, b: 34, l: 56 };
  const iw = W - M.l - M.r;
  const ih = H - M.t - M.b;
  const stack = t.map((_, i) => {
    let acc = 0;
    return LAYERS.map((L) => { const lo = acc; acc += layerAt(d.series.layers, L, metric, i); return [lo, acc]; });
  });
  const top = Math.max(...stack.map((s) => s[s.length - 1][1]), 1);
  const capacity = metric === "cpu_m" ? (d.ncpu || 0) * 1000 : metric === "mem_mb" ? d.mem_total_mb : null;
  const yMax = niceMax(top * 1.1);
  const x = (v) => M.l + ((v - t[0]) / (t[t.length - 1] - t[0])) * iw;
  const y = (v) => M.t + ih - (v / yMax) * ih;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": `${$("#res-metric").selectedOptions[0].text} per layer over the run` });
  for (let i = 0; i <= 4; i++) {
    const v = (yMax / 4) * i;
    svg.append(el("line", { class: i === 0 ? "baseline" : "grid", x1: M.l, x2: M.l + iw, y1: y(v), y2: y(v) }));
    svg.append(el("text", { x: M.l - 8, y: y(v) + 4, "text-anchor": "end" }, `${Math.round(v)}${RES_UNIT[metric] === "m" ? "m" : ""}`));
  }
  const span = t[t.length - 1] - t[0];
  const stepMin = Math.max(1, Math.ceil(span / 60 / 8));
  for (let m = Math.ceil(t[0] / 60); m * 60 <= t[t.length - 1]; m += stepMin) {
    svg.append(el("text", { x: x(m * 60), y: H - 12, "text-anchor": "middle", class: "axis-label" }, `${m} min`));
  }
  LAYERS.forEach((L, k) => {
    const upper = t.map((v, i) => `${x(v)},${y(stack[i][k][1])}`);
    const lower = t.map((v, i) => `${x(v)},${y(stack[i][k][0])}`).reverse();
    svg.append(el("path", { d: `M${upper.join("L")}L${lower.join("L")}Z`, fill: `var(${L.color})` }));
    svg.append(el("polyline", { class: "area-top", points: upper.join(" ") }));
  });
  const events = (RUN.resources.events || []).filter((e) => e.t >= t[0] && e.t <= t[t.length - 1]);
  for (const e of events) svg.append(el("line", { class: "event-mark", x1: x(e.t), x2: x(e.t), y1: M.t, y2: M.t + ih }));
  const cross = el("line", { class: "crosshair", y1: M.t, y2: M.t + ih, visibility: "hidden" });
  svg.append(cross);
  const hit = el("rect", { x: M.l, y: M.t, width: iw, height: ih, fill: "transparent", tabindex: 0 });
  hit.addEventListener("pointermove", (evt) => {
    const rect = svg.getBoundingClientRect();
    const tv = t[0] + (((evt.clientX - rect.left) / rect.width) * W - M.l) / iw * span;
    let i = 0;
    while (i < t.length - 1 && t[i + 1] <= tv) i++;
    if (i < t.length - 1 && tv - t[i] > t[i + 1] - tv) i++;
    cross.setAttribute("x1", x(t[i]));
    cross.setAttribute("x2", x(t[i]));
    cross.setAttribute("visibility", "visible");
    const near = events.filter((e) => Math.abs(e.t - t[i]) <= 15).map((e) => EVENTS[e.name] || e.name);
    const unit = RES_UNIT[metric];
    const total = stack[i][stack[i].length - 1][1];
    const rows = [...LAYERS].reverse().map((L) => ({ color: `var(${L.color})`,
      value: `${Math.round(layerAt(d.series.layers, L, metric, i))} ${unit}`, label: L.label }));
    rows.push({ value: `${Math.round(total)} ${unit}`, label: capacity ? `node total (of ${capacity} ${unit})` : "node total" });
    showTip(evt, `${(t[i] / 60).toFixed(1)} min into the run${near.length ? ` · ${near.join(", ")}` : ""}`, rows);
  });
  hit.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); hideTip(); });
  svg.append(hit);
  box.append(svg);
}

function niceMax(v) {
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

function renderResTable(d) {
  const body = $("#res-table tbody");
  body.replaceChildren();
  const s = d.summary || {};
  const order = ["os", "keepalived", "microshift", "crio", "ovs", "platform-pods",
    ...Object.keys(s).filter((k) => k.startsWith("app:")).sort(), "node"];
  const n = (v, dp = 0) => (v === null || v === undefined ? "—" : Number(v).toFixed(dp));
  for (const k of order.filter((x) => s[x])) {
    const m = s[k];
    const L = LAYERS.find((x) => (x.prefix ? k.startsWith(x.prefix) : x.parts.includes(k)));
    const tr = el("tr", k === "node" ? { class: "total" } : {});
    const name = el("td");
    if (L) name.append(el("span", { class: "key", style: `background:var(${L.color})` }));
    name.append(document.createTextNode(k === "node" ? `Node total (${d.ncpu} CPUs, ${d.mem_total_mb} MB)` : k.replace("app:", "app: ")));
    tr.append(name);
    tr.append(el("td", { class: "num" }, `${n(m.cpu_m?.avg)} m`), el("td", { class: "num" }, `${n(m.cpu_m?.p95)} m`),
      el("td", { class: "num" }, `${n(m.cpu_m?.max)} m`), el("td", { class: "num" }, `${n(m.mem_mb?.avg)} MB`),
      el("td", { class: "num" }, `${n(m.mem_mb?.max)} MB`), el("td", { class: "num" }, `${n(m.io_r?.avg, 1)} KB/s`),
      el("td", { class: "num" }, `${n(m.io_w?.avg, 1)} KB/s`));
    body.append(tr);
  }
  const net = $("#res-net tbody");
  net.replaceChildren();
  for (const [nic, v] of Object.entries(d.net || {})) {
    const tr = el("tr");
    tr.append(el("td", {}, nic));
    for (const q of [v.rx?.avg, v.rx?.p95, v.tx?.avg, v.tx?.p95]) tr.append(el("td", { class: "num" }, `${n(q, 1)} KB/s`));
    net.append(tr);
  }
  const fs = Object.entries(d.fs || {}).map(([mnt, [used, size]]) => `${mnt} ${used} of ${size} GB used`);
  const vg = d.vg_end ? `volume group ${d.vg_end.name}: ${n(d.vg_start?.free_gb, 1)} GB free at the start, ${n(d.vg_end.free_gb, 1)} GB at the end, of ${n(d.vg_end.size_gb, 1)} GB` : "";
  $("#res-disk").textContent = [...fs, vg].filter(Boolean).join(" · ");
}

function renderApp() {
  const card = $("#app-card");
  const a = RUN?.app_metrics;
  card.hidden = !a || !a.series;
  if (card.hidden) return;
  renderAppChart(a, $("#app-metric").value);
  const n = (v, dp = 1) => (v === null || v === undefined ? "—" : Number(v).toFixed(dp));
  const cb = $("#app-client tbody");
  cb.replaceChildren();
  for (const [k, v] of Object.entries(a.client || {}).sort()) {
    if (!v) continue;
    const tr = el("tr");
    tr.append(el("td", {}, CLIENT_LABEL[k] || k), el("td", { class: "num" }, String(v.n)));
    for (const q of [v.p50, v.p95, v.p99, v.max]) tr.append(el("td", { class: "num" }, `${n(q)} ms`));
    cb.append(tr);
  }
  const sb = $("#app-server tbody");
  sb.replaceChildren();
  for (const S of APP_SERIES) {
    const m = a.server?.[S.key];
    if (!m) continue;
    const f = a.final?.[S.key] || {};
    const tr = el("tr");
    const name = el("td");
    name.append(el("span", { class: "key", style: `background:var(${S.color})` }), document.createTextNode(S.label));
    tr.append(name,
      el("td", { class: "num" }, `${n(m.lag?.p95, 0)} / ${n(m.lag?.max, 0)}`),
      el("td", { class: "num" }, `${n(m.peer_sync_age_s?.p95)} / ${n(m.peer_sync_age_s?.max)} s`),
      el("td", { class: "num" }, `${n(m.repl_rtt_ms?.p50)} / ${n(m.repl_rtt_ms?.p95)} ms`),
      el("td", { class: "num" }, n(m.writes_per_s?.avg, 2)),
      el("td", { class: "num" }, f.writes ?? "—"),
      el("td", { class: "num" }, f.repl_calls ?? "—"),
      el("td", { class: "num" }, `${f.conflicts ?? 0} / ${f.discarded ?? 0}${f.setpoint_conflicts ? ` (${f.setpoint_conflicts} setpoint)` : ""}`));
    sb.append(tr);
  }
}

function renderAppChart(a, metric) {
  const box = $("#app-chart");
  box.replaceChildren();
  const series = APP_SERIES.filter((S) => a.series[S.key]?.t?.length > 1);
  if (!series.length) {
    box.append(el("div", { class: "empty" }, "Not enough samples."));
    return;
  }
  const legend = el("div", { class: "legend" });
  for (const S of series) {
    const item = el("span");
    item.append(el("span", { class: "sw", style: `background:var(${S.color})` }), document.createTextNode(S.label));
    legend.append(item);
  }
  box.append(legend);
  const all = series.flatMap((S) => a.series[S.key].t);
  const t0 = Math.min(...all);
  const t1 = Math.max(...all);
  const lanes = metric === "active";
  const W = Math.max(box.clientWidth, 480);
  const H = lanes ? 40 + series.length * 26 : 240;
  const M = { t: 12, r: 16, b: 34, l: lanes ? 110 : 56 };
  const iw = W - M.l - M.r;
  const ih = H - M.t - M.b;
  const x = (v) => M.l + ((v - t0) / Math.max(1, t1 - t0)) * iw;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${$("#app-metric").selectedOptions[0].text} over the run` });
  const stepMin = Math.max(1, Math.ceil((t1 - t0) / 60 / 8));
  for (let m = Math.ceil(t0 / 60); m * 60 <= t1; m += stepMin) {
    svg.append(el("text", { x: x(m * 60), y: H - 12, "text-anchor": "middle", class: "axis-label" }, `${m} min`));
  }
  let y = null;
  if (lanes) {
    const lh = ih / series.length;
    series.forEach((S, k) => {
      const d = a.series[S.key];
      const yy = M.t + k * lh;
      svg.append(el("text", { x: M.l - 8, y: yy + lh / 2 + 4, "text-anchor": "end" }, S.label));
      svg.append(el("line", { class: "grid", x1: M.l, x2: M.l + iw, y1: yy + lh - 2, y2: yy + lh - 2 }));
      for (let i = 0; i < d.t.length - 1; i++) {
        if (d.active[i] !== 1) continue;
        svg.append(el("rect", { x: x(d.t[i]), y: yy + 4, width: Math.max(1, x(d.t[i + 1]) - x(d.t[i])), height: lh - 10,
          fill: `var(${S.color})` }));
      }
    });
  } else {
    const vals = series.flatMap((S) => a.series[S.key][metric]).filter((v) => typeof v === "number");
    const yMax = niceMax(Math.max(1, ...vals) * 1.1);
    y = (v) => M.t + ih - (v / yMax) * ih;
    for (let i = 0; i <= 4; i++) {
      const v = (yMax / 4) * i;
      svg.append(el("line", { class: i === 0 ? "baseline" : "grid", x1: M.l, x2: M.l + iw, y1: y(v), y2: y(v) }));
      svg.append(el("text", { x: M.l - 8, y: y(v) + 4, "text-anchor": "end" }, `${+v.toFixed(2)}${APP_UNIT[metric]}`));
    }
    for (const S of series) {
      const d = a.series[S.key];
      let seg = [];
      const flush = () => {
        if (seg.length > 1) svg.append(el("polyline", { points: seg.join(" "), fill: "none", stroke: `var(${S.color})`,
          "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
        seg = [];
      };
      d.t.forEach((tv, i) => {
        const v = d[metric][i];
        if (typeof v === "number") seg.push(`${x(tv)},${y(v)}`);
        else flush();  // unreachable or not reported: a gap, not a zero
      });
      flush();
    }
  }
  const events = (RUN.resources?.events || []).filter((e) => e.t >= t0 && e.t <= t1);
  for (const e of events) svg.append(el("line", { class: "event-mark", x1: x(e.t), x2: x(e.t), y1: M.t, y2: M.t + ih }));
  const cross = el("line", { class: "crosshair", y1: M.t, y2: M.t + ih, visibility: "hidden" });
  svg.append(cross);
  const hit = el("rect", { x: M.l, y: M.t, width: iw, height: ih, fill: "transparent", tabindex: 0 });
  hit.addEventListener("pointermove", (evt) => {
    const rect = svg.getBoundingClientRect();
    const tv = t0 + (((evt.clientX - rect.left) / rect.width) * W - M.l) / iw * (t1 - t0);
    cross.setAttribute("x1", x(tv));
    cross.setAttribute("x2", x(tv));
    cross.setAttribute("visibility", "visible");
    const rows = series.map((S) => {
      const d = a.series[S.key];
      let i = 0;
      while (i < d.t.length - 1 && Math.abs(d.t[i + 1] - tv) < Math.abs(d.t[i] - tv)) i++;
      const v = d[metric][i];
      const shown = v === null || v === undefined ? "unreachable"
        : metric === "active" ? (v ? "active" : "standby") : `${+Number(v).toFixed(2)} ${APP_UNIT[metric]}`.trim();
      return { color: `var(${S.color})`, value: shown, label: S.label };
    });
    const near = events.filter((e) => Math.abs(e.t - tv) <= 15).map((e) => EVENTS[e.name] || e.name);
    showTip(evt, `${(tv / 60).toFixed(1)} min into the run${near.length ? ` · ${near.join(", ")}` : ""}`, rows);
  });
  hit.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); hideTip(); });
  svg.append(hit);
  box.append(svg);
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
      c.append(docRef(t, "muted"));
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
  const runs = inRange().filter((r) => r.downtime_s && Object.keys(r.downtime_s).length);
  if (!runs.length) {
    box.append(el("div", { class: "empty" }, "No failover measurements in this range."));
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
    if (i >= 0) openRun(runs[i].run_id);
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
    const doc = el("div", { class: "doc" });
    doc.append(docRef(f, ""));
    body.append(doc);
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
    const a = el("a", { href: `#run=${r.run_id}` }, `#${r.run_number || r.run_id}`);
    a.addEventListener("click", (e) => { e.preventDefault(); openRun(r.run_id); });
    c.append(a);
    if (logsAvailable(r)) {
      c.append(document.createTextNode(" "));
      c.append(el("a", { href: r.run_url, class: "muted" }, "logs"));
    }
    tr.append(c);
    tr.append(el("td", {}, r.started.slice(0, 16).replace("T", " ")));
    const st = el("td");
    st.append(badge(r.verdict));
    if (r.failed_stage) st.append(el("span", { class: "muted" }, ` ${r.failed_stage}`));
    tr.append(st);
    const mode = el("td");
    mode.append(el("span", { class: "mode-tag" }, r.replication_mode || "single-writer"));
    tr.append(mode);
    for (const s of SERIES) tr.append(el("td", { class: "num" }, fmt(r.downtime_s?.[s.key], "")));
    tr.append(el("td", { class: "num" }, fmt(r.failback_s, "")));
    tr.append(el("td", { class: "num" }, r.store_lost === undefined || r.store_lost === null ? "—" : String(r.store_lost)));
    tr.append(el("td", {}, r.microshift || ""));
    tr.append(el("td", {}, shortSha(r.sha)));
    body.append(tr);
  }
}

// ------------------------------------------------------------- overview

let RANGE_H = 2160;  // hours (90 days, ~13 weekly runs); 0 = all runs
let MODE = "";  // replication mode filter; "" = both
let VER = null;  // test-definition version filter; null = all versions

const runMode = (r) => r.replication_mode || "single-writer";

function inTime() {
  if (!RANGE_H) return INDEX.runs;
  const cut = Date.now() - RANGE_H * 3600e3;
  return INDEX.runs.filter((r) => Date.parse(r.started) >= cut);
}

function inVersion(runs) {
  return VER === null ? runs : runs.filter((r) => r.tests_version === VER);
}

function inRange() {
  return inVersion(inTime()).filter((r) => !MODE || runMode(r) === MODE);
}

// Pass-rate status: green only without failures; yellow for occasional ones;
// red when the latest run failed or fewer than 90% passed.
function rateStatus(ok, total, lastFailed) {
  if (!total) return null;
  if (ok === total) return "pass";
  return lastFailed || ok / total < 0.9 ? "fail" : "warn";
}

function rateCell(ok, total, lastFailed) {
  const td = el("td", { class: "num" });
  const st = rateStatus(ok, total, lastFailed);
  if (!st) {
    td.append(document.createTextNode("—"));
    return td;
  }
  td.append(statusIcon(st), document.createTextNode(` ${pct(ok, total)}`));
  if (ok < total) td.append(el("span", { class: "muted" }, ` · ${total - ok} of ${total} not passed`));
  return td;
}

function quantile(values, q) {
  const a = values.filter((v) => typeof v === "number").sort((x, y) => x - y);
  if (!a.length) return null;
  const pos = (a.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  return a[lo] + (a[hi] - a[lo]) * (pos - lo);
}

const pct = (n, d) => (d ? `${Math.round((100 * n) / d)}%` : "—");
const byTestId = (a, b) => a.localeCompare(b, undefined, { numeric: true });

function statTile(label, value, unit, note, status) {
  const t = el("div", { class: "tile" });
  const l = el("div", { class: "label" });
  if (status) l.append(statusIcon(status), document.createTextNode(" "));
  l.append(document.createTextNode(label));
  t.append(l);
  const v = el("div", { class: "value" }, value === null || value === undefined ? "—" : String(value));
  if (unit) v.append(el("small", {}, ` ${unit}`));
  t.append(v);
  if (note) t.append(el("div", { class: "note" }, note));
  return t;
}

function timeAgo(iso) {
  const m = Math.round((Date.now() - Date.parse(iso)) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  if (m < 48 * 60) return `${Math.round(m / 60)} h ago`;
  return `${Math.round(m / 1440)} days ago`;
}

function renderOvTiles() {
  const box = $("#ov-tiles");
  box.replaceChildren();
  const runs = inRange();
  const pass = runs.filter((r) => r.verdict === "pass").length;
  const lastInRange = runs[runs.length - 1];
  const day = INDEX.runs.filter((r) => Date.parse(r.started) >= Date.now() - 86400e3).length;
  const web = runs.map((r) => r.downtime_s?.["route-http"]);
  const lostRuns = runs.filter((r) => typeof r.store_lost === "number");
  const lost = lostRuns.reduce((n, r) => n + r.store_lost, 0);
  const last = INDEX.runs[INDEX.runs.length - 1];
  $("#ov-meta").textContent = `${runs.length} of ${INDEX.runs.length} published runs in range`
    + (VER !== null ? ` (test definitions v${VER})` : "");
  box.append(
    statTile("Runs", runs.length, "", `${day} in the last 24 h`),
    statTile("Pass rate", pct(pass, runs.length), "",
      `${pass} passed · ${runs.length - pass} failed`,
      rateStatus(pass, runs.length, lastInRange && lastInRange.verdict !== "pass")),
    statTile("Web failover downtime, median", quantile(web, 0.5)?.toFixed(2), "s",
      `p95 ${quantile(web, 0.95)?.toFixed(2) ?? "—"} s · doc claims ~3 s`),
    statTile("OPC-UA failover RTO, median", quantile(runs.map((r) => r.opcua_rto_failover_s), 0.5)?.toFixed(2), "s",
      `node loss: median ${quantile(runs.map((r) => r.opcua_rto_nodeloss_s), 0.5)?.toFixed(2) ?? "—"} s · RPO ${
        quantile(runs.map((r) => r.opcua_rpo_nodeloss_s), 0.5)?.toFixed(1) ?? "—"} s`),
    statTile("Direct client switch, median", quantile(runs.map((r) => r.direct?.gap_s), 0.5)?.toFixed(2), "s",
      `T26 node loss, island client · same event via VIP: ${
        quantile(runs.map((r) => r.direct?.vip_rto_s), 0.5)?.toFixed(2) ?? "—"} s`),
    statTile("Lost acknowledged writes", lostRuns.length ? lost : null, "",
      `stateful store, ${lostRuns.length} runs`, lostRuns.length ? (lost === 0 ? "pass" : "fail") : null),
    statTile("Last run", last ? `#${last.run_number || last.run_id}` : null, "",
      last ? `${STATUS_LABEL[last.verdict]} · ${timeAgo(last.started)}` : "no runs yet", last?.verdict),
  );
  const early = Object.entries(INDEX.early_stops?.by_stage || {});
  if (early.length) {
    const n = early.reduce((a, [, c]) => a + c, 0);
    $("#ov-meta").textContent += ` · ${n} runs stopped before the tests (all time: ${
      early.map(([s, c]) => `${s} ${c}`).join(", ")}; last ${INDEX.early_stops.last?.slice(0, 10) || "?"}) are counted here, not published; see the workflow logs`;
  }
}

function renderStrip() {
  const box = $("#ov-strip");
  box.replaceChildren();
  const runs = inRange().slice(-200);
  if (!runs.length) {
    box.append(el("div", { class: "empty" }, "No runs in this range."));
    return;
  }
  const legend = el("div", { class: "legend" });
  for (const [label, cls] of [["Pass", "pass"], ["Fail", "fail"]]) {
    const item = el("span");
    item.append(el("span", { class: `sw rect cell-${cls}` }));
    item.append(document.createTextNode(label));
    legend.append(item);
  }
  const cells = el("div", { class: "cells" });
  for (const r of runs) {
    const cls = ["pass", "fail", "error"].includes(r.verdict) ? r.verdict : "other";
    const label = `Run #${r.run_number || r.run_id}, ${r.started.slice(0, 16).replace("T", " ")} UTC, ${STATUS_LABEL[r.verdict] || r.verdict}`
      + (r.failed_stage ? ` (stopped in ${r.failed_stage})` : "");
    const b = el("button", { type: "button", class: `cell cell-${cls}`, "aria-label": label });
    const show = (evt) => showTip(evt, label, [
      { value: fmt(r.downtime_s?.["route-http"]), label: "web failover downtime" },
      { value: `${r.counts?.pass ?? 0} / ${Object.values(r.counts || {}).reduce((a, n) => a + n, 0)}`, label: "tests passed" },
    ]);
    b.addEventListener("pointermove", show);
    b.addEventListener("focus", (e) => { const q = e.target.getBoundingClientRect(); show({ clientX: q.left, clientY: q.bottom }); });
    b.addEventListener("pointerleave", hideTip);
    b.addEventListener("blur", hideTip);
    b.addEventListener("click", () => openRun(r.run_id));
    cells.append(b);
  }
  box.append(legend, cells);
}

function renderTestTable() {
  const body = $("#ov-tests tbody");
  body.replaceChildren();
  const agg = {};
  for (const r of inRange()) {
    for (const [id, t] of Object.entries(r.tests || {})) {
      const a = (agg[id] ??= { runs: 0, pass: 0, fail: 0, values: [], lastFail: null, last: null, unit: t.u });
      a.runs += 1;
      if (t.s === "pass") a.pass += 1;
      if (t.s === "fail") { a.fail += 1; a.lastFail = r; }
      if (t.s === "pass" || t.s === "fail") a.last = t.s;  // runs are oldest first
      if (typeof t.v === "number") a.values.push(t.v);
    }
  }
  const ids = Object.keys(agg).sort((x, y) => agg[y].fail - agg[x].fail || byTestId(x, y));
  if (!ids.length) {
    const tr = el("tr");
    tr.append(el("td", { colspan: 7, class: "empty" }, "No per-test data yet (recorded from the next run on)."));
    body.append(tr);
    return;
  }
  for (const id of ids) {
    const a = agg[id];
    const gated = a.pass + a.fail;
    const tr = el("tr");
    const name = el("td");
    name.append(el("b", {}, id), el("br"), el("span", { class: "muted" }, INDEX.titles?.[id] || ""));
    tr.append(name);
    tr.append(el("td", { class: "num" }, String(a.runs)));
    tr.append(rateCell(a.pass, gated, a.last === "fail"));
    tr.append(el("td", { class: "num" }, String(a.fail)));
    tr.append(el("td", { class: "num" }, a.values.length ? fmt(quantile(a.values, 0.5), a.unit || "") : "—"));
    tr.append(el("td", { class: "num" }, a.values.length ? fmt(quantile(a.values, 0.95), a.unit || "") : "—"));
    const lf = el("td");
    if (a.lastFail) {
      const link = el("a", { href: `#run=${a.lastFail.run_id}` }, `#${a.lastFail.run_number || a.lastFail.run_id} · ${timeAgo(a.lastFail.started)}`);
      link.addEventListener("click", (e) => { e.preventDefault(); openRun(a.lastFail.run_id); });
      lf.append(link);
    } else lf.append(document.createTextNode("—"));
    tr.append(lf);
    body.append(tr);
  }
}

function renderDowntimeTable() {
  const body = $("#ov-downtime tbody");
  body.replaceChildren();
  const runs = inRange();
  for (const s of SERIES) {
    const v = runs.map((r) => r.downtime_s?.[s.key]).filter((x) => typeof x === "number");
    const tr = el("tr");
    const name = el("td");
    name.append(el("span", { class: "key", style: `background:var(${s.color})` }), document.createTextNode(s.label));
    tr.append(name);
    tr.append(el("td", { class: "num" }, String(v.length)));
    for (const q of [0, 0.5, 0.95, 1]) tr.append(el("td", { class: "num" }, v.length ? fmt(quantile(v, q)) : "—"));
    tr.append(el("td", { class: "num" }, pct(v.filter((x) => x <= 5).length, v.length)));
    body.append(tr);
  }
}

function renderModeTable() {
  const body = $("#ov-modes tbody");
  body.replaceChildren();
  for (const mode of ["single-writer", "islands"]) {
    const runs = inVersion(inTime()).filter((r) => runMode(r) === mode);
    const pass = runs.filter((r) => r.verdict === "pass").length;
    const lastMode = runs[runs.length - 1];
    const t24 = {};
    runs.forEach((r) => { const s = r.tests?.T24?.s; if (s) t24[s] = (t24[s] || 0) + 1; });
    const sb = runs.map((r) => r.splitbrain || {});
    const sum = (f) => sb.reduce((n, m) => n + (f(m) || 0), 0);
    const tr = el("tr");
    tr.append(el("td", {}, mode), el("td", { class: "num" }, String(runs.length)));
    tr.append(rateCell(pass, runs.length, lastMode && lastMode.verdict !== "pass"));
    const t = el("td");
    for (const [s, n] of Object.entries(t24)) { t.append(badge(s), document.createTextNode(` ${n}  `)); }
    if (!Object.keys(t24).length) t.append(document.createTextNode("—"));
    tr.append(t);
    tr.append(el("td", { class: "num" }, fmt(quantile(sb.map((m) => m.reconverged_after_s), 0.5))));
    tr.append(el("td", { class: "num" }, runs.length ? String(sum((m) => (m.plc_writes_lost || 0) + (m.store_lost || 0))) : "—"));
    tr.append(el("td", { class: "num" }, runs.length ? String(sum((m) => (m.plc_discarded || 0) + (m.store_discarded || 0))) : "—"));
    body.append(tr);
  }
}

function renderResOverview() {
  const body = $("#ov-res tbody");
  body.replaceChildren();
  const runs = inRange().filter((r) => r.resources && Object.keys(r.resources).length);
  if (!runs.length) {
    const tr = el("tr");
    tr.append(el("td", { colspan: 6, class: "empty" }, "No resource samples in this range (recorded from the next run on)."));
    body.append(tr);
    return;
  }
  const rows = [...LAYERS, { key: "node", label: "Node total", parts: ["node"] }];
  for (const L of rows) {
    const tr = el("tr", L.key === "node" ? { class: "total" } : {});
    const name = el("td");
    if (L.color) name.append(el("span", { class: "key", style: `background:var(${L.color})` }));
    name.append(document.createTextNode(L.label));
    tr.append(name);
    for (const node of ["node01", "node02"]) {
      const per = (f) => runs.map((r) => {
        const lay = r.resources[node];
        if (!lay) return null;
        const keys = L.prefix ? Object.keys(lay).filter((k) => k.startsWith(L.prefix)) : L.parts;
        const vals = keys.map((k) => lay[k]?.[f]).filter((v) => typeof v === "number");
        return vals.length ? vals.reduce((a, b) => a + b, 0) : null;
      });
      const cpu = quantile(per("cpu"), 0.5);
      const mem = quantile(per("mem"), 0.5);
      tr.append(el("td", { class: "num" }, cpu === null ? "—" : `${Math.round(cpu)} m`));
      tr.append(el("td", { class: "num" }, mem === null ? "—" : `${Math.round(mem)} MB`));
    }
    tr.append(el("td", { class: "num" }, String(runs.length)));
    body.append(tr);
  }
}

function renderAppOverview() {
  const body = $("#ov-app tbody");
  body.replaceChildren();
  const ms = (v) => (v === null ? "—" : `${Number(v).toFixed(1)} ms`);
  const cnt = (v) => (v === null ? "—" : String(Math.round(v)));
  for (const mode of ["single-writer", "islands"]) {
    const runs = inVersion(inTime()).filter((r) => runMode(r) === mode && r.app && Object.keys(r.app).length);
    const med = (k) => quantile(runs.map((r) => r.app[k]), 0.5);
    const tr = el("tr");
    tr.append(el("td", {}, mode), el("td", { class: "num" }, String(runs.length)),
      el("td", { class: "num" }, ms(med("store_write_p95_ms"))), el("td", { class: "num" }, ms(med("plc_write_p95_ms"))),
      el("td", { class: "num" }, ms(med("probe_web_p95_ms"))), el("td", { class: "num" }, cnt(med("store_lag_max"))),
      el("td", { class: "num" }, cnt(med("plc_lag_max"))), el("td", { class: "num" }, ms(med("store_repl_rtt_p95_ms"))),
      el("td", { class: "num" }, ms(med("plc_repl_rtt_p95_ms"))));
    body.append(tr);
  }
}

function renderOverview() {
  renderOvTiles();
  renderStrip();
  renderModeTable();
  renderAppOverview();
  renderResOverview();
  renderTestTable();
  renderDowntimeTable();
  renderTrend();
  renderHistory();
}

// ------------------------------------------------------------- why it matters
// Product view: the same published runs, summarised for PM and field teams.
// Numbers are computed here from data/index.json; nothing is hard-coded.

const WHY_DAYS = 90;
const LEAD_S = 3;  // every timeline starts 3 s before its trigger (run_tests.py: t_client - 3)
const GITHUB = "https://github.com/arthur-r-oliveira/1n1-microshift-ci/blob/main/";
let FINDINGS = [];
let SCENE_RUN = null;
const SCENE = { ev: "failover", t: 0, playing: false, raf: 0, last: 0, d: null, started: false };
// Environment facts (RHEL release, VM size): the replay's run, else the latest loaded run.
const envRun = () => (SCENE_RUN?.environment ? SCENE_RUN : RUN);
const reducedMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

// Runs of the current test definitions in the last WHY_DAYS days, independent of the CI results filters.
function whyRuns() {
  const vers = INDEX.runs.map((r) => r.tests_version).filter((v) => typeof v === "number");
  const cur = vers.length ? Math.max(...vers) : null;
  const cut = Date.now() - WHY_DAYS * 86400e3;
  return INDEX.runs.filter((r) => Date.parse(r.started) >= cut && (cur === null || r.tests_version === cur));
}

const day = (iso) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const span = (runs) => (runs.length ? `${runs.length} runs, ${day(runs[0].started)} – ${day(runs[runs.length - 1].started)}` : "no runs");
const testVals = (runs, id) => runs.map((r) => r.tests?.[id]?.v).filter((v) => typeof v === "number");
const med = (vals) => quantile(vals, 0.5);
const f1 = (v) => (v === null || v === undefined ? "—" : Number(v).toFixed(1));
const f2 = (v) => (v === null || v === undefined ? "—" : Number(v).toFixed(2));

function renderWhyTiles() {
  const runs = whyRuns();
  const box = $("#why-tiles");
  box.replaceChildren();
  const last = INDEX.runs[INDEX.runs.length - 1];
  $("#why-meta").textContent = runs.length
    ? `Live from ${span(runs)}, current test definitions. Last run #${last.run_number || last.run_id}, ${timeAgo(last.started)}.`
    : "No CI runs published yet.";
  if (!runs.length) return;
  const t05 = testVals(runs, "T05");
  const t20 = testVals(runs, "T20");
  const lostRuns = runs.filter((r) => typeof r.store_lost === "number");
  const clean = lostRuns.filter((r) => r.store_lost === 0).length;
  const pass = runs.filter((r) => r.verdict === "pass").length;
  const versions = [...new Set(runs.map((r) => (r.microshift || "").split("-")[0]).filter(Boolean))].sort(byTestId);
  box.append(
    statTile("Planned maintenance: service back on Node 02", f1(med(t05)), "s",
      `Median time to Node 02's first answer after MicroShift is stopped on Node 01 (T05), ${t05.length} runs. `
      + `Range ${f1(Math.min(...t05))}–${f1(Math.max(...t05))} s. The article says about 3 s.`),
    statTile("Unplanned node loss: plant data flowing again", f1(med(t20)), "s",
      `Median time until the OPC UA client gets data from Node 02 after Node 01 drops off the network without warning (T20), ${t20.length} runs. `
      + `Range ${f1(Math.min(...t20))}–${f1(Math.max(...t20))} s.`),
    statTile("Planned failovers with no acknowledged write lost", `${clean} of ${lostRuns.length}`, "runs",
      `Stateful store written 20 times a second through failover and failback (T14, T15).`
      + (clean < lostRuns.length ? ` ${lostRuns.length - clean} runs lost writes: see CI results.` : ""),
      clean === lostRuns.length ? "pass" : "warn"),
    statTile("Runs passing every check", pct(pass, runs.length), "",
      `${pass} of ${runs.length} runs. Tested on MicroShift ${versions.join(", ") || "—"}`
      + (envRun()?.environment?.rhel ? `, ${envRun().environment.rhel.replace("Red Hat Enterprise Linux release", "RHEL").replace(/ \(.*\)/, "")}` : "")
      + `, keepalived ${(last.keepalived || "—").split("-")[0]}.`),
  );
}

// One test's record in the given runs: "T18 219/221".
function testRecord(runs, id) {
  const have = runs.filter((r) => r.tests?.[id]);
  const ok = have.filter((r) => r.tests[id].s === "pass").length;
  return { id, ok, n: have.length };
}

const PERSONAS = [
  { who: "Plant and OT operators",
    gets: "The simulated PLC keeps its process state and setpoints when the active node stops or drops off the network. The OPC UA client reconnects on its own, and the PLC's data survives a pod restart.",
    tests: ["T18", "T19", "T20", "T22"] },
  { who: "Edge site IT",
    gets: "Patch or restart one node while the other serves. Service moves back to Node 01 on its own afterwards. One rule: never restart both at once, because that is a full outage.",
    tests: ["T05", "T06", "T08", "T10"] },
  { who: "Red Hat field teams and SAs",
    gets: "A recipe rebuilt from scratch on every run, with the MicroShift, RHEL and keepalived versions it was tested on. This page can be shown to a customer as it is.",
    tests: ["T01", "T02", "T03", "T09"] },
  { who: "Support and the KCS author",
    gets: "Each difference between the article and a working setup is written up as a finding, with the runs it rests on.",
    tests: [], findings: true },
];

function renderPersonas() {
  const runs = whyRuns();
  const box = $("#why-personas");
  box.replaceChildren();
  for (const p of PERSONAS) {
    const c = el("article", { class: "persona" });
    c.append(el("h3", {}, p.who), el("p", {}, p.gets));
    const ev = el("p", { class: "evidence" });
    if (p.findings) {
      const major = FINDINGS.filter((f) => f.severity === "major").length;
      ev.append(document.createTextNode(FINDINGS.length
        ? `${FINDINGS.length} findings for the article author (${major} major).`
        : "Findings not loaded."));
    } else {
      const recs = p.tests.map((id) => testRecord(runs, id)).filter((r) => r.n);
      const all = recs.every((r) => r.ok === r.n);
      ev.append(statusIcon(all ? "pass" : "warn"), document.createTextNode(" "));
      ev.append(document.createTextNode(recs.map((r) => `${r.id} ${r.ok}/${r.n}`).join(" · ") + " runs passed"));
    }
    c.append(ev);
    box.append(c);
  }
}

function renderTradeoffs() {
  const runs = whyRuns();
  const ul = $("#why-trade");
  ul.replaceChildren();
  const bySplit = (mode) => runs.filter((r) => runMode(r) === mode && r.splitbrain);
  const sw = bySplit("single-writer");
  const isl = bySplit("islands");
  const sbMed = (rs, k) => {
    const v = med(rs.map((r) => r.splitbrain[k]).filter((x) => typeof x === "number"));
    return v === null ? "—" : String(Math.round(v));
  };
  const appfail = runs.map((r) => r.opcua_appfail_outage_s).filter((v) => typeof v === "number");
  const t10 = testVals(runs, "T10");
  const items = [
    ["Applications must replicate their own data.",
      " There is no shared storage and no shared etcd. The CI's store and PLC replicate to their peer themselves (T13, T21). An off-the-shelf stateful app needs its own replication, or it loses data on a node loss."],
    ["keepalived watches MicroShift, not the application.",
      ` When only the PLC pod crashed, clients saw a median ${f1(med(appfail))} s outage (${appfail.length} runs) until Kubernetes restarted it on the same node. The VIP didn't move (T23). Add an application check to keepalived if that matters.`],
    ["A split brain costs data unless the application is built for it.",
      ` When the nodes lose each other for 30 s, both serve. In single-writer mode a median of ${sbMed(sw, "store_lost")} store writes and ${sbMed(sw, "plc_writes_lost")} PLC writes per split were discarded and reported (${sw.length} runs). In islands mode, where each side keeps its own plant segment and merges on heal, a median of ${sbMed(isl, "store_lost")} were lost (${isl.length} runs) (T24).`],
    ["Never restart both nodes at once.",
      ` Restarting MicroShift on both nodes together took the service down for a median ${f1(med(t10))} s (${t10.length} runs, T10).`],
    ["Two clusters to run, not one.",
      " Each node has its own Kubernetes API. Argo CD keeps the deployments identical (T09), but upgrades and configuration changes are done node by node."],
  ];
  for (const [head, body] of items) {
    const li = el("li");
    li.append(el("b", {}, head), document.createTextNode(body));
    ul.append(li);
  }
}

// Measured footprint: one stacked bar per measure (CPU, memory), layers in LAYERS order.
function renderFootprint() {
  const box = $("#why-foot");
  box.replaceChildren();
  const runs = whyRuns().filter((r) => r.resources?.node01);
  if (!runs.length) {
    box.append(el("div", { class: "empty" }, "No resource samples yet."));
    $("#why-foot-note").textContent = "";
    return;
  }
  const layerMed = (L, f) => med(runs.map((r) => {
    const lay = r.resources.node01;
    const keys = L.prefix ? Object.keys(lay).filter((k) => k.startsWith(L.prefix)) : L.parts;
    const vals = keys.map((k) => lay[k]?.[f]).filter((v) => typeof v === "number");
    return vals.length ? vals.reduce((a, b) => a + b, 0) : null;
  }));
  const nodeMed = (f) => med(runs.map((r) => r.resources.node01.node?.[f]));
  const rowsDef = [
    { f: "cpu", label: "CPU", unit: "millicores", fmt: (v) => `${Math.round(v)} m`, cap: 2000, capLabel: "2 cores" },
    { f: "mem", label: "Memory", unit: "MB", fmt: (v) => `${Math.round(v)} MB` },
  ];
  $("#why-foot-note").textContent = `Median across ${span(runs)} of each run's average, sampled every 5 s during the tests. `
    + `The whole node, test workloads included, averaged ${Math.round(nodeMed("cpu"))} millicores of CPU and ${Math.round(nodeMed("mem"))} MB of memory (working set). `
    + (envRun()?.resources?.nodes?.node01?.ncpu
      ? `The lab nodes are VMs with ${envRun().resources.nodes.node01.ncpu} vCPUs and ${
        Math.round(envRun().resources.nodes.node01.mem_total_mb / 1024)} GB of RAM each.`
      : "");

  const legend = el("div", { class: "legend" });
  for (const L of LAYERS) {
    const it = el("span");
    it.append(el("span", { class: "sw rect", style: `background:var(${L.color})` }), document.createTextNode(L.label));
    legend.append(it);
  }
  box.append(legend);

  const W = Math.max(box.clientWidth, 420);
  const M = { t: 8, r: 16, b: 8, l: 80 };
  const barH = 26;
  const rowH = barH + 34;
  const H = M.t + rowsDef.length * rowH + M.b;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Node 01 CPU and memory per layer, median of run averages" });
  rowsDef.forEach((R, i) => {
    const segs = LAYERS.map((L) => ({ L, v: layerMed(L, R.f) || 0 }));
    const total = segs.reduce((a, s) => a + s.v, 0);
    const max = niceMax(total);
    const iw = W - M.l - M.r;
    const x = (v) => M.l + (v / max) * iw;
    const y0 = M.t + i * rowH;
    svg.append(el("text", { x: M.l - 10, y: y0 + barH / 2 + 4, "text-anchor": "end" }, R.label));
    for (const tv of [0, max / 2, max]) {
      svg.append(el("line", { class: tv ? "grid" : "baseline", x1: x(tv), x2: x(tv), y1: y0 - 2, y2: y0 + barH + 2 }));
      svg.append(el("text", { x: x(tv), y: y0 + barH + 18, "text-anchor": tv === max ? "end" : tv ? "middle" : "start", class: "axis-label" }, R.fmt(tv)));
    }
    let acc = 0;
    segs.forEach((s, si) => {
      if (s.v <= 0) return;
      const x0 = x(acc) + (si ? 1 : 0);
      const w = Math.max(1, x(acc + s.v) - x(acc) - 2);  // 2px surface gap between segments
      const r = el("rect", { x: x0, y: y0, width: w, height: barH, rx: Math.min(4, w / 2), fill: `var(${s.L.color})`, tabindex: 0 });
      const show = (evt) => showTip(evt, `Node 01 · ${R.label}`, [
        { color: `var(${s.L.color})`, value: R.fmt(s.v), label: s.L.label },
        { value: pct(s.v, total), label: "of the measured total" },
      ]);
      r.addEventListener("pointermove", show);
      r.addEventListener("focus", (e) => { const b = e.target.getBoundingClientRect(); show({ clientX: b.left + b.width / 2, clientY: b.top }); });
      r.addEventListener("pointerleave", hideTip);
      r.addEventListener("blur", hideTip);
      svg.append(r);
      acc += s.v;
    });
  });
  box.append(svg);
}

// --- animated failover: replay of one run's 100 ms samples

const SCENE_EVENTS = {
  failover: { what: "Planned stop: systemctl stop microshift on Node 01, as for an upgrade. keepalived's health check (every 2 s) fails, Node 01 sends a priority-0 advert and Node 02 takes the VIP at once." },
  "opcua-nodeloss": { what: "Node loss: Node 01 drops off the network with no warning (no priority-0 advert reaches Node 02). Node 02 only takes the VIP after VRRP's master-down interval: 3 missed adverts plus skew, 3.61 s." },
};

function sceneData(run, ev) {
  const rows = run?.timelines?.[ev]?.["route-http"];
  if (!rows?.length) return null;
  const [n1, n2] = run.environment?.nodes || ["node01", "node02"];
  const after = rows.filter((s) => s[0] >= LEAD_S);
  const firstFail = after.find((s) => !s[1])?.[0] ?? null;
  const sw = after.find((s) => s[1] && s[2] === n2)?.[0] ?? null;
  // Every unanswered request after the trigger: Node 02's first answer isn't always the end of the gap.
  const lost = after.filter((s) => !s[1]).length;
  return { rows, n1, n2, tr: LEAD_S, firstFail, sw, lost, dur: rows[rows.length - 1][0] + 0.1, planned: ev === "failover" };
}

// Scene geometry (viewBox units).
const SC = { W: 800, H: 290, client: { x: 20, y: 105, w: 170, h: 80 }, vipX: 330, node: { x: 470, w: 300, h: 96 }, y1: 30, y2: 164 };
const nodeMid = (i) => (i === 1 ? SC.y1 : SC.y2) + SC.node.h / 2;

function buildScene() {
  const box = $("#scene");
  box.replaceChildren();
  const d = SCENE.d;
  if (!d) {
    box.append(el("div", { class: "empty" }, "No sample timeline for this event in the latest passing run."));
    return;
  }
  const svg = el("svg", { viewBox: `0 0 ${SC.W} ${SC.H}`, role: "img", "aria-label": "Animated failover replay; the caption below describes each step" });
  const g = (cls) => { const n = el("g", { class: cls }); svg.append(n); return n; };
  const links = g("links");
  SCENE.linkA = el("line", { class: "scene-link", x1: SC.client.x + SC.client.w, y1: SC.client.y + SC.client.h / 2 });
  SCENE.linkB = el("line", { class: "scene-link" });
  links.append(SCENE.linkA, SCENE.linkB);
  // Client
  const c = g("client");
  c.append(el("rect", { class: "scene-box", x: SC.client.x, y: SC.client.y, width: SC.client.w, height: SC.client.h, rx: 10 }));
  c.append(el("text", { class: "scene-title", x: SC.client.x + 14, y: SC.client.y + 30 }, "Client"));
  c.append(el("text", { class: "scene-sub", x: SC.client.x + 14, y: SC.client.y + 52 }, "HMI, app or PLC reader"));
  c.append(el("text", { class: "scene-sub", x: SC.client.x + 14, y: SC.client.y + 68 }, "uses one address: the VIP"));
  // Nodes
  SCENE.nodes = {};
  for (const [i, y] of [[1, SC.y1], [2, SC.y2]]) {
    const ng = g(`node n${i}`);
    const rect = el("rect", { class: "scene-box node-box", x: SC.node.x, y, width: SC.node.w, height: SC.node.h, rx: 10 });
    const bar = el("rect", { x: SC.node.x, y, width: 6, height: SC.node.h, rx: 3, fill: `var(--series-${i})` });
    ng.append(rect, bar);
    ng.append(el("text", { class: "scene-title", x: SC.node.x + 20, y: y + 30 }, `Node 0${i}`));
    ng.append(el("text", { class: "scene-sub", x: SC.node.x + 20, y: y + 50 }, "MicroShift + keepalived"));
    const role = el("text", { class: "scene-role", x: SC.node.x + 20, y: y + 76 });
    ng.append(role);
    SCENE.nodes[i] = { g: ng, rect, role };
  }
  // VRRP heartbeat between the nodes
  const hx = SC.node.x + SC.node.w - 40;
  SCENE.hb = el("line", { class: "scene-hb", x1: hx, x2: hx, y1: SC.y1 + SC.node.h, y2: SC.y2 });
  SCENE.hbDot = el("circle", { class: "scene-hb-dot", cx: hx, r: 4 });
  SCENE.hbLabel = el("text", { class: "scene-sub", x: hx - 10, y: (SC.y1 + SC.node.h + SC.y2) / 2 + 4, "text-anchor": "end" }, "VRRP adverts, every 1 s");
  g("hb").append(SCENE.hb, SCENE.hbDot, SCENE.hbLabel);
  // Request dots (a fixed pool; positions are a pure function of time, so scrubbing works)
  const dots = g("dots");
  SCENE.dots = Array.from({ length: 8 }, () => { const n = el("circle", { r: 5, class: "scene-dot" }); dots.append(n); return n; });
  // VIP badge
  SCENE.vip = el("g", { class: "scene-vip" });
  SCENE.vip.append(el("circle", { r: 24 }), el("text", { "text-anchor": "middle", y: 5 }, "VIP"));
  svg.append(SCENE.vip);
  box.append(svg);
}

function vipY(t) {
  const d = SCENE.d;
  if (d.sw === null || t < d.sw) return nodeMid(1);
  const p = Math.min(1, (t - d.sw) / 0.4);
  return nodeMid(1) + (nodeMid(2) - nodeMid(1)) * (1 - (1 - p) * (1 - p));
}

function drawScene() {
  const d = SCENE.d;
  if (!d || !SCENE.vip) return;
  const t = SCENE.t;
  const { tr, firstFail, sw, planned } = d;
  const cx = SC.client.x + SC.client.w;
  const cy = SC.client.y + SC.client.h / 2;
  const vy = vipY(t);
  const owner = sw !== null && t >= sw ? 2 : 1;
  SCENE.vip.setAttribute("transform", `translate(${SC.vipX},${vy})`);
  const gap = t >= (planned ? (firstFail ?? Infinity) : tr) && (sw === null || t < sw);
  SCENE.vip.classList.toggle("moving", gap);
  SCENE.linkA.setAttribute("x2", SC.vipX - 24);
  SCENE.linkA.setAttribute("y2", vy);
  SCENE.linkB.setAttribute("x1", SC.vipX + 24);
  SCENE.linkB.setAttribute("y1", vy);
  SCENE.linkB.setAttribute("x2", SC.node.x);
  SCENE.linkB.setAttribute("y2", nodeMid(owner));
  SCENE.linkB.classList.toggle("off", gap);

  // Node roles
  const n1Down = planned ? firstFail !== null && t >= firstFail : t >= tr;
  let r1 = "MASTER · holds the VIP, answers";
  if (planned && t >= tr && !n1Down) r1 = "MicroShift stopping · its pods still answer";
  else if (planned && n1Down) r1 = "FAULT · health check failed, VIP released";
  else if (!planned && n1Down) r1 = "Unreachable · no warning sent";
  SCENE.nodes[1].role.textContent = r1;
  SCENE.nodes[1].g.classList.toggle("down", n1Down);
  SCENE.nodes[1].g.classList.toggle("lost", !planned && n1Down);
  SCENE.nodes[2].role.textContent = owner === 2 ? "MASTER · took the VIP, answers" : gap ? "BACKUP · about to take over" : "BACKUP · standing by";
  SCENE.nodes[2].g.classList.toggle("active", owner === 2);
  SCENE.nodes[1].g.classList.toggle("active", owner === 1 && !n1Down);

  // Heartbeat: an advert per second from the MASTER while Node 01 is up.
  const hbOn = !n1Down || owner === 2;
  const y1 = SC.y1 + SC.node.h;
  const y2 = SC.y2;
  const ph = t % 1;
  const down = owner === 1;  // adverts flow from the MASTER to the BACKUP
  SCENE.hbDot.setAttribute("cy", down ? y1 + (y2 - y1) * ph : y2 - (y2 - y1) * ph);
  SCENE.hbDot.style.display = hbOn ? "" : "none";
  SCENE.hb.classList.toggle("broken", !planned && n1Down && owner === 1);
  SCENE.hbLabel.textContent = !planned && n1Down && owner === 1 ? "adverts stopped: waiting 3.61 s"
    : planned && n1Down && owner === 1 ? "priority-0 advert: take over now" : "VRRP adverts, every 1 s";

  // Request dots: each 100 ms sample travels client → VIP → node in 0.5 s; failed ones stop at the VIP.
  const travel = 0.5;
  const live = d.rows.filter((s) => s[0] <= t && s[0] > t - travel);
  SCENE.dots.forEach((n, i) => {
    const s = live[i];
    if (!s) { n.style.display = "none"; return; }
    n.style.display = "";
    const p = (t - s[0]) / travel;
    const target = s[2] === d.n2 ? 2 : 1;
    const vyS = vipY(s[0]);
    let x; let y;
    if (p < 0.5 || !s[1]) {
      // Failed requests stop short of the VIP badge (at its edge), then fade.
      const q = Math.min(s[1] ? 1 : 0.82, p / 0.5);
      x = cx + (SC.vipX - cx) * q;
      y = cy + (vyS - cy) * q;
    } else {
      const q = (p - 0.5) / 0.5;
      x = SC.vipX + (SC.node.x - SC.vipX) * q;
      y = vyS + (nodeMid(target) - vyS) * q;
    }
    n.setAttribute("cx", x);
    n.setAttribute("cy", y);
    n.setAttribute("fill", s[1] ? `var(--series-${target})` : "var(--critical)");
    n.style.opacity = s[1] ? 1 : String(Math.max(0, 1 - Math.max(0, p - 0.5) * 2));
  });

  // Caption (the player sets the clock and the slider)
  let cap;
  if (t < tr) cap = "Node 01 holds the VIP and answers every request.";
  else if (owner === 2) {
    cap = `Node 02 holds the VIP and answers. First answer ${f1(sw - tr)} s after the trigger. In all, ${d.lost} requests (${f1(d.lost * 0.1)} s) got no answer.`;
  } else if (planned && !n1Down) {
    cap = "MicroShift is stopping on Node 01. Its pods keep answering until keepalived's next health check fails (at most 2 s).";
  } else if (planned) {
    cap = "The check failed: Node 01 gives up the VIP with a priority-0 advert, so Node 02 takes over without waiting. Requests in flight get no answer.";
  } else {
    cap = "Node 01 is gone, but Node 02 can't tell a lost node from a slow one. It waits for 3 missed adverts before it takes the VIP.";
  }
  const capEl = $("#scene-caption");
  if (capEl.textContent !== cap) capEl.textContent = cap;
  drawStrip();
}

// Strip under the scene: one cell per 100 ms sample, revealed up to the current time.
function drawStrip() {
  const box = $("#scene-strip");
  const d = SCENE.d;
  if (!d) { box.replaceChildren(); return; }
  if (!SCENE.strip || SCENE.strip.d !== d || SCENE.strip.w !== box.clientWidth) {
    box.replaceChildren();
    const legend = el("div", { class: "legend" });
    for (const [label, color] of [["Node 01 answered", "--series-1"], ["Node 02 answered", "--series-2"], ["No answer", "--critical"]]) {
      const it = el("span");
      it.append(el("span", { class: "sw rect", style: `background:var(${color})` }), document.createTextNode(label));
      legend.append(it);
    }
    const W = Math.max(box.clientWidth, 420);
    const M = { l: 8, r: 8, t: 18, b: 22 };
    const H = M.t + 22 + M.b;
    const x = (t) => M.l + (t / d.dur) * (W - M.l - M.r);
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Request outcomes: first answer from Node 02 ${f1(d.sw - d.tr)} s after the trigger` });
    const cells = d.rows.map((s) => {
      const fill = !s[1] ? "var(--critical)" : s[2] === d.n2 ? "var(--series-2)" : "var(--series-1)";
      const r = el("rect", { x: x(s[0]) + 0.5, y: M.t, width: Math.max(1, x(0.1) - x(0) - 1), height: 22, rx: 1.5, fill });
      svg.append(r);
      return { t: s[0], r };
    });
    svg.append(el("line", { class: "baseline", x1: x(d.tr), x2: x(d.tr), y1: M.t - 6, y2: M.t + 28 }));
    svg.append(el("text", { x: x(d.tr), y: M.t - 8, "text-anchor": "middle", class: "axis-label" }, "trigger"));
    const swMark = d.sw === null ? null : el("g");
    if (swMark) {
      swMark.append(el("line", { class: "ref", x1: x(d.sw), x2: x(d.sw), y1: M.t - 6, y2: M.t + 28 }));
      swMark.append(el("text", { x: x(d.sw), y: H - 6, "text-anchor": "middle" }, `Node 02 answers, +${f1(d.sw - d.tr)} s`));
      svg.append(swMark);
    }
    box.append(legend, svg);
    SCENE.strip = { d, w: box.clientWidth, cells, swMark };
  }
  for (const c of SCENE.strip.cells) c.r.style.visibility = c.t <= SCENE.t ? "visible" : "hidden";
  if (SCENE.strip.swMark) SCENE.strip.swMark.style.visibility = d.sw !== null && SCENE.t >= d.sw ? "visible" : "hidden";
}

function setSceneEvent(ev) {
  SCENE.ev = ev;
  for (const b of document.querySelectorAll("#scene-card .seg button")) b.setAttribute("aria-pressed", String(b.dataset.ev === ev));
  SCENE.d = sceneData(SCENE_RUN, ev);
  SCENE.strip = null;
  $("#scene-what").textContent = SCENE_EVENTS[ev].what;
  $("#scene-src").textContent = SCENE_RUN
    ? `Replay of run #${SCENE_RUN.run_number || SCENE_RUN.run_id}, ${day(SCENE_RUN.started)}, ${runMode(SCENE_RUN)} mode, at real speed.`
    : "";
  buildScene();
  VIP_PLAYER.load(SCENE.d ? SCENE.d.dur : 0);
}

// A time-driven player for one card: Play/Pause/Replay, a scrub slider and a clock.
// draw(t) renders frame t (0..dur), so scrubbing and reduced motion (final frame) come free.
const PLAYERS = [];
function makePlayer(prefix, draw, clockText) {
  const btn = $(`#${prefix}-play`);
  const slider = $(`#${prefix}-t`);
  const clock = $(`#${prefix}-clock`);
  const p = { t: 0, dur: 0, playing: false, raf: 0, last: 0, started: false };
  p.set = (t) => {
    p.t = Math.max(0, Math.min(p.dur, t));
    slider.value = p.t.toFixed(1);
    clock.textContent = p.dur ? clockText(p.t) : "—";
    draw(p.t);
  };
  p.pause = (label = "Play") => {
    p.playing = false;
    cancelAnimationFrame(p.raf);
    btn.textContent = label;
  };
  p.load = (dur) => {
    p.pause();
    p.dur = dur || 0;
    slider.max = p.dur.toFixed(1);
    slider.disabled = !p.dur;
    btn.disabled = !p.dur;
    p.set(reducedMotion() ? p.dur : 0);
  };
  p.play = () => {
    if (!p.dur) return;
    if (p.t >= p.dur - 0.05) p.t = 0;
    p.playing = true;
    p.started = true;
    p.last = performance.now();
    btn.textContent = "Pause";
    const step = (now) => {
      if (!p.playing) return;
      p.set(p.t + (now - p.last) / 1000);
      p.last = now;
      if (p.t >= p.dur) { p.pause("Replay"); return; }
      p.raf = requestAnimationFrame(step);
    };
    p.raf = requestAnimationFrame(step);
  };
  btn.addEventListener("click", () => (p.playing ? p.pause() : p.play()));
  slider.addEventListener("input", (e) => { p.pause(); p.set(Number(e.target.value)); });
  PLAYERS.push(p);
  return p;
}
const relClock = (rel) => `${rel >= 0 ? "+" : "−"}${Math.abs(rel).toFixed(1)} s ${rel >= 0 ? "after" : "before"} the trigger`;
let VIP_PLAYER = null;

// Segmented buttons (aria-pressed) with one handler.
function setPressed(id, v) {
  for (const b of document.querySelectorAll(`#${id} button`)) b.setAttribute("aria-pressed", String(b.dataset.v === v));
}
function segGroup(id, onPick) {
  for (const b of document.querySelectorAll(`#${id} button`)) {
    b.addEventListener("click", () => { setPressed(id, b.dataset.v); onPick(b.dataset.v); });
  }
}

function initScene() {
  VIP_PLAYER = makePlayer("scene", (t) => { SCENE.t = t; drawScene(); }, (t) => relClock(t - LEAD_S));
  for (const b of document.querySelectorAll("#scene-card .seg button")) {
    b.addEventListener("click", () => { setSceneEvent(b.dataset.ev); if (!reducedMotion()) VIP_PLAYER.play(); });
  }
  initDirect();
  initRepl();
  $("#scene-open").addEventListener("click", async (e) => {
    e.preventDefault();
    if (!SCENE_RUN) return;
    await openRun(SCENE_RUN.run_id);
    $("#event-select").value = SCENE.ev;
    renderTimeline();
    $("#timeline").scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "start" });
  });
  for (const a of document.querySelectorAll("#view-why [data-view]")) {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      const v = a.dataset.view;
      if (v === "details" && RUN) history.replaceState(null, "", `#run=${RUN.run_id}`);
      else history.replaceState(null, "", `#${v}`);
      showView(v);
      window.scrollTo(0, 0);
    });
  }
}

// Full run documents, fetched once.
const RUN_CACHE = {};
async function fullRun(id) {
  if (RUN?.run_id === id) return RUN;
  if (!RUN_CACHE[id]) RUN_CACHE[id] = await getJSON(`data/runs/${id}.json`);
  return RUN_CACHE[id];
}
// Newest run (of the first `limit` matching the index filter) whose full document passes `test`.
// Partial runs (a local KVM run of one test group, say) lack most data, hence the look-back.
async function findRun(filter, test, limit = 20) {
  for (const r of [...INDEX.runs].reverse().filter(filter).slice(0, limit)) {
    try {
      const full = await fullRun(r.run_id);
      if (test(full)) return full;
    } catch { /* not published in detail (offline copy): try the next one */ }
  }
  return null;
}

// The run the VIP replay uses: the latest passing run with both timelines.
const loadSceneRun = () => findRun((r) => r.verdict === "pass",
  (f) => f.timelines?.failover && f.timelines?.["opcua-nodeloss"]);

const nodeName = (n) => (n === "node02" ? "Node 02" : n === "node01" ? "Node 01" : "—");
const nodeIdx = (n) => (n === "node02" ? 2 : 1);
const runRef = (run) => `run #${run.run_number || run.run_id}, ${day(run.started)}, ${runMode(run)} mode`;

// --- direct OPC UA clients (T26): a schematic driven by the run's summary numbers

const DIRECT_LEAD = 2;  // seconds shown before the trigger
const DIRECT = { mode: "single-writer", phase: "T26a", runs: {}, d: null, strip: null, el: null };
let DIRECT_PLAYER = null;
const DC = { W: 800, H: 300, cx: 20, cw: 200, ch: 58, cy: { A: 20, B: 121, V: 222 }, vipX: 400,
             nx: 510, nw: 270, nh: 100, ny: { 1: 25, 2: 175 } };
const dcNodeMid = (i) => DC.ny[i] + DC.nh / 2;
const dcClientMid = (k) => DC.cy[k] + DC.ch / 2;

// Where a client wrote before and after the event, from its recorded switches ("node01->node02").
function parseSwitches(m) {
  const sw = (m?.switches || []).map((s) => String(s).split("->")).filter(([a, b]) => a && b && a !== "None");
  const after = m?.last_target || (sw.length ? sw[sw.length - 1][1] : null);
  return { before: sw.length ? sw[0][0] : after, after, n: sw.length };
}

function directData(run, phase) {
  const dm = run?.direct;
  if (!dm) return null;
  const rows = ["A", "B"].map((k) => {
    const m = dm[`${phase}_${k}`];
    if (!m || typeof m.write_gap_s !== "number") return null;
    const s = parseSwitches(m);
    return { key: k, label: `Client ${k}`, sub: `island ${k}, sessions to both nodes`, gap: m.write_gap_s,
             before: s.before, after: s.after, switches: s.n, fails: m.write_fails, acked: m.acked_by || {}, lost: m.lost };
  }).filter(Boolean);
  if (!rows.length) return null;
  const vip = phase === "T26a" && typeof dm.vip?.rto_s === "number"
    ? { key: "V", label: "VIP client", sub: "knows only the VIP", gap: dm.vip.rto_s, before: "node01", after: "node02", vip: true } : null;
  const maxGap = Math.max(...rows.map((r) => r.gap), vip ? vip.gap : 0);
  return { rows, vip, all: vip ? [...rows, vip] : rows, phase, mode: dm.mode || runMode(run), run,
           dur: DIRECT_LEAD + maxGap + 3, maxGap, minGap: Math.min(...rows.map((r) => r.gap)) };
}

// Which node a write sent at relative time `te` goes to; null while the client is in its gap.
const directTarget = (c, te) => (te < 0 ? c.before : te < c.gap ? null : c.after);

function buildDirect() {
  const box = $("#direct-scene");
  box.replaceChildren();
  DIRECT.el = null;
  const d = DIRECT.d;
  if (!d) {
    box.append(el("div", { class: "empty" }, `No run on this site has measured direct clients in ${DIRECT.mode} mode yet.`));
    return;
  }
  const svg = el("svg", { viewBox: `0 0 ${DC.W} ${DC.H}`, role: "img", "aria-label": "Schematic of direct OPC UA clients switching nodes; the caption below describes each step" });
  const E = { clients: {}, nodes: {}, dots: [] };
  const lines = el("g");
  svg.append(lines);
  for (const c of d.all) {
    const y = DC.cy[c.key];
    const g = el("g", { class: "client" });
    g.append(el("rect", { class: "scene-box", x: DC.cx, y, width: DC.cw, height: DC.ch, rx: 10 }));
    g.append(el("text", { class: "scene-title", x: DC.cx + 14, y: y + 25 }, c.label));
    g.append(el("text", { class: "scene-sub", x: DC.cx + 14, y: y + 44 }, c.sub));
    svg.append(g);
    if (!c.vip) {  // the standing sessions to both nodes
      for (const i of [1, 2]) {
        lines.append(el("line", { class: "scene-session", x1: DC.cx + DC.cw, y1: y + DC.ch / 2, x2: DC.nx, y2: dcNodeMid(i) }));
      }
    }
    const active = el("line", { class: "scene-write" });
    const active2 = c.vip ? el("line", { class: "scene-write" }) : null;
    lines.append(active);
    if (active2) lines.append(active2);
    E.clients[c.key] = { active, active2 };
  }
  for (const i of [1, 2]) {
    const y = DC.ny[i];
    const g = el("g", { class: "node" });
    const rect = el("rect", { class: "scene-box node-box", x: DC.nx, y, width: DC.nw, height: DC.nh, rx: 10 });
    g.append(rect, el("rect", { x: DC.nx, y, width: 6, height: DC.nh, rx: 3, fill: `var(--series-${i})` }));
    g.append(el("text", { class: "scene-title", x: DC.nx + 20, y: y + 30 }, `Node 0${i}`));
    g.append(el("text", { class: "scene-sub", x: DC.nx + 20, y: y + 50 }, "OPC UA PLC"));
    const role = el("text", { class: "scene-role", x: DC.nx + 20, y: y + 76 });
    g.append(role);
    svg.append(g);
    E.nodes[i] = { g, role };
  }
  const dots = el("g");
  svg.append(dots);
  E.dots = Array.from({ length: 24 }, () => { const n = el("circle", { r: 4.5, class: "scene-dot" }); dots.append(n); return n; });
  if (d.vip) {
    E.vip = el("g", { class: "scene-vip small" });
    E.vip.append(el("circle", { r: 18 }), el("text", { "text-anchor": "middle", y: 4 }, "VIP"));
    svg.append(E.vip);
  }
  box.append(svg);
  DIRECT.el = E;
}

function drawDirect(t) {
  const d = DIRECT.d;
  const E = DIRECT.el;
  if (!d || !E) { drawDirectStrip(t); return; }
  const rel = t - DIRECT_LEAD;
  const lossPhase = d.phase === "T26a";
  const n1Up = lossPhase ? rel < 0 : rel >= 0;
  const vipOwner = d.vip && rel >= d.vip.gap ? 2 : 1;
  const vipY = d.vip ? dcNodeMid(vipOwner) : 0;
  if (E.vip) {
    E.vip.setAttribute("transform", `translate(${DC.vipX},${vipY})`);
    E.vip.classList.toggle("moving", rel >= 0 && rel < d.vip.gap);
  }
  // Write paths: each client to its current target; none during its gap.
  for (const c of d.all) {
    const tgt = directTarget(c, rel);
    const { active, active2 } = E.clients[c.key];
    const y = dcClientMid(c.key);
    if (!tgt) {
      active.style.display = "none";
      if (active2) active2.style.display = "none";
      continue;
    }
    active.style.display = "";
    const stroke = `var(--series-${nodeIdx(tgt)})`;
    active.setAttribute("stroke", stroke);
    if (c.vip) {
      active.setAttribute("x1", DC.cx + DC.cw); active.setAttribute("y1", y);
      active.setAttribute("x2", DC.vipX - 18); active.setAttribute("y2", vipY);
      active2.style.display = "";
      active2.setAttribute("stroke", stroke);
      active2.setAttribute("x1", DC.vipX + 18); active2.setAttribute("y1", vipY);
      active2.setAttribute("x2", DC.nx); active2.setAttribute("y2", dcNodeMid(nodeIdx(tgt)));
    } else {
      active.setAttribute("x1", DC.cx + DC.cw); active.setAttribute("y1", y);
      active.setAttribute("x2", DC.nx); active.setAttribute("y2", dcNodeMid(nodeIdx(tgt)));
    }
  }
  // Node roles
  const sw = d.mode === "single-writer";
  const allBack = rel >= d.maxGap;
  const someMoved = rel >= d.minGap;
  let r1;
  let r2;
  if (lossPhase) {
    r1 = rel < 0 ? "ACTIVE · takes the writes" : "Lost · links cut, no warning";
    r2 = rel < 0 ? (sw ? "STANDBY · rejects writes" : "ACTIVE · accepts writes too")
      : someMoved ? "ACTIVE · takes the writes" : sw ? "STANDBY · not promoted yet" : "ACTIVE · accepts writes";
  } else {
    r1 = rel < 0 ? "Lost · links cut" : allBack ? "ACTIVE · takes the writes" : "Back · links restored";
    r2 = rel < 0 || !allBack ? "ACTIVE · takes the writes" : sw ? "STANDBY · hands back" : "ACTIVE · accepts writes too";
  }
  E.nodes[1].role.textContent = r1;
  E.nodes[2].role.textContent = r2;
  E.nodes[1].g.classList.toggle("down", !n1Up);
  E.nodes[1].g.classList.toggle("lost", !n1Up);
  // Dots: every client sends one every 0.2 s (illustrative cadence); 0.5 s to travel.
  const travel = 0.5;
  const live = [];
  for (const c of d.all) {
    for (let te = Math.ceil((rel - travel) / 0.2) * 0.2; te <= rel; te += 0.2) live.push({ c, te });
  }
  E.dots.forEach((n, i) => {
    const it = live[i];
    if (!it) { n.style.display = "none"; return; }
    const { c, te } = it;
    const p = (rel - it.te) / travel;
    const tgt = directTarget(c, te);
    const y0 = dcClientMid(c.key);
    const x0 = DC.cx + DC.cw;
    const aim = tgt || c.before;  // a failed write was aimed at the old node
    const yN = dcNodeMid(nodeIdx(aim));
    let x; let y;
    if (c.vip) {
      const vy = dcNodeMid(te >= c.gap ? 2 : 1);
      if (p < 0.5 || !tgt) {
        const q = Math.min(tgt ? 1 : 0.8, p / 0.5);
        x = x0 + (DC.vipX - 18 - x0) * q; y = y0 + (vy - y0) * q;
      } else {
        const q = (p - 0.5) / 0.5;
        x = DC.vipX + 18 + (DC.nx - DC.vipX - 18) * q; y = vy + (yN - vy) * q;
      }
    } else {
      const q = tgt ? p : Math.min(p, 0.55);
      x = x0 + (DC.nx - x0) * q; y = y0 + (yN - y0) * q;
    }
    n.style.display = "";
    n.setAttribute("cx", x);
    n.setAttribute("cy", y);
    n.setAttribute("fill", tgt ? `var(--series-${nodeIdx(tgt)})` : "var(--critical)");
    n.style.opacity = tgt ? 1 : String(Math.max(0, 1 - Math.max(0, p - 0.55) * 2.2));
  });
  // Caption
  const [A, B] = d.rows;
  let cap;
  if (lossPhase) {
    if (rel < 0) {
      cap = `Client A writes to ${nodeName(A.before)}${B ? `, client B to ${nodeName(B.before)}` : ""}, and each keeps a second session open to the other node. The VIP client only knows the VIP.`;
    } else if (!allBack) {
      cap = sw
        ? "Node 01 is gone. The clients notice within their 0.3 s heartbeat timeout, but Node 02 is still a standby: it rejects writes until keepalived promotes it, so they keep retrying."
        : "Node 01 is gone. The clients notice within their 0.3 s heartbeat timeout and send the next write to Node 02, which accepts it at once: in islands mode both nodes take writes.";
    } else {
      cap = `Client A wrote again ${f1(A.gap)} s after the loss${B ? `, client B after ${f1(B.gap)} s` : ""}${d.vip ? `, and the VIP client got data after ${f1(d.vip.gap)} s` : ""}. `
        + `Writes lost: ${A.lost ?? "—"}${B ? ` (A) and ${B.lost ?? "—"} (B)` : ""}.`
        + (A.fails ? ` ${A.fails} of client A's write attempts were rejected or timed out first.` : "");
    }
  } else if (rel < 0) {
    cap = "Node 01 is cut off and the clients write to Node 02.";
  } else if (!allBack) {
    cap = "Node 01's links are back. The clients see it again through their standing sessions and move their writes home once it serves.";
  } else {
    cap = `Client A was back on ${nodeName(A.after)} after a ${f1(A.gap)} s write gap${B ? `, client B after ${f1(B.gap)} s` : ""}. Writes lost: ${A.lost ?? "—"}${B ? ` and ${B.lost ?? "—"}` : ""}. The VIP client isn't measured for the return.`;
  }
  const capEl = $("#direct-caption");
  if (capEl.textContent !== cap) capEl.textContent = cap;
  drawDirectStrip(t);
}

// Strip: one row per client, before (old node), gap, after (new node), revealed up to t.
function drawDirectStrip(t) {
  const box = $("#direct-strip");
  const d = DIRECT.d;
  if (!d) { box.replaceChildren(); DIRECT.strip = null; return; }
  if (!DIRECT.strip || DIRECT.strip.d !== d || DIRECT.strip.w !== box.clientWidth) {
    box.replaceChildren();
    const legend = el("div", { class: "legend" });
    for (const [label, color] of [["Writing to Node 01", "--series-1"], ["Writing to Node 02", "--series-2"], ["No write acknowledged", "--critical"]]) {
      const it = el("span");
      it.append(el("span", { class: "sw rect", style: `background:var(${color})` }), document.createTextNode(label));
      legend.append(it);
    }
    const W = Math.max(box.clientWidth, 420);
    const M = { l: 92, r: 70, t: 16, b: 6 };
    const rowH = 16;
    const gapY = 8;
    const H = M.t + d.all.length * (rowH + gapY) + M.b;
    const x = (tt) => M.l + (tt / d.dur) * (W - M.l - M.r);
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Write gaps: ${d.all.map((c) => `${c.label} ${f1(c.gap)} s`).join(", ")}` });
    const segs = [];
    d.all.forEach((c, i) => {
      const y = M.t + i * (rowH + gapY);
      svg.append(el("text", { x: M.l - 8, y: y + rowH - 4, "text-anchor": "end" }, c.label));
      const parts = [[0, DIRECT_LEAD, `var(--series-${nodeIdx(c.before)})`],
        [DIRECT_LEAD, DIRECT_LEAD + c.gap, "var(--critical)"],
        [DIRECT_LEAD + c.gap, d.dur, `var(--series-${nodeIdx(c.after)})`]];
      for (const [a, b, fill] of parts) {
        const r = el("rect", { x: x(a) + 1, y, height: rowH, rx: 3, fill, width: 0 });
        svg.append(r);
        segs.push({ a, b, r, x });
      }
      const lab = el("text", { x: x(d.dur) + 6, y: y + rowH - 4 }, `${f1(c.gap)} s`);
      svg.append(lab);
      segs.push({ label: lab, at: DIRECT_LEAD + c.gap });
    });
    svg.append(el("line", { class: "baseline", x1: x(DIRECT_LEAD), x2: x(DIRECT_LEAD), y1: M.t - 6, y2: H - M.b }));
    svg.append(el("text", { x: x(DIRECT_LEAD), y: M.t - 5, "text-anchor": "middle", class: "axis-label" }, "trigger"));
    box.append(legend, svg);
    DIRECT.strip = { d, w: box.clientWidth, segs };
  }
  for (const s of DIRECT.strip.segs) {
    if (s.label) { s.label.style.visibility = t >= s.at ? "visible" : "hidden"; continue; }
    const end = Math.min(s.b, t);
    s.r.setAttribute("width", end > s.a ? Math.max(0, s.x(end) - s.x(s.a) - 2) : 0);
  }
}

async function setDirect() {
  setPressed("direct-mode", DIRECT.mode);
  setPressed("direct-phase", DIRECT.phase);
  const mode = DIRECT.mode;
  if (!(mode in DIRECT.runs)) {
    DIRECT.runs[mode] = await findRun((r) => r.direct && runMode(r) === mode, (f) => f.direct?.T26a_A, 10);
  }
  if (mode !== DIRECT.mode) return;  // the user switched again while loading
  const run = DIRECT.runs[mode];
  DIRECT.d = directData(run, DIRECT.phase);
  DIRECT.strip = null;
  const measured = INDEX.runs.filter((r) => r.direct && runMode(r) === mode);
  const n = measured.length;
  // Islands gates T26a (gap ≤ 1 s); single-writer only reports it (info).
  const gated = measured.filter((r) => ["pass", "fail"].includes(r.tests?.T26a?.s));
  const passed = gated.filter((r) => r.tests.T26a.s === "pass").length;
  const tag = $("#direct-tag");
  tag.textContent = `${n < 10 ? "unconfirmed: " : ""}${n} run${n === 1 ? "" : "s"} in ${mode} mode`
    + (gated.length ? `, T26a passed ${passed} of ${gated.length}` : n ? ", reported only" : "");
  tag.classList.toggle("warn", n < 10 || passed < gated.length);
  $("#direct-src").textContent = run
    ? `Durations from ${runRef(run)} (T26${DIRECT.phase === "T26a" ? "a" : "b"}). On this site, ${n} run${n === 1 ? "" : "s"} measured direct clients in ${mode} mode.`
    : "";
  buildDirect();
  DIRECT_PLAYER.load(DIRECT.d ? DIRECT.d.dur : 0);
}

function initDirect() {
  DIRECT_PLAYER = makePlayer("direct", drawDirect, (t) => relClock(t - DIRECT_LEAD));
  segGroup("direct-mode", (v) => { DIRECT.mode = v; setDirect(); });
  segGroup("direct-phase", (v) => { DIRECT.phase = v; setDirect(); });
}

// --- replication and recovery: the apps' own counters (2 s polls) and the writer's 100 ms samples

const REPL = { scen: "store-failover", mode: "single-writer", runs: {}, d: null, strip: null, el: null };
let REPL_PLAYER = null;
const REPL_WHAT = {
  "store-failover": "MicroShift stops on Node 01 while a client writes 20 records a second to the store through the VIP. The active store copies each write to its peer before it acknowledges it.",
  "store-failback": "MicroShift starts again on Node 01. Its store comes back as a standby and catches up from Node 02 before the VIP, and the writes, return.",
  "split-brain": "All traffic between the nodes is dropped for 30 s. Segment A's client writes to Node 01 directly and segment B's to Node 02. Then the link returns and Node 01 takes the VIP back.",
};
const RC = { W: 800, H: 300, wx: 20, ww: 190, wh: 64, nx: 470, nw: 310, nh: 112, ny: { 1: 18, 2: 170 }, logX: 20, logW: 270 };
const rcNodeMid = (i) => RC.ny[i] + RC.nh / 2;

// The poll in effect at relative time `rel` (values step at each poll: that is what was observed).
function pollAt(pts, rel) {
  let cur = null;
  for (const p of pts) { if (p.t <= rel) cur = p; else break; }
  return cur;
}
// Writes a node accepted from `from` to `rel`, integrating its polled writes per second.
function writesBetween(pts, from, rel) {
  let n = 0;
  for (let i = 0; i < pts.length; i++) {
    const a = Math.max(pts[i].t, from);
    const b = Math.min(i + 1 < pts.length ? pts[i + 1].t : pts[i].t + 2, rel);
    if (b > a) n += (pts[i].w || 0) * (b - a);
  }
  return n;
}

function replData(run, scen) {
  const ev = (run?.resources?.events || []).find((e) => e.name === scen);
  const S = run?.app_metrics?.series;
  const s1 = S?.["node01/store"];
  const s2 = S?.["node02/store"];
  if (!ev || !s1?.t || !s2?.t) return null;
  const split = scen === "split-brain";
  const sb = run.splitbrain || {};
  const splitS = sb.split_s || 30;
  const rows = run.timelines?.[scen]?.["store-write"] || null;
  if (!split && !rows?.length) return null;
  const lo = -4;
  const hi = split ? splitS + 12 : rows[rows.length - 1][0] - LEAD_S + 0.5;
  const pick = (ser) => ser.t.map((tt, i) => ({ t: tt - ev.t, active: ser.active?.[i], lag: ser.lag?.[i], w: ser.writes_per_s?.[i] }))
    .filter((p) => p.t >= lo - 2 && p.t <= hi + 2);
  let firstFail = null;
  let sw = null;
  if (rows) {
    const after = rows.filter((s) => s[0] >= LEAD_S);
    const from = rows[0][2];
    firstFail = after.find((s) => !s[1])?.[0] ?? null;
    sw = after.find((s) => s[1] && s[2] && s[2] !== from)?.[0] ?? null;
    if (firstFail !== null) firstFail -= LEAD_S;
    if (sw !== null) sw -= LEAD_S;
  }
  const p1 = pick(s1);
  const p2 = pick(s2);
  const bothActive = p2.find((p) => p.t >= 0 && p.active === 1 && pollAt(p1, p.t)?.active === 1)?.t ?? null;
  const maxLag = Math.max(1, ...[...p1, ...p2].filter((p) => p.active === 1).map((p) => p.lag || 0));
  return { scen, split, lo, hi, dur: hi - lo, p1, p2, rows, firstFail, sw, bothActive, maxLag,
           store: run.store || {}, sb, splitS, mode: runMode(run), run,
           bServing: typeof sb.segment_b_serving_after_s === "number" ? sb.segment_b_serving_after_s : bothActive };
}

function buildRepl() {
  const box = $("#repl-scene");
  box.replaceChildren();
  REPL.el = null;
  const d = REPL.d;
  if (!d) {
    box.append(el("div", { class: "empty" }, REPL.scen === "split-brain"
      ? `No passing run on this site has the split-brain data in ${REPL.mode} mode.`
      : "No passing run on this site has the data for this scenario."));
    return;
  }
  const svg = el("svg", { viewBox: `0 0 ${RC.W} ${RC.H}`, role: "img", "aria-label": "Replication replay; the caption below describes each step" });
  const E = { writers: [], nodes: {} };
  const lines = el("g");
  svg.append(lines);
  const writers = d.split
    ? [{ key: "A", label: "Segment A client", sub: "writes to Node 01 directly", y: 40, node: 1 },
       { key: "B", label: "Segment B client", sub: "writes to Node 02 directly", y: 192, node: 2 }]
    : [{ key: "W", label: "Writer", sub: "20 records/s through the VIP", y: 118, node: null }];
  for (const w of writers) {
    const g = el("g");
    g.append(el("rect", { class: "scene-box", x: RC.wx, y: w.y, width: RC.ww, height: RC.wh, rx: 10 }));
    g.append(el("text", { class: "scene-title", x: RC.wx + 14, y: w.y + 27 }, w.label));
    g.append(el("text", { class: "scene-sub", x: RC.wx + 14, y: w.y + 47 }, w.sub));
    svg.append(g);
    const line = el("line", { class: "scene-write" });
    lines.append(line);
    E.writers.push({ ...w, line });
  }
  // Replication link between the nodes
  const lx = RC.nx + RC.nw - 36;
  E.link = el("line", { class: "scene-repl", x1: lx, x2: lx, y1: RC.ny[1] + RC.nh, y2: RC.ny[2] });
  E.linkLabel = el("text", { class: "scene-sub", x: lx - 10, y: (RC.ny[1] + RC.nh + RC.ny[2]) / 2 + 4, "text-anchor": "end" }, "replication");
  svg.append(E.link, E.linkLabel);
  for (const i of [1, 2]) {
    const y = RC.ny[i];
    const g = el("g", { class: "node" });
    g.append(el("rect", { class: "scene-box node-box", x: RC.nx, y, width: RC.nw, height: RC.nh, rx: 10 }));
    g.append(el("rect", { x: RC.nx, y, width: 6, height: RC.nh, rx: 3, fill: `var(--series-${i})` }));
    g.append(el("text", { class: "scene-title", x: RC.nx + 20, y: y + 26 }, `Node 0${i} · store`));
    const role = el("text", { class: "scene-role", x: RC.nx + 20, y: y + 48 });
    const sub = el("text", { class: "scene-sub", x: RC.nx + 20, y: y + 66 });
    g.append(role, sub);
    // The log: a base (history before the window), then the records added in the window.
    const lx0 = RC.nx + RC.logX;
    const ly = y + 80;
    const log = el("g", { class: "log" });
    log.append(el("rect", { class: "log-track", x: lx0, y: ly, width: RC.logW, height: 14, rx: 3 }));
    const base = el("rect", { class: "log-base", x: lx0, y: ly, width: RC.logW * 0.3, height: 14, rx: 3 });
    const own = el("rect", { y: ly, height: 14, rx: 2, fill: `var(--series-${i})`, width: 0 });
    const other = el("rect", { y: ly, height: 14, rx: 2, fill: `var(--series-${3 - i})`, width: 0 });
    const strike = el("line", { class: "log-strike", y1: ly + 7, y2: ly + 7 });
    const count = el("text", { class: "scene-sub log-count", x: lx0, y: ly + 27 });
    log.append(base, own, other, strike, count);
    g.append(log);
    svg.append(g);
    E.nodes[i] = { g, role, sub, base, own, other, strike, count, lx0 };
  }
  const dots = el("g");
  svg.append(dots);
  E.dots = Array.from({ length: 16 }, () => { const n = el("circle", { r: 4.5, class: "scene-dot" }); dots.append(n); return n; });
  box.append(svg);
  REPL.el = E;
}

function drawRepl(t) {
  const d = REPL.d;
  const E = REPL.el;
  if (!d || !E) { drawReplStrip(t); return; }
  const rel = t + d.lo;
  const q1 = pollAt(d.p1, rel);
  const q2 = pollAt(d.p2, rel);
  const healed = d.split && rel >= d.splitS;
  const cut = d.split && rel >= 0 && !healed;
  E.link.classList.toggle("broken", cut);
  E.linkLabel.textContent = cut ? "link cut: no replication" : "replication";

  // Roles and unconfirmed records (lag is only meaningful on an ACTIVE instance).
  for (const [i, q] of [[1, q1], [2, q2]]) {
    const N = E.nodes[i];
    const act = q?.active;
    N.role.textContent = act === 1 ? "ACTIVE · accepts writes" : act === 0 ? "STANDBY · follows the active" : "no answer to the poll";
    N.g.classList.toggle("active", act === 1);
    N.g.classList.toggle("down", act !== 1 && act !== 0);
    N.sub.textContent = act === 1
      ? (q.lag ? `${q.lag} records not yet confirmed by the peer` : "in sync with the peer")
      : act === 0 ? "receives the active store's records" : "";
  }

  // Logs: records each node accepted in the window (from its polled writes per second).
  const from = d.split ? 0 : d.lo;
  const until = d.split ? Math.min(rel, d.splitS) : rel;
  const w1 = writesBetween(d.p1, from, until);
  const w2 = writesBetween(d.p2, from, until);
  const totalMax = d.split
    ? writesBetween(d.p1, 0, d.splitS) + writesBetween(d.p2, 0, d.splitS)
    : Math.max(writesBetween(d.p1, d.lo, d.hi) + writesBetween(d.p2, d.lo, d.hi), 1);
  const scale = (RC.logW * 0.68) / Math.max(totalMax, 1);
  const baseW = RC.logW * 0.3;
  const place = (N, ownN, otherN, discarded) => {
    const x0 = N.lx0 + baseW + 1;
    const ow = ownN * scale;
    const xw = otherN * scale;
    N.own.setAttribute("x", x0); N.own.setAttribute("width", Math.max(0, ow - 1));
    N.other.setAttribute("x", x0 + ow + (ow ? 1 : 0)); N.other.setAttribute("width", Math.max(0, xw - 1));
    N.own.classList.toggle("discarded", !!discarded);
    N.strike.style.display = discarded && ow > 2 ? "" : "none";
    N.strike.setAttribute("x1", x0); N.strike.setAttribute("x2", x0 + ow);
  };
  const sb = d.sb;
  if (!d.split) {
    // Synchronous replication: both logs hold every acknowledged record, whoever accepted it.
    place(E.nodes[1], w1, w2, false);
    place(E.nodes[2], w2, w1, false);
    E.nodes[1].count.textContent = `+${Math.round(w1 + w2)} records (≈, from 2 s polls)`;
    E.nodes[2].count.textContent = "";
  } else if (!healed) {
    place(E.nodes[1], w1, 0, false);
    place(E.nodes[2], w2, 0, false);
    E.nodes[1].count.textContent = rel >= 0 ? `+${Math.round(w1)} during the split (≈)` : "";
    E.nodes[2].count.textContent = rel >= 0 ? `+${Math.round(w2)} during the split (≈)` : "";
  } else if (d.mode === "islands") {
    place(E.nodes[1], w1, w2, false);
    place(E.nodes[2], w2, w1, false);
    E.nodes[1].count.textContent = `merged: ${sb.store_lost ?? "—"} store writes lost`;
    E.nodes[2].count.textContent = "merged: holds both sides' records";
  } else {
    place(E.nodes[1], w1, 0, false);
    place(E.nodes[2], w2, w1, true);
    E.nodes[1].count.textContent = `kept: Node 01 lost ${sb.node01_writes_lost ?? "—"} writes`;
    E.nodes[2].count.textContent = `${sb.store_discarded ?? "—"} discarded and reported`;
  }

  // Writer paths and dots
  const travel = 0.5;
  const targetOf = (w, te) => {
    if (d.split) {
      if (te < 0 || te >= d.splitS) return { ok: false, skip: true };
      if (w.key === "B" && te < (d.bServing ?? 0)) return { ok: false, node: 2 };
      return { ok: true, node: w.node };
    }
    // the writer's own 100 ms samples
    const row = d.rows.find((s) => Math.abs(s[0] - LEAD_S - te) < 0.051);
    if (!row) return { ok: false, skip: true };
    return row[1] ? { ok: true, node: nodeIdx(row[2]) } : { ok: false, node: null };
  };
  for (const w of E.writers) {
    const cur = targetOf(w, rel);
    const yW = w.y + RC.wh / 2;
    if (cur.skip || !cur.ok || !cur.node) { w.line.style.display = "none"; continue; }
    w.line.style.display = "";
    w.line.setAttribute("stroke", `var(--series-${cur.node})`);
    w.line.setAttribute("x1", RC.wx + RC.ww); w.line.setAttribute("y1", yW);
    w.line.setAttribute("x2", RC.nx); w.line.setAttribute("y2", rcNodeMid(cur.node));
  }
  const live = [];
  for (const w of E.writers) {
    for (let te = Math.ceil((rel - travel) / 0.2) * 0.2; te <= rel; te += 0.2) {
      const tg = targetOf(w, te);
      if (!tg.skip) live.push({ w, te, tg });
    }
  }
  E.dots.forEach((n, i) => {
    const it = live[i];
    if (!it) { n.style.display = "none"; return; }
    const p = (rel - it.te) / travel;
    const yW = it.w.y + RC.wh / 2;
    const aimNode = it.tg.node || (q1?.active === 1 ? 1 : 2);
    const yN = rcNodeMid(aimNode);
    const q = it.tg.ok ? p : Math.min(p, 0.55);
    n.style.display = "";
    n.setAttribute("cx", RC.wx + RC.ww + (RC.nx - RC.wx - RC.ww) * q);
    n.setAttribute("cy", yW + (yN - yW) * q);
    n.setAttribute("fill", it.tg.ok ? `var(--series-${it.tg.node})` : "var(--critical)");
    n.style.opacity = it.tg.ok ? 1 : String(Math.max(0, 1 - Math.max(0, p - 0.55) * 2.2));
  });

  // Caption
  const st = d.store;
  let cap;
  if (d.scen === "store-failover") {
    if (rel < 0) cap = "Node 01's store is ACTIVE. Every write is copied to Node 02 before the writer gets its acknowledgement.";
    else if (d.firstFail !== null && rel < d.firstFail) cap = "MicroShift is stopping on Node 01; its store still answers until keepalived moves the VIP.";
    else if (d.sw === null || rel < d.sw) cap = "No answer: the VIP is moving, and Node 02's store promotes itself and catches up from its peer before it accepts writes. The writer retries.";
    else cap = `Node 02's store is ACTIVE and acknowledges the writes. Across the whole failover and failback test, ${st.lost ?? "—"} of ${st.acked ?? "—"} acknowledged writes were lost (T14).`;
  } else if (d.scen === "store-failback") {
    if (d.sw === null || rel < d.sw) cap = "Node 02's store is ACTIVE. MicroShift starts again on Node 01; its store comes back as a standby and catches up from Node 02.";
    else cap = `Node 01 caught up from Node 02 in ${f2(st.catchup_s)} s (T15) and takes the writes again; writes were unavailable for ${f1(st.failback_unavailable_s)} s. Writes lost: ${st.lost ?? "—"}.`;
  } else if (rel < 0) {
    cap = "Node 01's store is ACTIVE and copies every write to Node 02.";
  } else if (!healed) {
    const both = q1?.active === 1 && q2?.active === 1;
    cap = both
      ? "Both stores are ACTIVE: segment A's writes land on Node 01, segment B's on Node 02. Neither side can copy to the other, so the unconfirmed records grow on both."
      : "The nodes can't reach each other. Node 02 stops hearing Node 01 and promotes itself; until then segment B's writes get no answer.";
  } else if (d.mode === "islands") {
    cap = `The link is back. Both sides merge their records, which are numbered per origin: ${sb.store_lost ?? "—"} store and ${sb.plc_writes_lost ?? "—"} PLC writes lost; ${sb.setpoint_conflicts ?? 0} setpoint conflicts settled by last write wins.`;
  } else {
    cap = `The link is back and Node 01's history wins: ${sb.store_discarded ?? "—"} store writes and ${sb.plc_discarded ?? "—"} PLC writes that Node 02 accepted during the split are discarded and reported (${sb.store_lost ?? "—"} store and ${sb.plc_writes_lost ?? "—"} PLC acknowledged writes lost). Node 01 lost ${sb.node01_writes_lost ?? "—"}.`;
  }
  const capEl = $("#repl-caption");
  if (capEl.textContent !== cap) capEl.textContent = cap;
  drawReplStrip(t);
}

// Strip: each store's role per poll (and the writer's samples), revealed up to t.
function drawReplStrip(t) {
  const box = $("#repl-strip");
  const d = REPL.d;
  if (!d) { box.replaceChildren(); REPL.strip = null; return; }
  if (!REPL.strip || REPL.strip.d !== d || REPL.strip.w !== box.clientWidth) {
    box.replaceChildren();
    const legend = el("div", { class: "legend" });
    const items = [["Node 01 ACTIVE", "--series-1"], ["Node 02 ACTIVE", "--series-2"], ["STANDBY", "--neutral"]];
    if (!d.split) items.push(["No answer to the writer", "--critical"]);
    for (const [label, color] of items) {
      const it = el("span");
      it.append(el("span", { class: "sw rect", style: `background:var(${color})` }), document.createTextNode(label));
      legend.append(it);
    }
    const W = Math.max(box.clientWidth, 420);
    const M = { l: 112, r: 10, t: 16, b: 20 };
    const rowH = 14;
    const gap = 8;
    const rowsDef = [["Node 01 store", d.p1, 1], ["Node 02 store", d.p2, 2]];
    const nRows = rowsDef.length + (d.rows ? 1 : 0);
    const H = M.t + nRows * (rowH + gap) + M.b;
    const x = (rel) => M.l + ((rel - d.lo) / d.dur) * (W - M.l - M.r);
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Each store's role over the event, polled every 2 s" });
    const cells = [];
    rowsDef.forEach(([label, pts, i], ri) => {
      const y = M.t + ri * (rowH + gap);
      svg.append(el("text", { x: M.l - 8, y: y + rowH - 3, "text-anchor": "end" }, label));
      pts.forEach((p, k) => {
        const a = Math.max(p.t, d.lo);
        const b = Math.min(k + 1 < pts.length ? pts[k + 1].t : p.t + 2, d.hi);
        if (b <= a) return;
        const fill = p.active === 1 ? `var(--series-${i})` : p.active === 0 ? "var(--neutral)" : "var(--critical)";
        const r = el("rect", { x: x(a) + 1, y, width: Math.max(1, x(b) - x(a) - 2), height: rowH, rx: 2, fill });
        svg.append(r);
        cells.push({ t: a, r });
      });
    });
    if (d.rows) {
      const y = M.t + 2 * (rowH + gap);
      svg.append(el("text", { x: M.l - 8, y: y + rowH - 3, "text-anchor": "end" }, "Writer"));
      for (const s of d.rows) {
        const rel = s[0] - LEAD_S;
        if (rel < d.lo || rel > d.hi) continue;
        const fill = !s[1] ? "var(--critical)" : `var(--series-${nodeIdx(s[2])})`;
        const r = el("rect", { x: x(rel) + 0.5, y, width: Math.max(1, x(rel + 0.1) - x(rel) - 1), height: rowH, rx: 1, fill });
        svg.append(r);
        cells.push({ t: rel, r });
      }
    }
    const mark = (rel, label) => {
      svg.append(el("line", { class: "baseline", x1: x(rel), x2: x(rel), y1: M.t - 6, y2: H - M.b + 2 }));
      svg.append(el("text", { x: x(rel), y: M.t - 5, "text-anchor": "middle", class: "axis-label" }, label));
    };
    mark(0, d.split ? "link cut" : "trigger");
    if (d.split) mark(d.splitS, "link back");
    svg.append(el("text", { x: M.l, y: H - 4, class: "axis-label" }, "roles polled every 2 s"));
    box.append(legend, svg);
    REPL.strip = { d, w: box.clientWidth, cells };
  }
  const rel = t + d.lo;
  for (const c of REPL.strip.cells) c.r.style.visibility = c.t <= rel ? "visible" : "hidden";
}

async function setRepl() {
  setPressed("repl-scen", REPL.scen);
  setPressed("repl-mode", REPL.mode);
  const split = REPL.scen === "split-brain";
  $("#repl-mode").hidden = !split;
  $("#repl-what").textContent = REPL_WHAT[REPL.scen];
  const key = split ? `split:${REPL.mode}` : "store";
  if (!(key in REPL.runs)) {
    REPL.runs[key] = split
      ? await findRun((r) => r.verdict === "pass" && runMode(r) === REPL.mode && r.splitbrain,
        (f) => (f.resources?.events || []).some((e) => e.name === "split-brain") && f.app_metrics?.series?.["node02/store"])
      : await findRun((r) => r.verdict === "pass",
        (f) => f.timelines?.["store-failover"]?.["store-write"] && (f.resources?.events || []).some((e) => e.name === "store-failover")
          && f.app_metrics?.series?.["node02/store"]);
  }
  const wantKey = REPL.scen === "split-brain" ? `split:${REPL.mode}` : "store";
  if (wantKey !== key) return;  // the user switched again while loading
  const run = REPL.runs[key];
  REPL.d = replData(run, REPL.scen);
  REPL.strip = null;
  $("#repl-src").textContent = run ? `Replay of ${runRef(run)}, at real speed.` : "";
  buildRepl();
  REPL_PLAYER.load(REPL.d ? REPL.d.dur : 0);
}

function initRepl() {
  REPL_PLAYER = makePlayer("repl", drawRepl, (t) => relClock(t + (REPL.d?.lo ?? 0)).replace("the trigger", REPL.scen === "split-brain" ? "the cut" : "the trigger"));
  segGroup("repl-scen", (v) => { REPL.scen = v; setRepl(); });
  segGroup("repl-mode", (v) => { REPL.mode = v; setRepl(); });
}

function renderWhy() {
  renderWhyTiles();
  renderPersonas();
  renderTradeoffs();
  if (!$("#view-why").hidden) renderFootprint();
}

// Called when the tab becomes visible or resizes: size-dependent parts, and autoplay the first card once.
function showWhy() {
  renderFootprint();
  SCENE.strip = null;
  DIRECT.strip = null;
  REPL.strip = null;
  for (const p of PLAYERS) p.set(p.t);
  if (VIP_PLAYER && !VIP_PLAYER.started && SCENE.d && !reducedMotion()) VIP_PLAYER.play();
}

// ------------------------------------------------------------- wiring

async function getJSON(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}

function showView(view) {
  for (const v of ["why", "overview", "details"]) {
    $(`#view-${v}`).hidden = v !== view;
    $(`#tab-${v}`).setAttribute("aria-selected", String(v === view));
  }
  if (view !== "why") for (const p of PLAYERS) p.pause();
  // Charts need a visible box to size themselves.
  if (view === "details") { renderTimeline(); renderApp(); renderResources(); }
  else if (view === "overview") renderTrend();
  else showWhy();
}

async function selectRun(id) {
  RUN = id ? await getJSON(`data/runs/${id}.json`) : null;
  $("#run-select").value = id || "";
  renderDetails();
}

async function openRun(id) {
  await selectRun(id);
  history.replaceState(null, "", `#run=${id}`);
  showView("details");
}

function renderDetails() {
  renderVerdict();
  renderRunMeta();
  renderTiles();
  renderStore();
  renderOpcua();
  renderSplit();
  renderApp();
  renderResources();
  renderClaims();
  renderTimeline();
  renderHistory();
}

function renderAll() {
  renderWhy();
  renderOverview();
  renderDetails();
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
  $("#tab-why").addEventListener("click", () => { history.replaceState(null, "", "#why"); showView("why"); });
  $("#tab-overview").addEventListener("click", () => { history.replaceState(null, "", "#overview"); showView("overview"); });
  $("#tab-details").addEventListener("click", () => {
    if (RUN) history.replaceState(null, "", `#run=${RUN.run_id}`);
    showView("details");
  });
  $("#range-select").addEventListener("change", (e) => { RANGE_H = Number(e.target.value); renderOverview(); });
  $("#mode-select").addEventListener("change", (e) => { MODE = e.target.value; renderOverview(); });
  $("#ver-select").addEventListener("change", (e) => { VER = e.target.value === "" ? null : Number(e.target.value); renderOverview(); });
  $("#res-node").addEventListener("change", renderResources);
  $("#res-metric").addEventListener("change", renderResources);
  $("#app-metric").addEventListener("change", renderApp);
  $("#event-select").addEventListener("change", renderTimeline);
  $("#run-select").addEventListener("change", (e) => openRun(e.target.value));
  window.addEventListener("resize", () => {
    renderTrend(); renderTimeline(); renderApp(); renderResources();
    if (!$("#view-why").hidden) showWhy();
  });
  initScene();

  try {
    INDEX = await getJSON("data/index.json");
  } catch {
    INDEX = { runs: [] };
  }
  const findings = getJSON("data/findings.json").then((f) => {
    FINDINGS = f.findings || [];
    renderFindings(FINDINGS);
  }).catch(() => {});
  // Default to the current test definitions, so medians don't mix old and new measurements.
  const versions = [...new Set(INDEX.runs.map((r) => r.tests_version).filter((v) => typeof v === "number"))].sort((a, b) => b - a);
  VER = versions.length ? versions[0] : null;
  $("#ver-select").replaceChildren(
    ...versions.map((v, i) => el("option", { value: v }, i === 0 ? `current (v${v})` : `v${v}`)),
    el("option", { value: "" }, "all versions"));
  $("#ver-select").value = VER === null ? "" : String(VER);
  const sel = $("#run-select");
  sel.replaceChildren(...[...INDEX.runs].reverse().map((r) =>
    el("option", { value: r.run_id }, `#${r.run_number || r.run_id} · ${r.started.slice(0, 10)} · ${STATUS_LABEL[r.verdict]}`)));

  // #run=<id> opens a run; older links used #<id>.
  const hash = location.hash.slice(1);
  const wanted = hash.startsWith("run=") ? hash.slice(4) : hash;
  const latest = INDEX.runs[INDEX.runs.length - 1];
  renderOverview();
  if (INDEX.runs.some((r) => r.run_id === wanted)) {
    await openRun(wanted);
  } else if (latest) {
    await selectRun(latest.run_id);
  }
  SCENE_RUN = await loadSceneRun();
  await findings;
  renderWhy();
  setSceneEvent(SCENE.ev);
  // #why (or nothing) opens the product view; #overview the CI results; #run=<id> a run.
  if (!INDEX.runs.some((r) => r.run_id === wanted)) showView(hash === "overview" ? "overview" : "why");
  // The other two scenes may fetch more runs; they fill in when ready.
  setDirect();
  setRepl();
}

init();
