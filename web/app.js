"use strict";
/* ---------- helpers ---------- */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C = {amber: css("--amber"), blue: css("--blue"), up: css("--up"), down: css("--down"), market: css("--market"),
           ink: css("--ink"), ink2: css("--ink-2"), ink3: css("--ink-3"), line: css("--line"), panel: css("--panel")};
const money = (v, sign = true) => v == null ? "—" : (sign && v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toFixed(2);
const pct = (v, d = 1, sign = false) => v == null ? "—" : (sign && v > 0 ? "+" : "") + (v * 100).toFixed(d) + "%";
const cents = v => v == null ? "—" : Math.round(v * 100) + "¢";
const cls = v => v > 0 ? "pos" : v < 0 ? "neg" : "";
const tET = (ts, opts = {hour: "numeric", minute: "2-digit"}) => new Date(ts * 1000).toLocaleTimeString("en-US", {timeZone: "America/New_York", ...opts});
const dET = ts => new Date(ts * 1000).toLocaleDateString("en-US", {timeZone: "America/New_York", month: "short", day: "numeric"});
const mmss = s => { s = Math.max(0, Math.round(s)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
const side = s => s === "yes" ? '<span class="chip up">▲ Up</span>' : '<span class="chip down">▼ Down</span>';
async function api(path, opts) { const r = await fetch(path, opts); const j = await r.json(); if (!r.ok) throw new Error(j.error || r.status); return j; }
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 2600); }

Chart.defaults.color = C.ink2; Chart.defaults.font.family = css("--font"); Chart.defaults.font.size = 11.5;
Chart.defaults.borderColor = "rgba(40,53,74,.7)"; Chart.defaults.animation = false; Chart.defaults.maintainAspectRatio = false;
Chart.defaults.plugins.legend.display = false;
Object.assign(Chart.defaults.plugins.tooltip, {backgroundColor: "#0f1724", borderColor: C.line, borderWidth: 1, padding: 10,
  titleColor: C.ink, bodyColor: C.ink2, displayColors: true, boxPadding: 4});

const crosshair = {id: "crosshair", afterDatasetsDraw(ch) {
  const a = ch.tooltip && ch.tooltip.getActiveElements(); if (!a || !a.length) return;
  const x = a[0].element.x, {top, bottom} = ch.chartArea, g = ch.ctx;
  g.save(); g.strokeStyle = "rgba(166,178,197,.35)"; g.setLineDash([3, 3]); g.beginPath(); g.moveTo(x, top); g.lineTo(x, bottom); g.stroke(); g.restore(); }};
Chart.register(crosshair);

/* ---------- coin selection (shared by every page) ---------- */
let COIN = (() => { try { return localStorage.getItem("bunji.coin") || "ALL"; } catch (e) { return "ALL"; } })();
const one = () => COIN === "ALL" ? "BTC" : COIN;
let LIVE_DP = 2;
const fmtPx = (v, dp = LIVE_DP) => v == null ? "—" : "$" + (+v).toLocaleString("en-US", {minimumFractionDigits: dp, maximumFractionDigits: dp});
function setCoin(c) {
  COIN = c; try { localStorage.setItem("bunji.coin", c); } catch (e) {}
  renderCoinPick(); show();
}
function renderCoinPick() {
  const coins = (STATE && STATE.coins) || [];
  const box = $("#coinPick"); if (!box) return;
  box.innerHTML = [["ALL", null]].concat(coins.map(c => [c.coin, c.ok])).map(([c, ok]) =>
    `<button role="radio" aria-checked="${c === COIN}" class="${c === COIN ? "on" : ""}" data-c="${c}">${ok == null ? "" : `<span class="dot ${ok ? "ok" : "bad"}"></span>`}${c === "ALL" ? "All" : c}</button>`).join("");
  $$("button", box).forEach(b => b.onclick = () => setCoin(b.dataset.c));
}

/* ---------- routing ---------- */
const pages = {};
let current = null;
function show() {
  const name = (location.hash || "#live").slice(1);
  $$(".page").forEach(p => p.classList.toggle("on", p.id === "page-" + name));
  $$(".nav a").forEach(a => a.classList.toggle("on", a.dataset.page === name));
  if (current && pages[current]?.leave) pages[current].leave();
  current = name; pages[name]?.enter?.();
}
window.addEventListener("hashchange", show);
// clicking the page you are already on refreshes it
document.addEventListener("click", e => {
  const a = e.target.closest?.(".nav a");
  if (a && a.getAttribute("href") === (location.hash || "#live")) show();
});

/* ---------- sidebar state ---------- */
let STATE = null;
async function pollState() {
  try {
    STATE = await api("/api/state");
    const m = STATE.mode;
    $("#modeDot").className = "dot " + (m === "live" ? "warn" : m === "paper" ? "ok" : "");
    $("#modeText").textContent = m === "live" ? "Real money" : m === "paper" ? "Paper trading" : "Paused";
    $("#stopSide").hidden = m !== "live";
    $("#balanceText").textContent = STATE.balance != null ? "Kalshi balance $" + (+STATE.balance).toFixed(2) : (STATE.key ? "" : "No Kalshi key");
    const ex = STATE.feeds.exchanges || {}, cs = STATE.coins || [];
    const nOk = cs.filter(c => c.ok).length;
    renderCoinPick();
    $("#feeds").innerHTML = [[`CF indexes ${nOk}/${cs.length}`, cs.length ? nOk === cs.length : STATE.feeds.brti], ["Kalshi", STATE.feeds.kalshi], ["Kraken", ex.kraken], ["Coinbase", ex.coinbase]]
      .map(([n, ok]) => `<div><span class="dot ${ok ? "ok" : ok === false ? "bad" : ""}"></span>${n}</div>`).join("");
  } catch (e) { $("#modeText").textContent = "Engine offline"; $("#modeDot").className = "dot bad"; }
}
setInterval(pollState, 5000);

/* ---------- LIVE ---------- */
let priceChart, probChart, liveTimer;
const windowPlugin = {id: "windowDecor", beforeDatasetsDraw(ch, _a, o) {
  const g = ch.ctx, {left, right, top, bottom} = ch.chartArea, xs = ch.scales.x;
  const x0 = xs.getPixelForValue(840), x1 = xs.getPixelForValue(900);
  g.save(); g.fillStyle = "rgba(214,138,34,.10)"; g.fillRect(x0, top, x1 - x0, bottom - top);
  g.strokeStyle = "rgba(214,138,34,.45)"; g.setLineDash([2, 4]); g.beginPath(); g.moveTo(x0, top); g.lineTo(x0, bottom); g.stroke();
  if (o.strike != null && ch.scales.y) {
    const y = ch.scales.y.getPixelForValue(o.strike);
    g.strokeStyle = C.ink2; g.setLineDash([6, 5]); g.lineWidth = 1.2; g.beginPath(); g.moveTo(left, y); g.lineTo(right, y); g.stroke();
    g.setLineDash([]); g.fillStyle = C.ink2; g.font = "11.5px " + css("--font"); g.textAlign = "right";
    g.fillText("Target " + fmtPx(o.strike), right - 4, y - 6);
  }
  if (o.mid50 && ch.scales.y) { const y = ch.scales.y.getPixelForValue(0.5); g.strokeStyle = "rgba(113,128,154,.5)"; g.setLineDash([2, 3]);
    g.beginPath(); g.moveTo(left, y); g.lineTo(right, y); g.stroke(); }
  g.restore(); }};
function mkLiveCharts() {
  const xAxis = {type: "linear", min: 0, max: 900, ticks: {stepSize: 60, callback: v => v % 180 === 0 ? mmss(v) : ""}, grid: {color: "rgba(40,53,74,.45)"}};
  priceChart = new Chart($("#priceChart"), {type: "line", data: {datasets: [{data: [], borderColor: C.amber, backgroundColor: C.amber, borderWidth: 2, pointRadius: 0, tension: 0}]},
    options: {parsing: false, scales: {x: xAxis, y: {grace: "5%", ticks: {callback: v => fmtPx(v, LIVE_DP > 2 ? LIVE_DP : 0)}, grid: {color: "rgba(40,53,74,.45)"}}},
      interaction: {mode: "index", intersect: false},
      plugins: {windowDecor: {strike: null}, tooltip: {callbacks: {title: i => mmss(i[0].parsed.x) + " into the window", label: i => " " + LIVE_COIN + " " + fmtPx(i.parsed.y)}}}},
    plugins: [windowPlugin]});
  probChart = new Chart($("#probChart"), {type: "line", data: {datasets: [
      {label: "Bunji", data: [], borderColor: C.blue, backgroundColor: C.blue, borderWidth: 2, pointRadius: 0},
      {label: "Kalshi", data: [], borderColor: C.market, backgroundColor: C.market, borderDash: [5, 4], borderWidth: 1.8, pointRadius: 0, order: -1},
      {label: "Bet", type: "scatter", data: [], pointRadius: 6, pointBackgroundColor: C.amber, pointBorderColor: C.panel, pointBorderWidth: 2},
      {label: "Bet", type: "scatter", data: [], pointStyle: "rectRot", pointRadius: 7, pointBackgroundColor: C.amber, pointBorderColor: C.panel, pointBorderWidth: 2}]},
    options: {parsing: false, scales: {x: xAxis, y: {min: 0, max: 1, ticks: {stepSize: .25, callback: v => (v * 100) + "%"}, grid: {color: "rgba(40,53,74,.45)"}}},
      interaction: {mode: "index", intersect: false},
      plugins: {windowDecor: {mid50: true}, tooltip: {callbacks: {title: i => mmss(i[0].parsed.x), label: i => i.dataset.label === "Bet" ? " " + i.raw.label : ` ${i.dataset.label} ${(i.parsed.y * 100).toFixed(1)}%`}}}},
    plugins: [windowPlugin]});
}
let LIVE_COIN = "BTC", boardAt = 0;
async function loadBoard() {
  let b; try { b = await api("/api/board"); } catch (e) { return; }
  $("#board").innerHTML = b.coins.map(c => {
    const left = c.close ? c.close - b.now : null, m = c.maker, mid = c.bid != null ? (c.bid + c.ask) / 2 : null;
    const st = c.entries ? "Bet placed" : m ? (m.status === "filled" ? `Resting ${m.side === "yes" ? "Up" : "Down"} filled at ${cents(m.price)}` : m.status === "resting" ? `Resting ${m.side === "yes" ? "Up" : "Down"} bid ${cents(m.price)}` : m.status === "pulled" ? "Bid pulled" : "Bid expired") : (c.decision || "Waiting");
    return `<button class="${c.coin === LIVE_COIN ? "on" : ""}" data-c="${c.coin}" aria-label="Show ${esc(c.name)}">
      <div class="c"><span><span class="dot ${c.ok ? "ok" : "bad"}" style="display:inline-block;margin-right:6px;width:6px;height:6px;box-shadow:none"></span>${c.coin}</span><span class="faint" style="font-size:12px">${left != null ? mmss(left) : "--:--"}</span></div>
      <div class="px">${fmtPx(c.S, c.dp)}</div>
      <div class="pp"><span>Bunji ${c.p != null ? pct(c.p, 0) : "—"}</span><span>Kalshi ${mid != null ? pct(mid, 0) : "—"}</span></div>
      <div class="st ${c.entries || (m && m.status === "filled") ? "hot" : ""}">${esc(st)}</div></button>`; }).join("");
  $$("#board button").forEach(x => x.onclick = () => setCoin(x.dataset.c));
}
async function liveTick() {
  let d; try { d = await api("/api/live?coin=" + one()); } catch (e) { return; }
  if (Date.now() - boardAt > 1900) { boardAt = Date.now(); loadBoard(); }
  LIVE_DP = d.dp ?? 2; LIVE_COIN = d.coin || "BTC";
  $("#priceLabel").textContent = `${d.coin} (${d.index})`; $("#legendIdx").textContent = `${d.coin} (${d.index})`;
  $("#probTitle").textContent = `Chance ${d.coin} finishes up`;
  const w = d.window;
  if (w) {
    const left = w.close - d.now, inn = d.now - w.open;
    $("#clock").textContent = mmss(left);
    $("#clockSub").textContent = (left <= 60 ? "Final averaging minute" : "left in this window") + " · closes " + tET(w.close);
    $("#prog").style.width = Math.min(100, inn / 9) + "%";
    $("#windowTitle").textContent = "Window closing " + tET(w.close) + " ET";
    const s = w.series;
    priceChart.data.datasets[0].data = s.map(r => ({x: r[0] - w.open, y: r[1]}));
    priceChart.options.plugins.windowDecor.strike = w.strike;
    const ys = s.map(r => r[1]).concat(w.strike ? [w.strike] : []);
    if (ys.length) { const lo = Math.min(...ys), hi = Math.max(...ys), pad = Math.max(hi * 0.0003, (hi - lo) * .12); priceChart.options.scales.y.min = lo - pad; priceChart.options.scales.y.max = hi + pad; }
    priceChart.update();
    probChart.data.datasets[0].data = s.filter(r => r[4] != null).map(r => ({x: r[0] - w.open, y: r[4]}));
    probChart.data.datasets[1].data = s.filter(r => r[2] != null).map(r => ({x: r[0] - w.open, y: (r[2] + r[3]) / 2}));
    probChart.data.datasets[2].data = (w.entries || []).map(e => ({x: e.ts - w.open, y: e.side === "yes" ? e.price : 1 - e.price,
      label: `Bet ${e.side === "yes" ? "Up" : "Down"} ×${e.n} at ${cents(e.price)}`}));
    const mf = w.maker;
    probChart.data.datasets[3].data = mf && mf.status === "filled" && mf.fill_ts ? [{x: mf.fill_ts - w.open, y: mf.side === "yes" ? mf.price : 1 - mf.price,
      label: `Resting ${mf.side === "yes" ? "Up" : "Down"} bid filled at ${cents(mf.price)}`}] : [];
    probChart.update();
    const n = w.now || {};
    $("#priceNow").textContent = n.S ? fmtPx(n.S) : "—";
    if (n.S && w.strike) { const g = n.S - w.strike; $("#gapNow").innerHTML = `<span class="${cls(g)}">${fmtPx(Math.abs(g))} ${g >= 0 ? "above" : "below"}</span> target`; }
    $("#pModel").textContent = n.p != null ? pct(n.p, 0) : "—";
    $("#pMarket").textContent = n.bid != null ? pct((n.bid + n.ask) / 2, 0) : "—";
    $("#edgeNow").innerHTML = w.edge != null ? `<span class="${cls(w.edge)}">${(w.edge * 100 > 0 ? "+" : "") + (w.edge * 100).toFixed(1)} pts</span>` : "—";
    const dec = $("#decision"); dec.textContent = w.decision || "—"; dec.className = "decision" + ((w.decision || "").startsWith("Bet") ? " bet" : "");
    const mk = $("#makerStatus"), mo = w.maker;
    mk.hidden = !mo;
    if (mo) { mk.className = "decision" + (mo.status === "filled" ? " bet" : "");
      mk.textContent = `Resting ${mo.side === "yes" ? "Up" : "Down"} bid at ${cents(mo.price)}: ` + (mo.status === "filled" ? "filled, no fee" : mo.status === "cancelled" ? "expired unfilled" : mo.status === "pulled" ? "pulled, fair value moved against it" : "waiting for a seller")
        + (mo.replaced ? ` · moved ${mo.replaced}× (started at ${cents(mo.first_price)})` : ""); }
    const fact = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
    $("#facts").innerHTML = [
      fact("Target to beat", w.strike ? fmtPx(w.strike) : "—"),
      fact("Distance from target", n.z != null ? (n.z >= 0 ? "+" : "") + n.z.toFixed(2) + " σ" : "—"),
      fact("Up price / Down price", n.ask != null ? cents(n.ask) + " / " + cents(1 - n.bid) : "—"),
      fact("Volatility (annualized)", n.sig ? (n.sig * Math.sqrt(31536000) * 100).toFixed(0) + "%" : "—"),
      fact("Last-minute momentum", n.mom60 != null ? (n.mom60 >= 0 ? "+" : "") + n.mom60.toFixed(2) + " σ" : "—"),
      fact("Volatility vs 15-min norm", n.vol_ratio != null ? n.vol_ratio.toFixed(2) + "×" : "—"),
      ...(w.final_avg ? [fact("Final-minute average so far", fmtPx(w.final_avg[1]) + ` (${w.final_avg[2]}/60)`)] : [])
    ].join("");
  } else { $("#clock").textContent = "--:--"; }
  const ob = d.orderbook;
  if (ob) {
    const mx = Math.max(1, ...ob.yes.map(l => l[1]), ...ob.no.map(l => l[1]));
    const col = (lv, k, name) => `<div class="${k}"><div class="faint" style="margin-bottom:4px">${name}</div>` + lv.slice(0, 7).map(l =>
      `<div class="row"><span>${cents(l[0])}</span><div class="bar" style="width:${Math.max(4, l[1] / mx * 100)}%" title="${Math.round(l[1]).toLocaleString()} contracts"></div></div>`).join("") + "</div>";
    $("#book").innerHTML = col(ob.yes, "yes", "Bids for Up") + col(ob.no, "no", "Bids for Down");
  }
  const rec = (d.recent || []).slice().reverse();
  $("#tape").innerHTML = rec.length ? rec.map(r => {
    const up = r.result === "yes", res = r.result ? (up ? "up" : "down") : "";
    const call = r.result ? (r.correct ? "✓ called" : "✗ called") : "…";
    return `<div class="tile ${res}" title="${esc(r.ticker)}"><div class="arrow">${r.result ? (up ? "▲" : "▼") : "•"}</div><div class="faint">${tET(r.close_ts)}</div>
      <div class="call">${call} ${r.call === "yes" ? "Up" : "Down"}</div>${r.pnl != null ? `<div class="${cls(r.pnl)}">${money(r.pnl)}</div>` : ""}</div>`;
  }).join("") : '<div class="empty" style="grid-column:1/-1">The first calls appear after minute 5 of the next window.</div>';
  $("#feed").innerHTML = (d.events || []).map(e => `<div><span class="t">${tET(e.ts)}</span><span class="${e.kind === "loss" || e.kind === "error" ? "neg" : e.kind === "win" ? "pos" : ""}">${esc(e.text)}</span></div>`).join("");
}
pages.live = {enter() { if (!priceChart) mkLiveCharts(); clearInterval(liveTimer); boardAt = 0; liveTick(); liveTimer = setInterval(liveTick, 1000); }, leave() { clearInterval(liveTimer); }};

/* ---------- shared bars ---------- */
function roiBars(el, groups, label) {
  if (!groups || !groups.length) { el.innerHTML = '<div class="faint">No settled bets yet.</div>'; return; }
  const mx = Math.max(0.05, ...groups.map(g => Math.abs(g.roi || 0)));
  el.innerHTML = groups.map(g => { const r = g.roi || 0, w = Math.abs(r) / mx * 50;
    return `<div class="b"><span class="muted">${esc(label(g.key))}</span><div class="track"><span class="mid"></span><i style="${r >= 0 ? "left:50%" : "right:50%"};width:${w}%;background:${r >= 0 ? C.up : C.down}"></i></div>
      <span class="num ${cls(r)}" title="${g.n} bets, ${pct(g.win_rate, 0)} won">${pct(r, 1, true)} <span class="faint">(${g.n})</span></span></div>`; }).join("");
}
const statBox = (l, v, s = "", c = "") => `<div><div class="l">${l}</div><div class="v ${c}">${v}</div><div class="s">${s}</div></div>`;

function emptyState(canvas, empty, text) {
  const box = canvas.parentElement; let n = box.querySelector(".chart-empty");
  if (!n) { n = document.createElement("div"); n.className = "chart-empty"; box.appendChild(n); }
  n.textContent = text; n.hidden = !empty; canvas.style.visibility = empty ? "hidden" : "visible";
}
/* ---------- PERFORMANCE ---------- */
let curveChart, dayChart, perfMode = "paper", curveSpan = 0;
$$("#perfMode button").forEach(b => b.onclick = () => { perfMode = b.dataset.v; $$("#perfMode button").forEach(x => x.classList.toggle("on", x === b)); loadPerf(); });
async function loadPerf() {
  const d = await api(`/api/performance?mode=${perfMode}&coin=${COIN}`), s = d.stats;

  const o = d.orders || {}, posted = Object.entries(o).filter(([k]) => k !== "void").reduce((a, [, b]) => a + b, 0);
  $("#perfSub").textContent = perfMode === "maker"
    ? `Paper resting orders: bids placed below Bunji's fair value that only count when a real Kalshi trade goes through the price. No fee. ${posted} placed, ${o.filled || 0} filled, ${o.cancelled || 0} expired unfilled.`
    : perfMode === "live" ? "Real orders on your Kalshi account, at the prices actually filled, after fees."
    : perfMode === "forward" ? "The learner's current best rule, paper-traded exactly as written on new windows. This is the check that matters before real money: does the backtest hold up live?"
    : "Every paper bet the bot made at the asking price, settled against Kalshi's results, after fees.";
  $("#perfStats").innerHTML = statBox("Net profit", money(s.pnl), `${s.settled} settled · ${s.open} open`, cls(s.pnl)) +
    statBox("Return on money invested", pct(s.roi, 1, true), "Profit ÷ total staked $" + (s.staked || 0).toFixed(2), cls(s.roi)) +
    statBox("Win rate", pct(s.win_rate, 1), d.edge && d.edge.needed != null ? `Needed ${pct(d.edge.needed, 1)} to break even (${s.wins} won, ${s.losses} lost)` : `${s.wins} won · ${s.losses} lost`,
            d.edge && d.edge.needed != null ? cls(s.win_rate - d.edge.needed) : "") +
    statBox("Edge per contract", d.edge && d.edge.edge_c != null ? edgeC(d.edge.edge_c) : "—",
            d.edge && d.edge.edge_lo != null ? `95% range ${edgeC(d.edge.edge_lo)} to ${edgeC(d.edge.edge_hi)}` : "Range needs a few settled windows", d.edge ? cls(d.edge.edge_c) : "") +
    statBox("Average win / loss", s.avg_win != null ? money(s.avg_win) : "—", (s.avg_loss != null ? "Average loss " + money(s.avg_loss) : "") + (s.profit_factor != null ? `; profit factor ${s.profit_factor}` : "")) +
    statBox("Worst drop", money(-s.max_drawdown), s.streak ? `Current ${s.streak}-bet ${s.streak_kind} streak` : "");
  const curve = d.curve.map(([t, v]) => ({x: t * 1000, y: v}));
  curveSpan = curve.length > 1 ? curve[curve.length - 1].x - curve[0].x : 0;
  if (!curveChart) curveChart = new Chart($("#curveChart"), {type: "line", data: {datasets: [{data: [], borderColor: C.blue, borderWidth: 2, pointRadius: 0, fill: {target: "origin", above: "rgba(94,143,234,.12)", below: "rgba(232,97,92,.12)"}}]},
    options: {parsing: false, scales: {x: {type: "linear", ticks: {maxTicksLimit: 6, callback: v => curveSpan < 2 * 86400e3 ? tET(v / 1000) : dET(v / 1000)}}, y: {ticks: {maxTicksLimit: 6, callback: v => money(v, false)}}},
      interaction: {mode: "index", intersect: false}, plugins: {tooltip: {callbacks: {title: i => dET(i[0].parsed.x / 1000) + " " + tET(i[0].parsed.x / 1000), label: i => " Total " + money(i.parsed.y)}}}}});
  curveChart.data.datasets[0].data = curve; curveChart.update();
  emptyState($("#curveChart"), curve.length < 2, "The profit line starts after the first two settled bets.");
  if (!dayChart) dayChart = new Chart($("#dayChart"), {type: "bar", data: {labels: [], datasets: [{data: [], borderRadius: 4, maxBarThickness: 26}]},
    options: {scales: {y: {ticks: {maxTicksLimit: 6, callback: v => money(v, false)}}, x: {grid: {display: false}}}, plugins: {tooltip: {callbacks: {label: i => " " + money(i.parsed.y)}}}}});
  dayChart.data.labels = d.days.map(x => x.key.slice(5)); dayChart.data.datasets[0].data = d.days.map(x => x.pnl);
  dayChart.data.datasets[0].backgroundColor = d.days.map(x => x.pnl >= 0 ? C.up : C.down); dayChart.update();
  emptyState($("#dayChart"), !d.days.length, "Daily results appear after the first settled bet.");
  renderEdgeTable(d);
  roiBars($("#byMinute"), d.by_minute, k => "Minute " + k);
  roiBars($("#byPrice"), d.by_price, k => k);
  roiBars($("#byCoin"), COIN === "ALL" ? d.by_coin : [], k => k);
  roiBars($("#bySide"), d.by_side, k => k);
  roiBars($("#byHour"), d.by_hour.filter(g => g.n >= 1), k => (k % 12 || 12) + (k < 12 ? " am" : " pm"));
  const t = $("#tradeTable");
  t.innerHTML = `<thead><tr><th>Time (ET)</th><th>Coin</th><th>Bet</th><th class="r">Price</th><th class="r">Contracts</th><th class="r">Staked</th><th class="r">Model</th><th class="r">Edge</th><th>Result</th><th class="r">Profit</th></tr></thead><tbody>` +
    (d.trades.length ? d.trades.map(x => `<tr class="click" data-id="${x.id}"><td>${dET(x.ts)} ${tET(x.ts)}</td><td>${x.coin}</td><td>${side(x.side)}</td><td class="r">${cents(x.price)}</td><td class="r">${x.contracts}</td><td class="r">$${x.staked.toFixed(2)}</td>
      <td class="r">${x.p_model != null ? pct(x.p_model, 0) : "—"}</td><td class="r">${x.edge != null ? (x.edge * 100).toFixed(1) : "—"}</td>
      <td>${x.result ? (x.pnl > 0 ? '<span class="chip up">Won</span>' : '<span class="chip down">Lost</span>') : '<span class="chip neutral">Open</span>'}</td><td class="r ${cls(x.pnl)}">${money(x.pnl)}</td></tr>
      ${x.diagnosis ? `<tr class="detail" hidden data-for="${x.id}"><td colspan="10">${esc(x.diagnosis)}</td></tr>` : ""}`).join("")
    : `<tr><td colspan="10" class="empty">${perfMode === "live" ? "No real-money bets yet. Real money is off until you switch it on in Settings." : perfMode === "maker" ? "No resting orders have filled yet. They're placed in the first minutes of each window." : perfMode === "forward" ? "No forward-test bets yet. They start once a coin's model is trained and its rule finds a qualifying price." : "No bets yet. The bot bets only when it finds an edge."}</td></tr>`) + "</tbody>";
  $$("tr.click", t).forEach(r => r.onclick = () => { const dr = $(`tr[data-for="${r.dataset.id}"]`, t); if (dr) dr.hidden = !dr.hidden; });
}
function edgeC(v) { return v == null ? "—" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(1) + "¢"; }
function renderEdgeTable(d) {
  const groups = [["All settled bets", d.edge]].concat((d.edge_side || []).map(g => [g.key, g]), (d.edge_trend || []).map(g => [
    {"with the market": "With the past hour's market direction", "against the market": "Against the past hour's direction", "flat market": "Flat market (no clear direction)", unknown: "Direction not recorded"}[g.key] || g.key, g]),
    (d.edge_price || []).map(g => ["Price " + g.key, g]));
  $("#edgeTable").innerHTML = `<thead><tr><th>Bets</th><th class="r">Count</th><th class="r">Win rate</th><th class="r">Needed</th><th class="r">Edge per contract</th><th class="r">95% range</th><th class="r">Profit</th></tr></thead><tbody>` +
    groups.filter(([, g]) => g && g.bets).map(([k, g], i) => `<tr${i === 0 ? ' style="font-weight:600"' : ""}><td>${esc(k)}</td><td class="r">${g.bets}</td>
      <td class="r ${cls(g.win_rate - g.needed)}">${pct(g.win_rate, 1)}</td><td class="r">${pct(g.needed, 1)}</td>
      <td class="r ${cls(g.edge_c)}">${edgeC(g.edge_c)}</td><td class="r faint">${g.edge_lo != null ? edgeC(g.edge_lo) + " to " + edgeC(g.edge_hi) : "—"}</td>
      <td class="r ${cls(g.pnl)}">${money(g.pnl)}</td></tr>`).join("") + "</tbody>";
  $("#edgeNote").textContent = "Needed: the average price paid plus Kalshi's fee per contract, which is the win rate that breaks even. Edge per contract: profit per $1 contract, in cents. " +
    "The 95% range treats bets on different coins in the same 15 minutes as one, because they win and lose together; an edge is only real when the whole range sits above zero. " +
    "Market direction: the coin's move over the hour before the bet (a trend is more than about half a percent).";
}
let perfTimer; pages.performance = {enter() { loadPerf(); perfTimer = setInterval(loadPerf, 30000); }, leave() { clearInterval(perfTimer); }};

/* ---------- CALLS ---------- */
let calibChart;
async function loadCalls() {
  const d = await api("/api/calls?coin=" + COIN);
  if (STATE) $("#callMinute").textContent = (await api("/api/settings")).config.call_minute;
  const better = d.accuracy != null && d.market_accuracy != null ? d.accuracy - d.market_accuracy : null;
  $("#callStats").innerHTML = statBox("Called correctly", pct(d.accuracy, 1), `${d.right} right · ${d.wrong} wrong`) +
    statBox("Kalshi favorite correct", pct(d.market_accuracy, 1), better != null ? `Bunji ${better >= 0 ? "ahead by" : "behind by"} ${Math.abs(better * 100).toFixed(1)} pts` : "") +
    statBox("Windows called", d.total, "") +
    statBox("Prediction error", d.brier_model ?? "—", d.brier_market != null ? "Kalshi " + d.brier_market + " (lower is better)" : "") +
    statBox("Streak", d.streak || "—", d.streak ? d.streak_kind + " in a row" : "") +
    statBox("Calls with a bet", d.calls.filter(c => c.bet_side).length, "");
  const pts = k => d.calibration.filter(b => b[k + "_actual"] != null && b[k + "_n"] >= 3).map(b => ({x: b.bin, y: b[k + "_actual"], n: b[k + "_n"]}));
  if (!calibChart) calibChart = new Chart($("#calibChart"), {type: "line", data: {datasets: [
      {label: "Perfect", data: [{x: 0, y: 0}, {x: 1, y: 1}], borderColor: "rgba(113,128,154,.6)", borderDash: [3, 4], borderWidth: 1, pointRadius: 0},
      {label: "Bunji", data: [], borderColor: C.blue, backgroundColor: C.blue, borderWidth: 2, pointRadius: 4},
      {label: "Kalshi", data: [], borderColor: C.market, backgroundColor: C.market, borderDash: [5, 4], borderWidth: 1.6, pointRadius: 3}]},
    options: {parsing: false, scales: {x: {type: "linear", min: 0, max: 1, title: {display: true, text: "Predicted chance of Up"}, ticks: {callback: v => v * 100 + "%"}},
      y: {min: 0, max: 1, title: {display: true, text: "Actually went up"}, ticks: {callback: v => v * 100 + "%"}}},
      plugins: {legend: {display: true, labels: {boxWidth: 18, boxHeight: 2}}, tooltip: {callbacks: {label: i => ` ${i.dataset.label}: ${(i.parsed.y * 100).toFixed(0)}% up${i.raw.n ? ` (${i.raw.n} snapshots)` : ""}`}}}}});
  calibChart.data.datasets[1].data = pts("model"); calibChart.data.datasets[2].data = pts("market"); calibChart.update();
  $("#confBars").innerHTML = d.by_confidence.map(g => `<div class="b"><span class="muted">${g.label} sure</span><div class="track"><i style="left:0;width:${(g.accuracy || 0) * 100}%;background:${C.blue}"></i></div><span class="num">${pct(g.accuracy, 0)} <span class="faint">(${g.n})</span></span></div>`).join("");
  $("#callTable").innerHTML = `<thead><tr><th>Window closed</th><th>Coin</th><th>Call</th><th class="r">Bunji</th><th class="r">Kalshi</th><th>Bet</th><th>Result</th><th>Right?</th></tr></thead><tbody>` +
    (d.calls.length ? d.calls.map(c => `<tr><td>${dET(c.close_ts)} ${tET(c.close_ts)}</td><td>${c.coin}</td><td>${side(c.call)}</td><td class="r">${pct(c.p_model, 0)}</td><td class="r">${pct(c.p_market, 0)}</td>
      <td>${c.bet_side ? side(c.bet_side) : '<span class="faint">No bet</span>'}</td><td>${c.result ? (c.result === "yes" ? "▲ Up" : "▼ Down") : '<span class="faint">Pending</span>'}</td>
      <td>${c.result ? (c.correct ? '<span class="pos">✓ Right</span>' : '<span class="neg">✗ Wrong</span>') : ""}</td></tr>`).join("")
    : '<tr><td colspan="8" class="empty">The first call is made at minute 5 of the next window.</td></tr>') + "</tbody>";
}
pages.calls = {enter: loadCalls};

/* ---------- LEARNING ---------- */
const TAGS = {coin_flip: "Coin-flip entry", underdog: "Bet the underdog", expensive: "Expensive favorite", momentum_against: "Momentum against the bet",
  volatile: "Volatility had jumped", quiet: "Market unusually quiet", late_reversal: "Late reversal", vol_spike_after: "Volatility spike after entry",
  decided_in_final_minute: "Flipped in the final minute"};
const TAG_HELP = {coin_flip: "Price was within 0.35σ of the target when the bet was placed", underdog: "Paid under 50¢, against Kalshi's favorite",
  expensive: "Paid over 75¢, so a win pays little", momentum_against: "Price moved against the bet over the minute before entry",
  volatile: "Short-term volatility was over 1.4× its 15-minute norm", quiet: "Short-term volatility was under 0.7× its norm",
  late_reversal: "Was winning by 0.5σ or more at entry, then finished on the wrong side", vol_spike_after: "Volatility after entry ran over 1.5× the estimate",
  decided_in_final_minute: "The side leading going into the final minute lost"};
function verdictHtml(v, extra) {
  const k = v === "Edge looks real" ? "good" : v === "Promising, not proven" ? "mid" : "none";
  return `<span class="badge ${k}">${esc(v || "Not trained yet")}</span><div>${extra}</div>`;
}
const MODEL_NAMES = {market: "Kalshi price", math: "Math model", math_vol: "Math + volatility forecast", learned: "Learned blend",
  learned_plus: "Learned blend+ (more inputs)", learned_plus_smooth: "Learned blend+ (smoothed)"};
async function loadLearning() {
  const d = await api("/api/insights?coin=" + one()), rep = d.report && !d.report.skipped ? d.report : null;
  $("#learnTitle").textContent = "Learning · " + d.coin;
  if (rep) {
    const b = rep.strategy.best, te = b.test || {};
    $("#verdict").innerHTML = verdictHtml(rep.verdict, `Trained on <b>${rep.data.windows.toLocaleString()}</b> windows (${dET(rep.data.from)} – ${dET(rep.data.to)}), last run ${dET(rep.generated)} ${tET(rep.generated)}.
      Best rules on unseen windows: <b class="${cls(te.pnl)}">${pct(te.roi, 1, true)}</b> return over ${te.bets ?? 0} bets, ${pct(te.win_rate, 0)} won${rep.beats_market === false ? "; the model is not yet more accurate than Kalshi's own price" : ""}.
      <span class="muted">${rep.verdict === "Edge looks real" ? "Start small and watch the real fills." : rep.verdict === "Promising, not proven" ? "Keep paper trading until the paper record confirms it." : "Keep paper trading; real money is not recommended."}</span>`);
    $("#diagTable").innerHTML = `<thead><tr><th>Condition</th><th class="r">Share of losses</th><th class="r">Lost when present</th><th class="r">Avg profit per bet (old → new)</th></tr></thead><tbody>` +
      rep.diagnosis.filter(x => x.train || x.test).map(x => { const a = x.train || {}, b2 = x.test || {};
        return `<tr><td>${esc(TAGS[x.tag] || x.tag)}<div class="faint" style="font-size:12px">${esc(TAG_HELP[x.tag] || x.text)}</div></td><td class="r">${pct(b2.share_of_losses ?? a.share_of_losses, 0)}</td>
        <td class="r">${pct(b2.loss_rate ?? a.loss_rate, 0)}</td><td class="r"><span class="${cls(a.avg_pnl)}">${money(a.avg_pnl)}</span> → <span class="${cls(b2.avg_pnl)}">${money(b2.avg_pnl)}</span></td></tr>`; }).join("") + "</tbody>";
  } else { $("#verdict").innerHTML = verdictHtml(null, d.report && d.report.skipped ? `${d.coin}: ${esc(d.report.skipped)}. Its history is still downloading; training starts automatically.` : "The first training run starts automatically once history is available.");
    $("#diagTable").innerHTML = ""; }
  const r = d.rules || (await api("/api/settings")).rules;
  const wo = (rep && rep.watchouts) || [];
  $("#watchouts").innerHTML = `<dl class="facts">
      <dt>Minimum edge after fees</dt><dd>${(r.min_edge * 100).toFixed(0)} pts</dd>
      <dt>Entry window</dt><dd>${r.entry_min_secs_in / 60}–${r.entry_max_secs_in / 60} min</dd>
      <dt>Price range</dt><dd>${cents(r.min_price)}–${cents(r.max_price)}</dd></dl>
      <div class="faint" style="font-size:12.5px;margin-top:8px">Using ${esc(r.source)}.</div>` +
    `<div style="margin-top:12px" class="grid">${wo.length ? wo.map(w => `<div class="pm"><b>Avoid: ${esc(TAGS[w.tag] || w.tag)}</b><span class="muted">${esc(TAG_HELP[w.tag] || w.why)}</span></div>`).join("") : '<div class="faint">No watch-out rules yet: no condition has lost money consistently enough, in both older and newer windows, to block it.</div>'}</div>`;
  const m = d.model || {};
  const f = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
  $("#modelFacts").innerHTML = rep ? f("Model in use", esc(MODEL_NAMES[rep.champion] || (m.kind === "logistic" ? "Learned blend" : "Math model"))) + f("Version", esc(m.version || "built-in")) +
    (rep.vol_model ? f("Volatility forecast", `explains ${pct(rep.vol_model.r2, 0)} of how volatility changes`) : "") +
    Object.entries(rep.models).map(([k, v]) => f(esc(MODEL_NAMES[k] || k) + " (unseen)", pct(v.test.accuracy, 1) + ` · log loss ${v.test.logloss}`)).join("") +
    (m.importance ? f("Strongest inputs", esc(m.importance.slice(0, 5).map(x => x[0]).join(", "))) : "") : "";
  $("#postMortems").innerHTML = d.losses.length ? d.losses.map(x => `<div class="pm"><div class="h"><span>${dET(x.ts)} ${tET(x.ts)} · ${x.side === "yes" ? "Up" : "Down"} at ${cents(x.price)}</span><span class="neg">${money(x.pnl)}</span></div>
      <div>${esc(x.diagnosis || "Placed by an earlier version of the bot, before diagnostics were recorded.")}</div><div class="tags">${JSON.parse(x.tags || "[]").map(t => `<span class="tag">${esc(TAGS[t] || t)}</span>`).join("")}</div></div>`).join("")
    : '<div class="faint">No losing bets yet. Each loss will be explained here.</div>';
}
$("#learnNow").onclick = async () => { await api("/api/learn", {method: "POST"}); toast("Retraining started. Results appear here in about a minute."); };
pages.learning = {enter: loadLearning};

/* ---------- RESEARCH ---------- */
let timingChart, accChart;
function coinTable(ov, pooled) {
  const pc = (pooled && pooled.coins) || {};
  $("#coinTable").innerHTML = `<thead><tr><th>Coin</th><th class="r">Windows</th><th>Verdict</th><th class="r">Unseen: bets</th><th class="r">Unseen: return</th><th class="r">t-score</th><th class="r">Model vs Kalshi (log loss)</th><th class="r" title="One model fitted on every coin together">All-coins model</th><th class="r">Resting bids</th><th class="r">Forward test</th></tr></thead><tbody>` +
    (ov || []).map(o => { const t = o.test || {}, mk = o.maker || {}, pq = pc[o.coin];
      return `<tr class="click" data-c="${o.coin}"><td><b>${o.coin}</b></td><td class="r">${o.windows != null ? o.windows.toLocaleString() : "—"}</td>
      <td>${o.verdict ? esc(o.verdict) : `<span class="faint">${esc(o.skipped ? "Waiting for history" : "Not trained yet")}</span>`}</td>
      <td class="r">${t.bets ?? "—"}</td><td class="r ${cls(t.roi)}">${t.roi != null ? pct(t.roi, 1, true) : "—"}</td><td class="r">${t.t ?? "—"}</td>
      <td class="r">${o.model_ll != null ? `${o.model_ll} <span class="faint">vs ${o.market_ll}</span>` : "—"}</td>
      <td class="r">${pq ? `${pq.pooled.test.logloss} <span class="${pq.beats_market ? "pos" : "faint"}">${pq.beats_market ? "beats Kalshi" : "vs " + pq.market.test.logloss}</span>` : "—"}</td>
      <td class="r ${cls(mk.roi)}">${mk.fills ? `${pct(mk.roi, 1, true)} <span class="faint">(${mk.fills})</span>` : "—"}</td>
      <td class="r ${cls((o.forward || {}).roi)}">${(o.forward || {}).bets ? `${pct(o.forward.roi, 1, true)} <span class="faint">(${o.forward.bets})</span>` : "—"}</td></tr>`; }).join("") + "</tbody>";
  $$("#coinTable tr.click").forEach(x => x.onclick = () => setCoin(x.dataset.c));
}
async function loadResearch() {
  const r = await api("/api/research?coin=" + one());
  coinTable(r.overview, r.pooled);
  $("#resTitle").textContent = "Research · " + r.coin;
  const inc = r.incentives || {};
  const incLine = inc.ts ? `<p class="faint" style="margin-top:10px">${inc.matches && inc.matches.length ? `Kalshi is paying liquidity or volume rewards on: ${esc([...new Set(inc.matches.flatMap(m => m.series))].join(", "))}. Rewards would add to resting-order returns.` : `No Kalshi liquidity or volume rewards on these markets right now (checked ${inc.checked} programs at ${tET(inc.ts)}).`}</p>` : "";
  $("#makerBox").innerHTML = (r.maker ? makerHtml(r.maker) : "Running once Kalshi's trade history for this coin finishes downloading.") + incLine;
  if (!r.data || r.skipped) { $("#resStats").innerHTML = statBox("Research", "Waiting for history", r.skipped ? esc(r.skipped) : "Runs automatically after the first history download");
    $("#ruleTable").innerHTML = ""; $("#wfTable").innerHTML = ""; return; }
  const b = r.strategy.best, te = b.test || {}, tr = b.train || {};
  $("#resStats").innerHTML = statBox("Verdict", `<span style="font-size:20px;line-height:1.25;display:block">${esc(r.verdict)}</span>`, `t-score ${te.t ?? "—"} on unseen windows (2+ is solid)`) +
    statBox("Windows analysed", r.data.windows.toLocaleString(), `${dET(r.data.from)} – ${dET(r.data.to)}`) +
    statBox("Best rules, older windows", pct(tr.roi, 1, true), `${tr.bets} bets`, cls(tr.roi)) +
    statBox("Same rules, unseen windows", pct(te.roi, 1, true), `${te.bets} bets · ${pct(te.win_rate, 0)} won`, cls(te.roi)) +
    statBox("Model vs Kalshi", r.models[r.champion].test.logloss, "Kalshi " + r.models.market.test.logloss + " (lower is better)") +
    statBox("Forward test (live paper)", r.forward && r.forward.bets ? pct(r.forward.roi, 1, true) : "—", r.forward && r.forward.bets ? `${r.forward.bets} bets since ${dET(r.forward.since)} · t ${r.forward.t ?? "—"}` : "Starts with the next qualifying window", cls((r.forward || {}).roi));
  if (!timingChart) timingChart = new Chart($("#timingChart"), {type: "bar", data: {labels: [], datasets: [{data: [], borderRadius: 4, maxBarThickness: 22}]},
    options: {scales: {y: {ticks: {callback: v => (v * 100).toFixed(0) + "%"}}, x: {grid: {display: false}, title: {display: true, text: "Minute of entry"}}},
      plugins: {tooltip: {callbacks: {label: i => ` ${pct(i.parsed.y, 1, true)} return · ${r.timing[i.dataIndex].bets} bets`}}}}});
  timingChart.data.labels = r.timing.map(t => t.minute); timingChart.data.datasets[0].data = r.timing.map(t => t.roi || 0);
  timingChart.data.datasets[0].backgroundColor = r.timing.map(t => (t.roi || 0) >= 0 ? C.up : C.down); timingChart.update();
  if (!accChart) accChart = new Chart($("#accChart"), {type: "bar", data: {labels: [], datasets: [{data: [], borderRadius: 4, maxBarThickness: 22}]},
    options: {scales: {x: {grid: {display: false}, title: {display: true, text: "Minute"}}, y: {title: {display: true, text: "Bunji error − Kalshi error"}, ticks: {maxTicksLimit: 6}}},
      plugins: {tooltip: {callbacks: {label: i => { const a = r.accuracy_by_minute[i.dataIndex]; return [` Bunji ${a.model.brier.toFixed(4)} · Kalshi ${a.market.brier.toFixed(4)}`, i.parsed.y < 0 ? " Bunji more accurate" : " Kalshi more accurate"]; }}}}}});
  accChart.data.labels = r.accuracy_by_minute.map(a => a.minute);
  accChart.data.datasets[0].data = r.accuracy_by_minute.map(a => +(a.model.brier - a.market.brier).toFixed(5));
  accChart.data.datasets[0].backgroundColor = r.accuracy_by_minute.map(a => a.model.brier <= a.market.brier ? C.up : C.down); accChart.update();
  const wf = r.strategy.walk_forward || [], wa = r.strategy.walk_forward_all || {}, bb = r.strategy.best || {};
  $("#wfTable").innerHTML = wf.length ? `<thead><tr><th>Period</th><th class="r">Bets</th><th class="r">Return</th><th class="r">Won</th><th class="r">t-score</th></tr></thead><tbody>` +
    wf.map(f => `<tr><td>${dET(f.from)} – ${dET(f.to)}</td><td class="r">${f.bets}</td><td class="r ${cls(f.roi)}">${f.roi != null ? pct(f.roi, 1, true) : "—"}</td><td class="r">${pct(f.win_rate, 0)}</td><td class="r">${f.t ?? "—"}</td></tr>`).join("") +
    `<tr><td><b>All periods</b> <span class="faint">(rule: ${bb.min_edge != null ? (bb.min_edge * 100).toFixed(0) + " pts, minutes " + bb.minutes[0] + "–" + bb.minutes[1] + ", " + cents(bb.band[0]) + "–" + cents(bb.band[1]) : ""})</span></td><td class="r"><b>${wa.bets}</b></td><td class="r ${cls(wa.pnl)}"><b>${money(wa.pnl)}</b></td><td class="r">${wa.positive_periods}/${wa.periods} periods up</td><td class="r"><b>${wa.t ?? "—"}</b></td></tr></tbody>`
    : '<tbody><tr><td class="faint">Appears after the next retrain.</td></tr></tbody>';
  $("#ruleTable").innerHTML = `<thead><tr><th>Minimum edge</th><th>Entry minutes</th><th>Price range</th><th class="r">Older: bets</th><th class="r">Older: return</th><th class="r">Middle: return</th><th class="r">Unseen: bets</th><th class="r">Unseen: return</th><th class="r">Unseen: won</th><th class="r">t-score</th></tr></thead><tbody>` +
    r.strategy.top.map(x => `<tr><td>${(x.min_edge * 100).toFixed(0)} pts</td><td>${x.minutes[0]}–${x.minutes[1]}</td><td>${cents(x.band[0])}–${cents(x.band[1])}</td>
      <td class="r">${x.train.bets}</td><td class="r ${cls(x.train.roi)}">${pct(x.train.roi, 1, true)}</td><td class="r ${cls((x.val || {}).roi)}">${x.val ? pct(x.val.roi, 1, true) : "—"}</td><td class="r">${x.test.bets}</td><td class="r ${cls(x.test.roi)}">${pct(x.test.roi, 1, true)}</td><td class="r">${pct(x.test.win_rate, 0)}</td><td class="r">${x.test.t ?? "—"}</td></tr>`).join("") + "</tbody>";
}
function makerHtml(m) {
  return `<p class="muted">${esc(m.summary || "")}</p><table><thead><tr><th>Rule</th><th class="r">Orders filled</th><th class="r">Fill rate</th><th class="r">Return</th><th class="r">Won</th><th class="r">t-score</th></tr></thead><tbody>` +
    (m.rows || []).map(x => `<tr><td>${esc(x.rule)}</td><td class="r">${x.fills}</td><td class="r">${pct(x.fill_rate, 0)}</td><td class="r ${cls(x.roi)}">${pct(x.roi, 1, true)}</td><td class="r">${pct(x.win_rate, 0)}</td><td class="r">${x.t ?? "—"}</td></tr>`).join("") + "</tbody></table>";
}
pages.research = {enter: loadResearch};

/* ---------- SETTINGS ---------- */
const FIELDS = [["stake_dollars", "Paper stake per bet ($)", "Money per paper bet."], ["min_edge", "Minimum edge (0.04 = 4 pts)", "Bet only when the model beats price + fee by this much."],
  ["entry_min_secs_in", "Earliest entry (seconds in)", ""], ["entry_max_secs_in", "Latest entry (seconds in)", ""], ["min_price", "Lowest price (0–1)", ""], ["max_price", "Highest price (0–1)", ""],
  ["daily_loss_limit_dollars", "Paper daily loss limit ($)", ""], ["call_minute", "Call minute", "When each window's Up/Down call is recorded."],
  ["maker_edge", "Resting orders: bid this far below fair value", "0.04 = 4 points below Bunji's probability."],
  ["maker_max_minute", "Resting orders: latest minute to place", "Orders are placed from minute 1 to this minute and expire 60 s before the close."],
  ["max_same_direction_per_window", "Risk: same-direction bets per window", "At most this many Up (or Down) bets across all coins in one 15 minutes. 0 turns the limit off."],
  ["live_loss_streak_halt", "Real money: pause after this many losses in a row", "For the rest of the day. 0 turns it off."],
  ["live_max_bet_dollars", "Real money: max per bet ($)", ""], ["live_daily_loss_dollars", "Real money: daily loss limit ($)", ""], ["live_total_budget_dollars", "Real money: total budget ($)", "The most it can ever have at stake."]];
async function loadSettings() {
  const s = await api("/api/settings"), c = s.config;
  $$("#modeSeg button").forEach(b => b.classList.toggle("on", b.dataset.v === c.mode));
  $("#modeHelp").textContent = c.mode === "live" ? "Real orders are being placed within your limits." : c.mode === "paper" ? "The bot records the bets it would make, without real money." : "The bot keeps collecting data but makes no bets.";
  $("#rulesForm").innerHTML = FIELDS.map(([k, l, h]) => `<div class="field"><label for="f-${k}">${l}</label><input id="f-${k}" data-k="${k}" type="number" step="any" value="${c[k]}">${h ? `<div class="hint">${h}</div>` : ""}</div>`).join("") +
    `<div class="field"><label for="f-hours">Trading hours (ET, start–end)</label><input id="f-hours" value="${c.trade_hours_et[0]}-${c.trade_hours_et[1]}"></div>
     <div class="field"><label for="f-strategy">Real money uses</label><select id="f-strategy"><option value="taker" ${c.live_strategy === "taker" ? "selected" : ""}>Paper-bet rules (takes the ask)</option><option value="resting" ${c.live_strategy === "resting" ? "selected" : ""}>Resting orders (lost money in testing)</option></select><div class="hint">Only matters when Mode is Real money. Resting orders also need "Place resting bids" on.</div></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="f-maker" ${c.maker_enabled ? "checked" : ""}> Place resting bids</label><div class="hint">Off since Dec 4: most resting-bid losses were bids filled just before the price ran against them.</div></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="f-newsaside" ${c.news_stand_aside !== false ? "checked" : ""}> Stand aside near scheduled releases</label><div class="hint">Skips windows from 5 minutes before a jobs, CPI or PPI release to 15 minutes after, and an hour after a Fed decision. Those windows move about twice as much.</div></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="f-auto" ${c.auto_tune ? "checked" : ""}> Use the learner's rules</label><div class="hint">When on, entry minutes, price range and minimum edge come from the latest research.</div></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="f-reprice" ${c.maker_reprice ? "checked" : ""}> Move resting bids with fair value</label><div class="hint">Lowers a bid when Bunji's probability falls and pulls it if no edge is left.</div></div>
     <div class="field"><label>Coins to paper-trade</label><div class="checks" id="f-coins">${["BTC", "ETH", "SOL", "XRP", "DOGE"].map(k => `<label class="toggle"><input type="checkbox" value="${k}" ${c.coins.includes(k) ? "checked" : ""}> ${k}</label>`).join(" ")}</div><div class="hint">Adding or removing a coin takes effect after Restart engine.</div></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="f-reqedge" ${c.live_requires_edge !== false ? "checked" : ""}> Real money only after a proven edge</label><div class="hint">Real orders wait until a coin's verdict is at least "Promising, not proven". Recommended.</div></div>
     <div class="field"><label class="toggle"><input type="checkbox" id="f-reqgate" ${c.live_requires_gate !== false ? "checked" : ""}> Real money only after the decision rule passes</label><div class="hint">The rule written down for Dec 14–18 (Team page). Recommended.</div></div>
     <div class="field"><label>Coins allowed to use real money</label><div class="checks" id="f-livecoins">${["BTC", "ETH", "SOL", "XRP", "DOGE"].map(k => `<label class="toggle"><input type="checkbox" value="${k}" ${(c.live_coins || []).includes(k) ? "checked" : ""}> ${k}</label>`).join(" ")}</div><div class="hint">Only matters when Mode is Real money.</div></div>`;
  $("#rulesSource").textContent = "Rules in use come from " + s.rules.source;
  const a = await api("/api/account"), bal = a.balance || {};
  const f = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
  $("#acctFacts").innerHTML = bal.balance_dollars != null ? f("Cash", "$" + (+bal.balance_dollars).toFixed(2)) + f("Portfolio value", "$" + (+bal.portfolio_value_dollars).toFixed(2)) + f("Updated", tET(a.ts)) : f("Account", "Not connected");
  const pos = ((a.positions || {}).market_positions || []).filter(p => +(p.position_fp ?? p.position ?? 0) !== 0);
  $("#positions").innerHTML = pos.length ? `<table><thead><tr><th>Market</th><th class="r">Position</th><th class="r">Exposure</th></tr></thead><tbody>${pos.map(p => `<tr><td>${esc(p.ticker)}</td><td class="r">${esc(p.position_fp ?? p.position)}</td><td class="r">${esc(p.market_exposure_dollars ?? "")}</td></tr>`).join("")}</tbody></table>` : "No open positions.";
}
$("#saveRules").onclick = async () => {
  const body = {}; $$("#rulesForm input[data-k]").forEach(i => body[i.dataset.k] = +i.value);
  const h = $("#f-hours").value.split("-").map(x => +x.trim()); if (h.length === 2) body.trade_hours_et = h;
  body.auto_tune = $("#f-auto").checked; body.live_strategy = $("#f-strategy").value; body.maker_reprice = $("#f-reprice").checked;
  body.coins = $$("#f-coins input:checked").map(i => i.value); body.live_coins = $$("#f-livecoins input:checked").map(i => i.value);
  body.live_requires_edge = $("#f-reqedge").checked; body.maker_enabled = $("#f-maker").checked; body.news_stand_aside = $("#f-newsaside").checked; body.live_requires_gate = $("#f-reqgate").checked;
  try { await api("/api/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}); toast("Rules saved"); loadSettings(); pollState(); }
  catch (e) { toast(e.message); }
};
$$("#modeSeg button").forEach(b => b.onclick = async () => {
  const v = b.dataset.v;
  if (v === "live") {
    const c = (await api("/api/settings")).config;
    $("#liveLimits").innerHTML = `<dt>Strategy</dt><dd>${c.live_strategy === "resting" ? "Resting orders" : "Paper-bet rules"}</dd><dt>Coins</dt><dd>${esc((c.live_coins || ["BTC"]).join(", "))}</dd><dt>Waits for a proven edge</dt><dd>${c.live_requires_edge !== false ? "Yes" : "No"}</dd><dt>Max per bet</dt><dd>$${c.live_max_bet_dollars.toFixed(2)}</dd><dt>Daily loss limit</dt><dd>$${c.live_daily_loss_dollars.toFixed(2)}</dd><dt>Total budget</dt><dd>$${c.live_total_budget_dollars.toFixed(2)}</dd>`;
    $("#liveConfirm").value = ""; $("#liveDialog").showModal(); return;
  }
  await api("/api/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode: v})});
  toast(v === "paper" ? "Paper trading" : "Paused"); loadSettings(); pollState();
});
$("#liveCancel").onclick = () => $("#liveDialog").close();
$("#liveGo").onclick = async () => {
  try { await api("/api/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode: "live", confirm: $("#liveConfirm").value.trim()})});
    $("#liveDialog").close(); toast("Real-money trading is on"); loadSettings(); pollState(); }
  catch (e) { toast(e.message); }
};
async function stopAll() {
  try { const r = await api("/api/stop", {method: "POST"}); toast(`Stopped. ${r.cancelled} real order(s) cancelled.`); pollState(); if (current === "settings") loadSettings(); }
  catch (e) { toast("Stop failed: " + e.message); }
}
$("#stopAll").onclick = stopAll; $("#stopSide").onclick = stopAll;
$("#restartBtn").onclick = async () => { try { await api("/api/restart", {method: "POST"}); } catch (e) {} toast("Restarting the engine…"); setTimeout(pollState, 15000); };
pages.settings = {enter: loadSettings};

$("#exportCsv").onclick = async () => {
  try { const r = await api("/api/export", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode: perfMode, coin: COIN})});
    toast(`Saved ${r.rows} bets to Bunji › Exports › ${r.name}`); }
  catch (e) { toast("Export failed: " + e.message); }
};

/* ---------- TODAY ---------- */
// fixed order: a book keeps its color every day (validated dark palette, 8 slots; team and the stopped book are table-only)
const TODAY_COLORS = {forward: "#338ced", paper: "#e76624", bunji: "#00a888", late: "#d28e05", online: "#e24d8b",
  online_late: "#0aac23", regime: "#9887ef", capped: "#eb6263"};
const TAPE_CHIP = {confirmed: ['up', 'Yes'], near: ['neutral', 'Within 1¢'], worse: ['down', 'No: dearer'], quiet: ['down', 'No trades'],
  "no tape": ['neutral', 'No tape'], checking: ['neutral', 'Checking']};
let todayChart, todayTimer, todayDay = null, todayRep = null;
const addDays = (d, n) => { const x = new Date(d + "T12:00:00Z"); x.setUTCDate(x.getUTCDate() + n); return x.toISOString().slice(0, 10); };
$$("#todayNav button").forEach(b => b.onclick = () => {
  const cur = todayRep ? todayRep.day : null;
  if (b.dataset.d === "today") todayDay = null;
  else if (cur) { const nd = addDays(cur, b.dataset.d === "prev" ? -1 : 1); todayDay = todayRep.is_today && b.dataset.d === "next" ? null : nd; }
  loadToday();
});
async function loadToday() {
  const d = await api(`/api/today?coin=${COIN}` + (todayDay ? `&day=${todayDay}` : ""));
  if (d.is_today) todayDay = null;
  todayRep = d;
  const dayName = new Date(d.day + "T12:00:00Z").toLocaleDateString("en-US", {timeZone: "UTC", weekday: "long", month: "short", day: "numeric"});
  $("#todayTitle").textContent = d.is_today ? "Today" : dayName;
  $("#todaySub").textContent = (d.is_today ? dayName + ", so far. " : "") + "Every paper book's results, New York time" + (COIN !== "ALL" ? `, ${COIN} only` : "") +
    (d.is_today ? `. Updates every 15 seconds; last ${tET(d.generated, {hour: "numeric", minute: "2-digit", second: "2-digit"})}.` : ".");
  $$("#todayNav button").forEach(b => b.classList.toggle("on", b.dataset.d === "today" && d.is_today));
  $("#todayNav button[data-d=next]").disabled = d.is_today;
  const B = Object.fromEntries(d.books.map(b => [b.key, b]));
  const f = B.forward || {}, p = B.paper || {};
  const bots = d.books.filter(b => !["forward", "paper"].includes(b.key) && b.settled);
  const allSettled = d.books.reduce((a, b) => a + b.taped, 0), allReal = d.books.reduce((a, b) => a + b.real, 0);
  const line = b => b.settled ? `${b.settled} settled, won ${pct(b.win_rate, 0)} (needed ${pct(b.needed, 0)})` : (b.bets ? `${b.bets} open` : "No bets");
  const g = d.gate || {}, gl = {pass: ["pos", "Pass"], fail: ["neg", "Fail"], inconclusive: ["", "Inconclusive"], collecting: ["", "Collecting"]}[g.verdict] || ["", g.verdict || "—"];
  $("#todayStats").innerHTML =
    statBox("Forward test", money(f.pnl ?? 0), line(f) + (f.real ? `; ${money(f.real_pnl)} on bets that really traded` : ""), cls(f.pnl)) +
    statBox("Bunji's paper bets", money(p.pnl ?? 0), line(p), cls(p.pnl)) +
    statBox("Bot books", bots.length ? `${bots.filter(b => b.pnl > 0).length} of ${bots.length} up` : "—",
            bots.length ? bots.map(b => `${esc(b.name.replace("Book: ", ""))} ${money(b.pnl)}`).join(" · ") : "No bot book has bet") +
    statBox("Traded at our price", allSettled ? pct(allReal / allSettled, 0) : "—", `${allReal} of ${allSettled} settled bets, checked on Kalshi's trade tape`,
            allSettled ? (allReal / allSettled >= 0.8 ? "pos" : allReal / allSettled < 0.65 ? "neg" : "") : "") +
    statBox("Open bets now", String(d.open.length), d.open.length ? [...new Set(d.open.map(o => o.name.replace("Book: ", "")))].join(", ") : (d.is_today ? "None right now" : "")) +
    statBox("Real-money check", gl[1], esc((g.why || "").slice(0, 90)), gl[0]);
  // profit through the day
  const ds = Object.keys(TODAY_COLORS).filter(k => (d.curves[k] || []).length).map(k => {
    const pts = d.curves[k].map(([t, v]) => ({x: t * 1000, y: v}));
    return {label: (B[k] || {}).name.replace("Book: ", ""), data: [{x: d.from * 1000, y: 0}, ...pts], borderColor: TODAY_COLORS[k],
            backgroundColor: TODAY_COLORS[k], borderWidth: k === "forward" ? 2.5 : 2, pointRadius: 0, pointHitRadius: 8, stepped: true};
  });
  const xMax = d.is_today ? Date.now() : d.to * 1000;
  if (!todayChart) todayChart = new Chart($("#todayChart"), {type: "line", data: {datasets: []},
    options: {parsing: false, scales: {x: {type: "linear", ticks: {maxTicksLimit: 9, callback: v => tET(v / 1000, {hour: "numeric"})}},
      y: {ticks: {maxTicksLimit: 6, callback: v => money(v, false)}, grid: {color: c => c.tick.value === 0 ? "rgba(166,178,197,.55)" : "rgba(40,53,74,.7)"}}},
      interaction: {mode: "nearest", axis: "x", intersect: false},
      plugins: {legend: {display: true, position: "top", align: "start", labels: {usePointStyle: true, pointStyle: "line", boxWidth: 18, color: C.ink2}},
        tooltip: {callbacks: {title: i => tET(i[0].parsed.x / 1000), label: i => ` ${i.dataset.label}: ${money(i.parsed.y)}`}}}}});
  todayChart.options.scales.x.min = d.from * 1000; todayChart.options.scales.x.max = xMax;
  ds.forEach(x => { const last = x.data[x.data.length - 1]; if (last.x < xMax) x.data.push({x: xMax, y: last.y}); });
  todayChart.data.datasets = ds; todayChart.update();
  emptyState($("#todayChart"), !ds.length, "The lines start when the first bet of the day settles.");
  $("#todayChartNote").textContent = "Each line is a book's running profit, stepping when a window settles. Click a name in the legend to hide or show it. " +
    "Team (same bets as Bunji until its model earns its place) and the stopped volatility-fix book are in the table only.";
  // every book
  $("#todayBooks").innerHTML = `<thead><tr><th>Book</th><th class="r">Bets</th><th class="r">Open</th><th class="r">Won</th><th class="r">Win rate</th><th class="r">Needed</th><th class="r">Profit</th><th class="r">Edge per contract</th><th class="r">Traded at our price</th><th class="r">Profit, real fills only</th></tr></thead><tbody>` +
    (d.books.length ? d.books.map(b => `<tr><td>${TODAY_COLORS[b.key] ? `<span class="dot" style="display:inline-block;margin-right:7px;background:${TODAY_COLORS[b.key]}"></span>` : ""}<b>${esc(b.name)}</b><div class="faint" style="font-size:12px">${esc(b.what)}</div></td>
      <td class="r">${b.bets}</td><td class="r">${b.open || ""}</td><td class="r">${b.settled ? b.wins + " of " + b.settled : "—"}</td>
      <td class="r ${b.settled ? cls(b.win_rate - b.needed) : ""}">${b.settled ? pct(b.win_rate, 0) : "—"}</td><td class="r">${b.settled ? pct(b.needed, 0) : "—"}</td>
      <td class="r ${cls(b.pnl)}"><b>${b.settled ? money(b.pnl) : "—"}</b></td><td class="r ${cls(b.edge_c)}">${b.settled ? edgeC(b.edge_c) : "—"}</td>
      <td class="r">${b.taped ? `${b.real} of ${b.taped} (${pct(b.real_share, 0)})` : "—"}</td><td class="r ${cls(b.real_pnl)}">${b.real ? money(b.real_pnl) : "—"}</td></tr>`).join("")
      : `<tr><td colspan="10" class="empty">No paper bets ${d.is_today ? "yet today" : "on this day"}.</td></tr>`) + "</tbody>";
  $("#todayBooksNote").textContent = "Win rate is only good if it beats Needed: the average price paid plus Kalshi's fee. Traded at our price: Kalshi's trade tape shows someone really traded that side at our price or better within 10 seconds of the bet; the last column counts only those bets, which is what a real account could have got. A few bets in a day prove nothing either way.";
  // by coin
  const coinsList = ["BTC", "ETH", "SOL", "XRP", "DOGE"];
  const withCoins = d.books.filter(b => d.by_coin[b.key] && Object.keys(d.by_coin[b.key]).length);
  $("#todayCoins").innerHTML = withCoins.length ? `<thead><tr><th>Book</th>${coinsList.map(c => `<th class="r">${c}</th>`).join("")}</tr></thead><tbody>` +
    withCoins.map(b => `<tr><td>${esc(b.name.replace("Book: ", ""))}</td>${coinsList.map(c => { const v = d.by_coin[b.key][c]; return `<td class="r ${cls(v)}">${v == null ? "—" : money(v)}</td>`; }).join("")}</tr>`).join("") + "</tbody>"
    : `<tbody><tr><td class="empty">Nothing settled yet.</td></tr></tbody>`;
  // open bets
  $("#todayOpen").innerHTML = d.open.length ? `<thead><tr><th>Placed</th><th>Book</th><th>Coin</th><th>Bet</th><th class="r">Paid</th><th class="r">Contracts</th><th class="r">Kalshi now</th><th class="r">Left</th></tr></thead><tbody>` +
    d.open.map(o => `<tr><td>${tET(o.ts)}</td><td>${esc(o.name.replace("Book: ", ""))}</td><td>${o.coin}</td><td>${side(o.side)}</td><td class="r">${cents(o.price)}</td><td class="r">${o.contracts}</td>
      <td class="r ${o.now != null ? cls(o.now - o.price) : ""}">${o.now != null ? cents(o.now) : "—"}</td><td class="r">${o.secs_left != null ? mmss(o.secs_left) : "—"}</td></tr>`).join("") + "</tbody>"
    : `<tbody><tr><td class="empty">${d.is_today ? "No open bets right now." : "None."}</td></tr></tbody>`;
  // every settled bet
  $("#todayBets").innerHTML = d.bets.length ? `<thead><tr><th>Placed</th><th>Book</th><th>Coin</th><th>Bet</th><th class="r">Paid</th><th class="r">Contracts</th><th>Result</th><th class="r">Profit</th><th>Traded at our price?</th></tr></thead><tbody>` +
    d.bets.map(e => { const [c2, t2] = TAPE_CHIP[e.tape] || ["neutral", e.tape || "—"];
      return `<tr><td>${tET(e.ts)}</td><td>${esc(e.name.replace("Book: ", ""))}</td><td>${e.coin}</td><td>${side(e.side)}</td><td class="r">${cents(e.price)}</td><td class="r">${e.contracts}</td>
      <td>${e.pnl > 0 ? '<span class="chip up">Won</span>' : '<span class="chip down">Lost</span>'}</td><td class="r ${cls(e.pnl)}">${money(e.pnl)}</td><td><span class="chip ${c2}">${t2}</span></td></tr>`; }).join("") + "</tbody>"
    : `<tbody><tr><td class="empty">No settled bets ${d.is_today ? "yet today" : "on this day"}.</td></tr></tbody>`;
  $("#todayBetsNote").textContent = d.bets_total > d.bets.length ? `Showing the newest ${d.bets.length} of ${d.bets_total}; the spreadsheet has them all.` : "";
}
pages.today = {enter() { loadToday().catch(e => toast("Today page: " + e.message)); clearInterval(todayTimer);
  todayTimer = setInterval(() => { if (!todayDay) loadToday().catch(() => {}); }, 15000); }, leave() { clearInterval(todayTimer); }};
$("#todayCsv").onclick = async () => {
  try { const r = await api("/api/today/export", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({day: todayDay, coin: COIN})});
    toast(`Saved ${r.rows} bets to Bunji › Exports › ${r.name}`); }
  catch (e) { toast("Save failed: " + e.message); }
};

/* ---------- TEAM ---------- */
let teamTimer;
const BOT_STATUS = {on: ["ok", "On duty"], alert: ["bad", "Holding back"], recording: ["rec", "Recording"], waiting: ["warn", "Connecting"]};
const bp = v => v == null ? "—" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(1);
const pxAuto = v => v == null ? "—" : fmtPx(v, v >= 100 ? 2 : v >= 1 ? 4 : 5);
function ago(s) { s = Math.round(s); return s < 60 ? s + "s" : s < 3600 ? Math.floor(s / 60) + "m" : Math.floor(s / 3600) + "h " + Math.floor(s % 3600 / 60) + "m"; }
function until(s) {
  if (s <= 0) return "now";
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return "in " + (d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`);
}
function botCard(b) {
  const [dot, label] = BOT_STATUS[b.status] || [null, "Phase " + b.phase];
  const cls = b.id === "leader" ? "lead" : b.status === "planned" ? "planned" : b.status === "alert" ? "alert" : "";
  return `<div class="bot ${cls}"><div class="bh"><b>${esc(b.name)}</b><span class="st">${dot ? `<span class="dot ${dot}"></span>` : ""}${label}</span></div>
    <div class="job">${esc(b.job)}</div><div class="line ${b.status === "planned" ? "faint" : ""}">${esc(b.line)}</div></div>`;
}
async function loadTeam() {
  const d = await api("/api/team"), now = Date.now() / 1000;
  const by = k => d.bots.filter(b => b.kind === k).map(botCard).join("");
  $("#roster").innerHTML = by("Leader") + `<h3>Specialists</h3><div class="grp">${by("Specialist")}</div><h3>Support bots</h3><div class="grp">${by("Support")}</div>`;

  const ST = {ok: ["ok", "Healthy"], warn: ["warn", "Minor issue"], stale: ["bad", "Held back"]};
  $("#wdTable").innerHTML = `<thead><tr><th>Coin</th><th>Status</th><th class="r">Index age</th><th class="r">Feed delay</th><th class="r">Errors (10 min)</th><th class="r">Held back today</th></tr></thead><tbody>` +
    Object.entries(d.watchdog.coins).map(([c, x]) => {
      const [dot, lab] = ST[x.status] || ["", x.status], i = x.info || {};
      return `<tr><td><b>${c}</b></td><td><span style="white-space:nowrap"><span class="dot ${dot}" style="display:inline-block;margin-right:7px"></span>${lab}</span>
          <span class="sub2">${x.reasons.length ? esc(x.reasons.join("; ")) : "All inputs fresh"}</span></td>
        <td class="r">${i.index_age == null ? "—" : i.index_age.toFixed(1) + "s"}</td>
        <td class="r">${i.delay == null ? "—" : (i.delay >= 0 ? "+" : "−") + Math.abs(i.delay).toFixed(2) + "s"}</td>
        <td class="r">${i.errors_10m ?? 0}</td><td class="r">${x.held_today ? ago(x.held_today) : "—"}</td></tr>`;
    }).join("") + "</tbody>";
  const ch = d.watchdog.changes;
  $("#wdChanges").textContent = ch.length ? "Recent: " + ch.slice(0, 4).map(x => `${tET(x.ts)} ${x.text}`).join("; ") : "No data problems since Bunji started.";

  const P = d.price, SRC = [["kf", "Kraken perp"], ["cf", "Coinbase future"], ["cs", "Coinbase spot"]];
  $("#futTable").innerHTML = `<thead><tr><th>Coin</th><th class="r">CF index</th>${SRC.map(([, n]) => `<th class="r">${n}</th>`).join("")}</tr></thead><tbody>` +
    Object.entries(P.coins).map(([c, r]) => `<tr><td><b>${c}</b></td><td class="r">${pxAuto(r.index)}</td>` + SRC.map(([k]) => {
      const s = r.sources[k];
      return s ? `<td class="r">${bp(s.basis_bp)} bp<span class="sub2">30 s: ${bp(s.lead30_bp)} bp</span></td>` : '<td class="r faint">—</td>';
    }).join("") + "</tr>").join("") + "</tbody>";
  const down = Object.values(P.sources).filter(s => !s.up).map(s => s.name + (s.error ? ` (${s.error})` : " (connecting)"));
  $("#futNote").textContent = "Top: gap to the CF index. Below: how much further it moved than the index in the last 30 seconds. " +
    `${(d.store.fut_rows || 0).toLocaleString()} prices saved since Bunji started (${d.store.mb} MB). Not used in any bet until the lead test passes.` +
    (down.length ? " Not live: " + down.join(", ") + "." : "");

  renderBoard(d.board || {});
  renderGate(d.gate);
  renderRisk(d.risk || {});
  renderVolfix(d.volfix, (d.board || {}).bots || {});
  renderLag(d.lag);
  renderData(d.data, d.replay);
  renderFills(d.fills);
  renderOnline((d.board || {}).online);
  renderNdx(d.ndx);
  renderUptime(d.uptime || {});
  renderTeamLearn(d.team_learn || {});
  renderAudits(d.audits || {});
  renderLosses(d.losses);
  renderEventTest(d.event_test);

  const N = d.news;
  $("#evList").innerHTML = N.upcoming.length ? N.upcoming.map(e => `<div class="feed-row ${e.ts - now < 6 * 3600 ? "soon" : ""}">
      <span class="when">${dET(e.ts)}, ${tET(e.ts)}</span><span class="what"><b>${esc(e.name)}</b><span class="faint">${until(e.ts - now)}</span></span></div>`).join("")
    : '<div class="faint">Nothing scheduled.</div>';
  $("#calSrc").textContent = "A window counts as near an event from 5 minutes before a release to 15 minutes after (an hour after a Fed decision). Dates: " + N.calendar_source + ".";
  $("#noticeList").innerHTML = N.notices.map(x => `<div class="notice"><b>${esc(x.source)}</b>: ${esc(x.name)} <span class="faint">(${esc(x.status || "open")})</span></div>`).join("");
  $("#headList").innerHTML = N.headlines.length ? N.headlines.map(h => {
    const t = h.published || h.seen;
    const chips = (h.coins || "").split(",").filter(Boolean).map(c => `<span class="chip neutral">${c === "MACRO" ? "Macro" : c}</span>`).join("");
    return `<div class="feed-row"><span class="when">${now - t > 86400 ? dET(t) + " " : ""}${tET(t)}<span class="src" style="display:block">${esc(h.source)}</span></span><span class="what">${esc(h.title)} ${chips}</span></div>`;
  }).join("") : '<div class="faint">Waiting for the first headlines.</div>';
  const bad = Object.entries(N.feeds).filter(([, v]) => v.ok === false).map(([k, v]) => `${k} (${v.error || "no reply"})`);
  $("#feedNote").textContent = `${N.headlines_24h} headlines in the last 24 hours from ${N.feeds_ok} of ${N.feeds_total} news feeds.` + (bad.length ? " Not reachable: " + bad.join(", ") + "." : "");
}
const BOT_NAMES = {market: "Kalshi's price", bunji: "Bunji (price and volatility)", anchored: "Bunji, shrunk toward Kalshi", volfix: "Volatility fix", chartvol: "Chart volatility (recording)", online: "Online learner (from Dec 8)", futures: "Futures lead", regime: "Regime", news: "News and events", team: "Team (leader's combined call)"};
const skillTxt = v => v == null ? "—" : `<span class="${cls(v)}">${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(1)}</span>`;
function labelSkill(m) { return m ? Object.entries(m).map(([k, x]) => `${esc(k)} ${skillTxt(x.skill)} (${x.n.toLocaleString()})`).join("; ") : ""; }
function renderBoard(B) {
  const bots = B.bots || {};
  const order = ["market", "bunji", "anchored", "volfix", "chartvol", "online", "team", "futures", "regime", "news"];
  $("#ansTable").innerHTML = `<thead><tr><th>Bot</th><th class="r">Answers graded</th><th class="r">Skill vs Kalshi</th><th class="r">Right at minute 5</th><th>What its answers show so far</th></tr></thead><tbody>` +
    order.map(k => {
      const x = bots[k] || {};
      let note = "";
      if (k === "market") note = "The baseline every bot has to beat";
      if (k === "futures") note = x.signal_corr != null ? `Lead vs what Kalshi missed: correlation ${x.signal_corr.toFixed(3)} (${(x.signals || 0).toLocaleString()} readings)` : `${(x.signals || 0).toLocaleString()} readings; needs 30 graded`;
      if (k === "regime") note = "Bunji's skill by regime: " + (labelSkill(x.bunji_skill_by_label) || "waiting") + (x.bunji_skill_by_trust ? ". By trust: " + labelSkill(x.bunji_skill_by_trust) : "");
      if (k === "news") note = "Bunji's skill: " + (labelSkill(x.bunji_skill_by_flag) || "waiting");
      if (k === "team") note = "Uses Bunji's probability until the team model earns its place";
      if (k === "online") { const o = B.online || {}; note = o.updates ? `Kalshi's price plus learned weights on each bot's disagreement; learned from ${o.updates.toLocaleString()} settled windows (its own running score: ${o.skill != null ? (o.skill > 0 ? "+" : "") + o.skill.toFixed(2) : "—"}). Weights below` : "Kalshi's price plus learned weights on each bot's disagreement; learns after each window settles"; }
      if (k === "anchored") note = "Keeps only the share of Bunji's disagreement with Kalshi that came true in history (fitted Dec 7); used by the late book";
      if (k === "chartvol") note = x.fix_saves != null ? `Reads the chart for size, not direction (Dec 7 research). Plain math ${x.plain_skill.toFixed(1)}; the chart reading adds ${x.fix_saves > 0 ? "+" : ""}${x.fix_saves.toFixed(1)} (t = ${x.fix_t != null ? x.fix_t.toFixed(1) : "—"}, ${x.fix_windows} windows). No paper book` : "Reads the chart for size, not direction (Dec 7 research); graded a minute after each window settles. No paper book";
      if (k === "volfix") note = x.fix_saves != null ? `Plain volatility math scores ${x.plain_skill.toFixed(1)}; the fix adds ${x.fix_saves > 0 ? "+" : ""}${x.fix_saves.toFixed(1)} (t = ${x.fix_t != null ? x.fix_t.toFixed(1) : "—"}, ${x.fix_windows} windows)` : "Started Dec 7; graded a minute after each window settles";
      return `<tr><td><b>${BOT_NAMES[k]}</b></td><td class="r">${x.answers != null ? x.answers.toLocaleString() : "—"}</td>
        <td class="r">${k === "market" ? "0.0" : skillTxt(x.skill)}</td><td class="r">${x.accuracy5 != null ? pct(x.accuracy5) : "—"}</td><td class="muted">${note}</td></tr>`;
    }).join("") + "</tbody>";
  const books = B.books || {}, BN = {bunji: "Bunji", futures: "Futures lead", regime: "Regime (Bunji when trusted)", team: "Team",
    volfix: "Volatility fix (stopped Dec 8)", online: "Online learner (from Dec 8)", online_late: "Online learner, late rule (from Dec 8)", capped: "Bunji, skipping 10+ point gaps (shadow, from Dec 7)",
    late: "Late, shrunk toward Kalshi (shadow, from Dec 7)"};
  $("#bookTable").innerHTML = `<thead><tr><th>Book</th><th class="r">Bets</th><th class="r">Settled</th><th class="r">Win rate</th><th class="r">Needed</th><th class="r">Edge per contract</th><th class="r">95% range</th><th class="r">Profit</th></tr></thead><tbody>` +
    Object.entries(BN).map(([k, n]) => { const x = books[k] || {};
      return `<tr><td><b>${n}</b></td><td class="r">${x.bets ?? 0}</td><td class="r">${x.settled ?? 0}</td><td class="r">${x.settled ? pct(x.wins / x.settled) : "—"}</td>
        <td class="r">${x.needed != null ? pct(x.needed) : "—"}</td><td class="r ${cls(x.edge_c)}">${edgeC(x.edge_c)}</td><td class="r faint">${x.edge_lo != null ? edgeC(x.edge_lo) + " to " + edgeC(x.edge_hi) : "—"}</td>
        <td class="r ${cls(x.pnl)}">${x.settled ? money(x.pnl) : "—"}</td></tr>`; }).join("") + "</tbody>";
  const r = B.rule || {};
  $("#boardNote").textContent = B.generated ? `Skill: log-loss saved against Kalshi's price per answer, ×1,000; above 0 beats Kalshi. Every book bets $10 with the same rule: ${Math.round((r.min_edge || 0) * 100)}+ points of edge after fees, minutes ${(r.minutes || [])[0]}–${(r.minutes || [])[1]}, prices ${Math.round(((r.band || [])[0] || 0) * 100)}–${Math.round(((r.band || [])[1] || 0) * 100)}¢, one bet per window, with the watchdog and news vetoes, decided once a minute. The late book differs: minutes 10–14, 2+ points, 10–90¢, on Bunji's probability shrunk toward Kalshi's. ${(B.graded_minutes || 0).toLocaleString()} window-minutes graded; ${B.open_windows || 0} windows waiting for results. Updated ${tET(B.generated)}.`
    : "The first answers are graded a minute after each window settles.";
}
function renderVolfix(V, bots) {
  const C = (V && V.coins) || {}, b = bots.volfix || {}, s = (V && V.settings) || {};
  const rows = Object.entries(C);
  $("#vfTable").innerHTML = rows.length ? `<thead><tr><th>Coin</th><th class="r">Windows measured</th><th class="r">Real moves ÷ Bunji's reading</th><th class="r">Scale used</th></tr></thead><tbody>` +
    rows.map(([c, x]) => `<tr><td><b>${c}</b></td><td class="r">${(x.windows || 0).toLocaleString()}</td><td class="r">${x.ratio != null ? x.ratio.toFixed(2) : "—"}</td><td class="r">×${(x.scale || 1).toFixed(2)}</td></tr>`).join("") + "</tbody>" : "";
  $("#vfNote").textContent = (V && V.generated ? `Measured ${tET(V.generated)} on up to ${s.windows} of the newest settled windows per coin (minutes 2, 5, 8 and 11). 1.00 means Bunji's volatility reading was right; 1.20 means prices moved 20% more. The scale is pulled toward 1 while windows are few (as if ${s.prior} windows had said 1.00), stays at 1 below ${s.min_windows} windows, and is refitted every 30 minutes. While a scheduled release is still ahead it is raised by the news bot's measured multiplier. `
      : "Measures how far prices really moved after Bunji's volatility reading; the first reading comes a few minutes after Bunji starts. ")
    + (b.fix_saves != null ? `So far the fix adds ${b.fix_saves > 0 ? "+" : ""}${b.fix_saves.toFixed(1)} per 1,000 answers to the plain math (t = ${b.fix_t != null ? b.fix_t.toFixed(1) : "—"} over ${b.fix_windows} windows). ` : "")
    + "It bets only in its own paper book.";
}
const DATA_NAMES = {quotes: "Kalshi prices with Bunji's probability, every second", index_live: "Index, every second",
  spot: "Spot price, every second", fut_ticks: "Futures, every second", answers: "Every bot's answer, every minute",
  snaps: "Minute snapshots", results: "Window results", paper_trades: "Bunji's paper bets", forward_trades: "Forward-test bets",
  team_bets: "Bots' paper bets", team_reports: "Bot reports", brti_live: "BTC index (first recorder)"};
function renderData(D, R) {
  if (!D) { $("#dataBox").innerHTML = '<div class="faint">The data keeper runs every night after 3 AM.</div>'; $("#keepTable").innerHTML = ""; }
  else {
    const k = D.disk || {}, arch = D.archive || {}, mods = arch.models || {};
    const archMb = Object.entries(arch).filter(([n]) => n !== "models").reduce((a, [, x]) => a + (x.mb || 0), 0);
    const hist = Object.entries(D.history || {});
    $("#dataBox").innerHTML = `<dl class="facts">
      <dt>Disk space left</dt><dd class="${k.warn ? "neg" : ""}">${k.free_gb} GB of ${k.total_gb} GB${k.warn ? ": low. Recording stops if the disk fills; free up space on this Mac" : ""}</dd>
      <dt>Recorded in the last 24 hours</dt><dd>${D.last_day_recorded != null ? pct(D.last_day_recorded) + " of seconds" : "—"} <span class="faint">(the rest the Mac was asleep or off; per-second data can't be filled in later)</span></dd>
      <dt>Archive (older than ${D.keep_days} days, compressed)</dt><dd>${archMb.toFixed(1)} MB${Object.keys(arch).length > 1 ? "" : " (nothing old enough yet)"}</dd>
      <dt>Model versions kept</dt><dd>${(mods.files || 0).toLocaleString()} files in data/archive/models</dd>
      <dt>Downloaded history</dt><dd>${hist.length ? hist.map(([c, x]) => `${c} ${x.windows.toLocaleString()}`).join(" · ") + ` windows, to ${dET(Math.max(...hist.map(([, x]) => x.to)))}` : "—"}</dd>
      <dt>Kalshi public trades</dt><dd>${D.kalshi_trades ? (D.kalshi_trades.rows || 0).toLocaleString() + " rows" : "—"}</dd></dl>`;
    $("#keepTable").innerHTML = `<thead><tr><th>Recording</th><th class="r">Rows kept live</th><th>From</th><th>To</th></tr></thead><tbody>` +
      Object.entries(D.live || {}).filter(([, x]) => x && x.rows).map(([n, x]) => `<tr><td>${esc(DATA_NAMES[n] || n)}</td><td class="r">${x.rows.toLocaleString()}</td>
        <td class="faint">${dET(x.from)}</td><td class="faint">${dET(x.to)}</td></tr>`).join("") + "</tbody>";
  }
  const BK = {bunji: "Bunji (general rule)", capped: "Bunji, skipping 10+ point gaps", late: "Late, shrunk toward Kalshi"};
  if (!R || !R.books) { $("#replayTable").innerHTML = ""; }
  else $("#replayTable").innerHTML = `<thead><tr><th>Book</th><th class="r">Bets</th><th class="r">Win rate</th><th class="r">Needed</th><th class="r">Edge per contract</th><th class="r">95% range</th><th class="r">Profit</th></tr></thead><tbody>` +
    Object.entries(R.books).map(([k, x]) => `<tr><td><b>${BK[k] || k}</b></td><td class="r">${x.bets || 0}</td><td class="r">${x.bets ? pct(x.win_rate) : "—"}</td>
      <td class="r">${x.bets ? pct(x.needed) : "—"}</td><td class="r ${cls(x.edge_c)}">${x.bets ? edgeC(x.edge_c) : "—"}</td>
      <td class="r faint">${x.edge_lo != null ? edgeC(x.edge_lo) + " to " + edgeC(x.edge_hi) : "—"}</td><td class="r ${cls(x.pnl)}">${x.bets ? money(x.pnl) : "—"}</td></tr>`).join("") + "</tbody>";
  $("#dataNote").textContent = "Nothing Bunji records is deleted: per-second data older than three weeks moves into compressed daily files in data/archive, and every model version is kept, so models can be retested and retrained on everything collected. " +
    (R && R.generated ? `Replay ${dET(R.generated)}: the newest ${R.days} days of downloaded history (${(R.coin_windows || {}).test || 0} coin-windows), with the champion models refitted only on earlier data and one look per minute. The late book's weights are refitted on all of it afterwards; older weights are kept.` : "The replay runs once a week.");
}
const FILL_NAMES = {paper: "Bunji's paper bets", forward: "Forward test", "team:bunji": "Book: Bunji", "team:team": "Book: Team",
  "team:regime": "Book: Regime", "team:volfix": "Book: Volatility fix (stopped)", "team:capped": "Book: Bunji, capped", "team:late": "Book: Late",
  "team:online": "Book: Online learner", "team:online_late": "Book: Online learner, late", "team:futures": "Book: Futures lead"};
function renderFills(F) {
  if (!F || !F.books) { $("#fillTable").innerHTML = ""; $("#fillNote").textContent = "Runs every 6 hours on every settled paper bet."; return; }
  const ec = x => x && x.bets ? `<span class="${cls(x.edge_c)}">${edgeC(x.edge_c)}</span>` : "—";
  const mo = x => x && x.bets ? `<span class="${cls(x.pnl)}">${money(x.pnl)}</span>` : "—";
  $("#fillTable").innerHTML = `<thead><tr><th>Book</th><th class="r">Bets checked</th><th class="r">Traded at our price</th><th class="r">Within 1¢</th><th class="r">Profit, all bets</th><th class="r">Edge, all</th><th class="r">Profit, confirmed only</th><th class="r">Edge, confirmed only</th><th class="r">Edge, not confirmed</th></tr></thead><tbody>` +
    Object.entries(F.books).map(([k, x]) => `<tr><td><b>${esc(FILL_NAMES[k] || k)}</b></td><td class="r">${(x.all || {}).bets || 0}</td>
      <td class="r">${x.confirmed_share != null ? pct(x.confirmed_share) : "—"}</td><td class="r">${x.near_share != null ? pct(x.near_share) : "—"}</td>
      <td class="r">${mo(x.all)}</td><td class="r">${ec(x.all)}</td><td class="r">${mo(x.confirmed_only)}</td><td class="r">${ec(x.confirmed_only)}</td><td class="r faint">${ec(x.unconfirmed)}</td></tr>`).join("") + "</tbody>";
  $("#fillNote").textContent = `For each settled paper bet, Kalshi's trade tape is checked for ${F.look_seconds} seconds from the bet: did anyone actually trade that side at our price or better? A paper "fill" at a price that never traded may be a quote that flickered and would not have filled a real order, so the confirmed-only column is the honest number. The check is strict (a second with a dearer trade can hide one at our price). Bunji's own paper bets decide once a minute from Dec 8 (they looked every second before). Checked ${dET(F.generated)}, ${tET(F.generated)}.`;
}
const ONLINE_NAMES = {bunji: "Bunji", math: "Plain volatility math", chartvol: "Chart volatility", volfix: "Volatility fix", anchored: "Bunji, shrunk", futures: "Futures lead"};
function renderOnline(O) {
  if (!O) { $("#onlineTable").innerHTML = ""; $("#onlineNote").textContent = "Starts with the first scoreboard update."; return; }
  $("#onlineTable").innerHTML = `<thead><tr><th>Bot</th><th class="r">Weight</th><th>Meaning</th></tr></thead><tbody>` +
    Object.entries(O.weights || {}).map(([k, w]) => `<tr><td><b>${esc(ONLINE_NAMES[k] || k)}</b></td><td class="r">${w.toFixed(3)}</td>
      <td class="muted">${Math.abs(w) < 0.1 ? "about 0: no clear skill yet" : w > 0 ? `keeps ${Math.round(Math.min(w, 1) * 100)}% of its disagreement with Kalshi` : "leans against it"}</td></tr>`).join("") + "</tbody>";
  $("#onlineNote").textContent = `The online learner starts at Kalshi's price and adds each bot's disagreement with it, times a weight it learns after every settled window from the real result (log-loss, one step per window, pulled toward 0). Weight 0 means the bot is ignored; with no bot showing skill it is simply Kalshi's price and makes no bets. ${O.updates.toLocaleString()} windows learned; running score against Kalshi ${O.skill != null ? (O.skill > 0 ? "+" : "") + O.skill.toFixed(2) : "—"} per 1,000 answers (each window scored before it was learned from). On 35,230 past coin-windows (Aug–Dec) it scored +0.6 in Oct (where its step size was chosen), +0.06 in Nov and −0.25 on Dec 7: no lasting edge in its probabilities, so it stays near Kalshi's price and bets rarely.`;
}
function renderNdx(N) {
  if (!N || !N.series) { $("#ndxBox").innerHTML = '<div class="faint">Download not run yet.</div>'; $("#ndxNote").textContent = ""; return; }
  $("#ndxBox").innerHTML = `<dl class="facts">` + Object.entries(N.series).map(([s, x]) => `<dt>${esc(s)}</dt><dd>${(x.markets || 0).toLocaleString()} settled markets, ${(x.with_prices || 0).toLocaleString()} with minute prices</dd>`).join("") +
    `<dt>Nasdaq-100 index bars</dt><dd>${esc(JSON.stringify(N.ndx_bars || {}))}</dd></dl>`;
  $("#ndxNote").textContent = (N.result ? N.result + " " : "") + `Kalshi's Nasdaq-100 markets, downloaded ${dET(N.generated)}: a market Bunji has never traded, used to check that the learning logic finds an edge only where one exists.`;
}
function renderLag(L) {
  if (!L) { $("#lagTable").innerHTML = ""; $("#lagNote").textContent = "Runs once a day on the last week of second-by-second prices."; return; }
  const sh = v => v == null ? "—" : pct(v);
  $("#lagTable").innerHTML = `<thead><tr><th>Coin</th><th class="r">Seconds used</th><th class="r">Before the index</th><th class="r">Same second</th><th class="r">Within 1 s</th><th class="r">Within 5 s</th><th class="r">90% by</th><th>Reading</th></tr></thead><tbody>` +
    Object.entries(L.coins || {}).map(([c, x]) => `<tr><td><b>${c}</b></td><td class="r">${(x.samples || 0).toLocaleString()}</td><td class="r">${sh(x.before)}</td><td class="r">${sh(x.same_second)}</td><td class="r">${sh(x.by_1s)}</td><td class="r">${sh(x.by_5s)}</td><td class="r">${x.t90 != null ? x.t90 + " s" : "—"}</td><td class="muted">${esc(x.verdict || "")}</td></tr>`).join("") + "</tbody>";
  $("#lagNote").textContent = `How much of Kalshi's response to a change in Bunji's fair value has arrived by each point, measured at the times Bunji receives each price, over the last ${L.days} days. Updated ${dET(L.generated)}, ${tET(L.generated)}. If nearly all of it arrives within a second, there is no lag for Bunji to use.`;
}
const GATE = {pass: ["ok", "Pass"], fail: ["bad", "Fail"], inconclusive: ["warn", "Inconclusive"], collecting: ["", "Collecting"]};
function renderGate(G) {
  if (!G) { $("#gateBox").innerHTML = '<div class="faint">Checked every 30 minutes.</div>'; $("#gateTable").innerHTML = ""; $("#gateNote").textContent = ""; return; }
  const a = G.all || {}, [dot, lab] = GATE[a.verdict] || ["", a.verdict];
  $("#gateBox").innerHTML = `<div style="margin-bottom:10px"><span class="dot ${dot}" style="display:inline-block;margin-right:8px"></span><b>${lab}</b> <span class="muted">${esc(a.why || "")}</span></div>`;
  const row = (name, x) => { const e = x.edge || {}, k = x.skill || {}, [d2, l2] = GATE[x.verdict] || ["", x.verdict];
    return `<tr><td><b>${name}</b></td><td class="r">${e.bets || 0}</td><td class="r ${cls(e.edge_c)}">${edgeC(e.edge_c)}</td>
      <td class="r faint">${e.edge_lo != null ? edgeC(e.edge_lo) + " to " + edgeC(e.edge_hi) : "—"}</td>
      <td class="r">${k.t != null ? "t = " + k.t.toFixed(1) : "—"}</td><td>${x.audit ? esc((AUD[x.audit] || ["", x.audit])[1]) : "—"}</td>
      <td style="white-space:nowrap"><span class="dot ${d2}" style="display:inline-block;margin-right:7px"></span>${l2}</td></tr>`; };
  $("#gateTable").innerHTML = `<thead><tr><th>Coin</th><th class="r">Judged bets</th><th class="r">Edge per contract</th><th class="r">95% range</th><th class="r">Beats Kalshi</th><th>Auditor</th><th>Verdict</th></tr></thead><tbody>` +
    row("All coins", a) + Object.entries(G.coins || {}).map(([c, x]) => row(c, x)).join("") + "</tbody>";
  $("#gateNote").textContent = `Judged: forward-test bets from ${dET(G.start)} onward; the decision is read from ${dET(G.decide_from)}. Pass needs the whole edge range above zero, Bunji beating Kalshi's price with t ≥ 3, and the auditor not rejecting the coin. Fail: the edge range sits below 1¢. Anything else: inconclusive, keep paper trading. ` +
    (a.detectable_c != null ? `With the bets so far, only an edge of about ${a.detectable_c.toFixed(1)}¢ per contract or more could pass. ` : "") + "Real money for a coin also needs its gate to read Pass.";
}
function renderRisk(R) {
  const c = R.corr || {};
  $("#riskBox").innerHTML = `<dl class="facts"><dt>Same-direction limit</dt><dd>${R.cap ? `At most ${R.cap} Up (or Down) bets per window across all coins` : "Off"}</dd>
    <dt>Held back today</dt><dd>${R.held_today || 0}</dd>
    <dt>How much the coins move together</dt><dd>${c.rho != null ? `Correlation ${c.rho.toFixed(2)} over ${c.windows} windows: five bets in one window count as about ${c.effective.toFixed(1)}` : `Measuring (${c.windows || 0} windows so far)`}</dd>
    <dt>Real-money losing streak</dt><dd>${R.streak_halt ? `Pauses for the day after ${R.streak_halt} losses in a row` : "Off"}</dd>
    <dt>Settings stamp</dt><dd>${esc(R.stamp || "—")}</dd></dl>
    <div class="team-note">The limit applies to Bunji's own bets and to real money. The forward test and the bots' books are left as written, so they still measure the rules themselves. Every bet records the settings stamp it ran under.</div>`;
}
function renderUptime(U) {
  const p = U.power || {}, share = v => v == null ? "—" : pct(v, 1);
  $("#upBox").innerHTML = `<div class="odds"><div><div class="l">Running, last 24 hours</div><div class="v">${share(U.day)}</div></div><div><div class="l">Running, last 7 days</div><div class="v">${share(U.week)}</div></div></div>
    <dl class="facts" style="margin-top:12px"><dt>Running since</dt><dd>${U.running_since ? dET(U.running_since) + ", " + tET(U.running_since) : "—"}</dd>
    <dt>Power</dt><dd>${p.source ? (p.source === "charger" ? "On the charger" : `On battery${p.battery != null ? " (" + p.battery + "%)" : ""}`) : "Checking"}</dd>
    ${p.laptop ? `<dt>Lid</dt><dd>${p.lid_closed == null ? "—" : p.lid_closed ? "Closed" : "Open"}</dd>` : ""}
    <dt>Mac sleep timer</dt><dd>${p.sleep_minutes == null ? "—" : p.sleep_minutes === 0 ? "Never" : p.sleep_minutes + " min (Bunji keeps it awake while it runs)"}</dd>
    ${p.autorestart == null ? "" : `<dt>Restart after power loss</dt><dd>${p.autorestart ? "On" : "Off"}</dd>`}</dl>`;
  const g = U.gaps || [];
  $("#upGaps").innerHTML = g.length ? `<h2 style="font-size:13.5px;margin:14px 0 6px">Recent gaps</h2>` + g.map(x => `<div class="feed-row"><span class="when">${dET(x.from)} ${tET(x.from)}</span><span class="what"><b>${ago(x.seconds)}</b><span class="muted">${esc(x.why)}</span></span></div>`).join("") : "";
  const tips = [];
  if (p.source === "battery") tips.push("plug the Mac in (on battery it stops when the battery runs out)");
  if (p.laptop) tips.push("keep the lid open (closing it puts a laptop to sleep)");
  if (p.autorestart === false) tips.push("run Keep Bunji Running.command in the Bunji folder once, so the Mac restarts after a power cut");
  $("#upNote").textContent = (tips.length ? "To stay on around the clock: " + tips.join("; ") + ". " : "") +
    "Bunji restarts itself if it crashes and keeps the Mac from idling to sleep. For true 24/7, the long-term answer is an always-on computer.";
}
function renderTeamLearn(T) {
  if (!T.generated) { $("#tlBox").innerHTML = '<div class="faint">Runs every 2 hours.</div>'; $("#tlNote").textContent = ""; return; }
  const c = T.check || {}, names = {kalshi_price: "Kalshi's price", bunji_raw: "Bunji alone", bunji: "Kalshi + Bunji (refitted)", full: "Whole team", no_futures: "Team without futures", no_regime: "Team without regime", no_news: "Team without news", futures: "Kalshi + futures lead"};
  const bots = T.bots || {};
  $("#tlBox").innerHTML = `<div style="margin-bottom:10px">${esc(T.status || "")}</div>` +
    (Object.keys(c).length ? `<div class="table-wrap"><table><thead><tr><th>Model, on the newest windows</th><th class="r">Log-loss</th></tr></thead><tbody>${Object.entries(names).filter(([k]) => c[k] != null).map(([k, n]) => `<tr><td>${n}</td><td class="r">${c[k].toFixed(4)}</td></tr>`).join("")}</tbody></table></div>` : "") +
    (Object.keys(bots).length ? `<div style="margin-top:10px">${Object.entries(bots).map(([k, x]) => `<div class="feed-row"><span class="when"><b>${BOT_NAMES[k] || k}</b></span><span class="what">${esc(x.verdict)} <span class="faint">(saves ${x.saves} per 1,000)</span></span></div>`).join("")}</div>` : "");
  const bd = T.by_direction;
  if (bd && bd.groups) $("#tlBox").innerHTML += `<div style="margin-top:10px" class="muted">By the hour's market direction (log-loss, team vs Kalshi): ${Object.entries(bd.groups).map(([k, g]) =>
    `${esc(k)} ${g.team.toFixed(3)} vs ${g.kalshi.toFixed(3)} (${g.windows} windows)`).join("; ")}. Wins in ${bd.groups_won} of 3; t = ${bd.t ?? "—"}.</div>`;
  $("#tlNote").textContent = `${(T.windows || 0).toLocaleString()} graded windows (${(T.rows || 0).toLocaleString()} window-minutes). Fits on the oldest 70%, checks on the newest 30%; a model goes to work only if it beats both Kalshi's price and Bunji there. Lower log-loss is better. Team model: ${(T.team || {}).why || "—"}. Futures: ${(T.futures || {}).why || "—"}.`;
}
const AUD = {holding: ["ok", "Holding up"], unclear: ["warn", "Unclear"], not_shown: ["bad", "No edge shown"], check_data: ["bad", "Check the data"]};
function renderAudits(A) {
  const coins = Object.keys(A);
  if (!coins.length) { $("#audTable").innerHTML = ""; $("#audNote").textContent = "The auditor reports after each coin's next training run."; return; }
  $("#audTable").innerHTML = `<thead><tr><th>Coin</th><th>Learner says</th><th class="r">Shuffle test</th><th class="r">Overfitting risk</th><th class="r">Deflated Sharpe</th><th class="r">Forward test</th><th>Auditor's view</th></tr></thead><tbody>` +
    coins.map(c => {
      const a = A[c], sh = a.shuffle || {}, f = a.forward || {}, [dot, lab] = AUD[a.status] || ["", a.status];
      const claimed = a.claimed && a.claimed.bets ? `${a.claimed.bets} test bets, ${pct(a.claimed.roi, 1, true)}` : "";
      return `<tr><td><b>${c}</b></td><td>${esc(a.learner_verdict || "—")}<span class="sub2">${claimed}</span></td>
        <td class="r">${sh.p_value == null ? "—" : "p = " + sh.p_value.toFixed(2)}<span class="sub2">noise median ${money(sh.noise_median_pnl)}</span></td>
        <td class="r">${((a.overfit || {}).pbo || {}).pbo != null ? pct(a.overfit.pbo.pbo, 0) : "—"}<span class="sub2">needs under 5%</span></td>
        <td class="r">${((a.overfit || {}).dsr || {}).dsr != null ? a.overfit.dsr.dsr.toFixed(2) : "—"}<span class="sub2">${((a.overfit || {}).dsr || {}).trials ? a.overfit.dsr.trials.toLocaleString() + " rules tried" : "needs over 0.95"}</span></td>
        <td class="r">${f.bets ? `${f.bets} bets, ${pct(f.roi, 1, true)}` : "no bets yet"}<span class="sub2">${f.z_vs_backtest != null ? "vs backtest z " + f.z_vs_backtest.toFixed(1) : ""}</span></td>
        <td><span style="white-space:nowrap"><span class="dot ${dot}" style="display:inline-block;margin-right:7px"></span>${lab}</span><span class="sub2">${esc(a.line || "")}</span></td></tr>`;
    }).join("") + "</tbody>";
  const flags = coins.flatMap(c => (A[c].leaks || []).map(x => `${c} ${x}`));
  const fills = coins.map(c => A[c].fills || {}).reduce((s, x) => s + (x.price_mismatch || 0) + (x.fee_mismatch || 0), 0);
  $("#audNote").textContent = "Shuffle test: how often Bunji's disagreements with Kalshi, moved to random windows, did as well as the real result after the same rule search (under 0.05 is what a real edge looks like). " +
    "Overfitting risk: how often the rule that looked best in one half of the history ranked in the bottom half on the other half. Deflated Sharpe: the chance the chosen rule beats the best of that many tries on pure noise. " +
    (fills ? `${fills} paper bets paid a different price or fee than Kalshi showed. ` : "Paper bets all paid the price and fee Kalshi showed. ") +
    (flags.length ? "Look into: " + flags.join("; ") + "." : "No signs of future data leaking into the model.") + " The auditor can hold real money back for a coin; it never adds a bet.";
}
function renderLosses(L) {
  if (!L) { $("#lossSum").textContent = "Runs every 30 minutes."; $("#lossTable").innerHTML = ""; $("#lossLatest").innerHTML = ""; $("#lossNote").textContent = ""; return; }
  $("#lossSum").textContent = L.summary;
  const books = [["paper", "Paper"], ["forward", "Forward"], ["resting", "Resting"]];
  $("#lossTable").innerHTML = `<thead><tr><th>Cause</th>${books.map(([, n]) => `<th class="r">${n}</th>`).join("")}<th class="r">Lost</th></tr></thead><tbody>` +
    Object.values(L.causes).map(x => `<tr><td>${esc(x.text)}</td>${books.map(([k]) => `<td class="r">${x.by_book[k] ? x.by_book[k].n : "—"}</td>`).join("")}<td class="r neg">${money(-x.lost)}</td></tr>`).join("") + "</tbody>";
  $("#lossLatest").innerHTML = (L.latest || []).slice(0, 5).map(b => `<div class="feed-row"><span class="when">${dET(b.ts)} ${tET(b.ts)}<span class="src" style="display:block">${b.coin}, ${{paper: "paper", forward: "forward test", resting: "resting"}[b.book] || b.book}</span></span>
    <span class="what">${side(b.side)} <span class="muted">${esc(b.why)}</span></span></div>`).join("");
  $("#lossNote").textContent = (L.luck || []).join(". ") + (L.luck && L.luck.length ? "." : "");
}
function renderEventTest(E) {
  if (!E) { $("#evTest").innerHTML = '<div class="faint" style="font-size:12.5px">The history test runs once a day.</div>'; return; }
  $("#evTest").innerHTML = `<h2 style="font-size:13.5px;margin:4px 0 6px">Tested on history</h2>` + Object.entries(E.coins).map(([c, x]) => {
    const v = x.vol || {};
    return `<div class="feed-row"><span class="when"><b>${c}</b>${x.from ? `<span class="src" style="display:block">${dET(x.from)} – ${dET(x.to)}</span>` : ""}</span>
      <span class="what"><span>${esc(x.verdict || "")}</span>${v.windows ? `<span class="faint" style="font-size:12.5px">${v.windows} event windows; typically ${v.typical_ratio}× the usual move; ${x.event_bets || 0} bets in them (${money(x.event_pnl)})</span>` : ""}</span></div>`;
  }).join("");
}
pages.team = {
  enter() { loadTeam().catch(e => toast("Team page: " + e.message)); teamTimer = setInterval(() => loadTeam().catch(() => {}), 5000); },
  leave() { clearInterval(teamTimer); }
};

/* ---------- DATA ---------- */
let dataTimer;
async function loadData() {
  const d = await api("/api/data");
  $("#dlBox").innerHTML = d.downloads.length ? d.downloads.map(x => `<div class="pm"><div class="h"><span><span class="dot ${x.running ? "ok" : ""}" style="display:inline-block;margin-right:8px"></span>${esc(x.name)}</span><span class="faint">${x.running ? "running" : "idle since " + dET(x.updated) + " " + tET(x.updated)}</span></div>
      <div class="muted">${esc(x.step || "")}</div><div class="faint" style="font-size:12.5px">${esc(x.last || "")}</div></div>`).join("") : '<div class="faint">No downloads have run yet.</div>';
  $("#dataTable").innerHTML = `<thead><tr><th>Coin</th><th>Index</th><th class="r">Past windows</th><th class="r">With minute prices</th><th class="r">Index hours</th><th>From – to</th><th class="r">Trade-by-trade windows</th><th>Last training</th></tr></thead><tbody>` +
    d.coins.map(c => `<tr><td><b>${c.coin}</b>${c.tracked ? "" : ' <span class="faint">(not tracked)</span>'}</td><td class="faint">${esc(c.index)}</td>
      <td class="r">${c.markets != null ? c.markets.toLocaleString() : "—"}</td><td class="r">${c.priced != null ? c.priced.toLocaleString() : "—"}</td>
      <td class="r">${c.index_hours != null ? c.index_hours.toLocaleString() : "—"}</td><td>${c.first ? dET(c.first) + " – " + dET(c.last) : "—"}</td>
      <td class="r">${(c.trade_windows || 0).toLocaleString()}</td><td>${c.trained ? `${dET(c.trained)} ${tET(c.trained)} · ${(c.trained_windows || 0).toLocaleString()} windows<div class="faint" style="font-size:12px">${esc(c.verdict || "")}</div>` : '<span class="faint">Not yet</span>'}</td></tr>`).join("") + "</tbody>";
}
pages.data = {enter() { loadData(); dataTimer = setInterval(loadData, 15000); }, leave() { clearInterval(dataTimer); }};

pollState().then(show);
