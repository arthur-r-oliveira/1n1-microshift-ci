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

// ------------------------------------------------------------- wiring

async function getJSON(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}

function showView(view) {
  for (const v of ["overview", "details"]) {
    $(`#view-${v}`).hidden = v !== view;
    $(`#tab-${v}`).setAttribute("aria-selected", String(v === view));
  }
  if (view === "details") { renderTimeline(); renderApp(); renderResources(); }  // needs a visible box to size the chart
  else renderTrend();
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
  window.addEventListener("resize", () => { renderTrend(); renderTimeline(); renderApp(); renderResources(); });

  try {
    INDEX = await getJSON("data/index.json");
  } catch {
    INDEX = { runs: [] };
  }
  getJSON("data/findings.json").then((f) => renderFindings(f.findings)).catch(() => {});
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
  } else {
    if (latest) await selectRun(latest.run_id);
    showView("overview");
  }
}

init();
