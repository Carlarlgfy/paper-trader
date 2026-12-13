"use strict";
function fontSize(step) {
  let px = 15;
  try { px = +localStorage.getItem("fontPx") || 15; } catch (e) {}
  px = Math.max(13, Math.min(21, px + step));
  document.documentElement.style.setProperty("--fs", px + "px");
  try { localStorage.setItem("fontPx", px); } catch (e) {}
  if (window.S_ready && S?.experiment) drawEquity();
}
let S = null, ST = null, settingsLoaded = false, tab = "home", chartSym = null, wiz = null, pickerShown = false;
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const money = x => x == null ? "—" : (x < 0 ? "-$" : "$") + Math.abs(+x).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
const pct = (x, d = 2) => x == null ? "—" : (x >= 0 ? "+" : "") + (x * 100).toFixed(d) + "%";
const cls = x => x > 0 ? "up" : x < 0 ? "down" : "";
const when = ts => ts ? new Date(ts).toLocaleString([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}) : "—";
const dur = s => s == null ? "—" : s < 60 ? Math.max(1, Math.round(s)) + " s" : s < 3600 ? `${Math.floor(s / 60)} min${Math.round(s % 60) >= 10 ? " " + Math.round(s % 60) + " s" : ""}` : (s / 3600).toFixed(1) + " h";
const ago = ts => { if (!ts) return "—"; const m = (Date.now() - new Date(ts)) / 60000; return m < 1 ? "just now" : m < 60 ? Math.round(m) + " min ago" : m < 1440 ? Math.round(m / 60) + " h ago" : Math.round(m / 1440) + " d ago"; };
const COLORS = {bot: "#4ea8ff", spy_hold: "#f5c451", sma_rule: "#b392f0"};
const LABELS = {bot: "AI bot", spy_hold: "SPY buy-and-hold", sma_rule: "Simple rule (no AI)"};

async function api(path, opts = {}) {
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(j.detail || r.statusText);
  return j;
}
const post = (p, body) => api(p, {method: "POST", body: JSON.stringify(body || {})});

// ------------------------------------------------------------------ tabs, tooltips, modal
document.querySelectorAll("#tabs button").forEach(b => b.onclick = () => {
  tab = b.dataset.tab;
  document.querySelectorAll("#tabs button").forEach(x => x.classList.toggle("on", x === b));
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("hidden", v.dataset.view !== tab));
  try { localStorage.setItem("tab", tab); } catch (e) {}
  renderTab();
});
document.addEventListener("click", e => {
  const t = e.target.closest(".t");
  const tip = $("#tip");
  if (!t) { tip.classList.add("hidden"); return; }
  tip.innerHTML = t.dataset.tip; tip.classList.remove("hidden");
  const r = t.getBoundingClientRect();
  tip.style.left = Math.min(r.left, innerWidth - 340) + "px"; tip.style.top = (r.bottom + 6) + "px";
});
function openModal(html) { $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden"); }
function closeModal() { $("#modal").classList.add("hidden"); wiz = null; }
$("#modal").onclick = e => { if (e.target.id === "modal" && !wiz) closeModal(); };

// ------------------------------------------------------------------ polling
let refreshSeq = 0;
async function refresh() {
  const seq = ++refreshSeq;
  try {
    const s = await api("/api/status");
    if (seq !== refreshSeq) return;  // a newer refresh started; drop this stale response
    const first = !S;
    S = s; ST = S.state; render();
    if (first) renderTab();  // the tab opened at startup (link or last used) can load its data only now
    if (!S.experiment && !pickerShown && $("#modal").classList.contains("hidden")) { pickerShown = true; openPicker(); }
  } catch (e) { $("#statusText").textContent = "Offline: " + e.message; }
}
let uiVersion = null;
async function refreshState() {
  try {
    ST = await api("/api/state");
    // After an update the screen's files change: reload so an open window never shows an old version.
    if (uiVersion && ST.ui_version && ST.ui_version !== uiVersion && $("#modal").classList.contains("hidden")) { location.reload(); return; }
    uiVersion = uiVersion || ST.ui_version;
    renderStatus(); renderYourCall();
  } catch (e) {}
}

function renderStatus() {
  if (!ST) return;
  const pill = $("#statusPill"), m = ST.market;
  let text, k;
  if (ST.phase && ST.phase !== "idle") { text = (ST.detail || ST.phase) + (ST.cycle_eta ? ` · about ${dur(ST.cycle_eta.remaining_s)} left` : ""); k = "work"; }
  else if (!ST.enabled) { text = "Paused"; k = "paused"; }
  else if (!m.open && S?.experiment && (S.experiment.focus || "crypto") !== "stocks") { text = "Trading crypto 24/7 (stock market closed)"; k = "idle"; }
  else if (!m.open) { text = "Waiting for market open"; k = "closed"; }
  else { text = "Watching the market"; k = "idle"; }
  pill.className = "status " + k; $("#statusText").textContent = text;
  const b = $("#toggleBtn");
  b.textContent = ST.enabled ? "Pause" : "Start"; b.className = "big " + (ST.enabled ? "stop" : "go");
  b.disabled = !S || !S.experiment;
}

let shotDismissed = null;
try { shotDismissed = localStorage.getItem("shotDismissed"); } catch (e) {}
function renderShotBar() {
  const a = S?.screenshots, box = $("#shotBar");
  if (!box) return;
  const recent = a?.at && (Date.now() - new Date(a.at)) < 6 * 3600 * 1000;
  if (!a || a.state === "idle" || !recent || shotDismissed === a.at) { box.innerHTML = ""; return; }
  const close = `<button class="ghost small" onclick="shotDismissed='${esc(a.at)}';try{localStorage.setItem('shotDismissed','${esc(a.at)}')}catch(e){};renderShotBar()">✕</button>`;
  let body;
  if (a.state === "reading") {
    const p = a.progress || {};
    body = `<b>Reading your screenshots…</b> picture ${Math.min((p.done || 0) + 1, p.total || 1)} of ${p.total || a.files.length} · about ${dur(p.remaining_s)} left${p.waiting_for_models ? " (waiting for the trading cycle to free the AI)" : ""}`;
  } else if (a.state === "needs_review") {
    body = `<b>Your screenshots need a quick review</b> before a portfolio is built:<ul class="small">${a.problems.map(x => `<li>${esc(x)}</li>`).join("")}</ul>
      <button class="primary small" onclick="reviewScreens()">Review and fix</button>`;
  } else if (a.state === "done") {
    body = `<b>Portfolio built from your screenshots.</b> ${esc(a.message)}`;
  } else body = `<b>Screenshots:</b> ${esc(a.message)}`;
  box.innerHTML = `<div class="${a.state === "done" ? "good" : a.state === "reading" ? "card" : "warn"}" style="margin-bottom:12px"><div class="row between"><div>${body}</div>${a.state !== "reading" ? close : ""}</div></div>`;
}
async function reviewScreens() {
  const a = S.screenshots;
  closeModal();
  await openWizard(); wizSave(); wiz.step = 2; drawWizard();
  if (a?.result) applyImport(a.result, "wizard");
}
function render() {
  renderStatus();
  renderShotBar();
  $("#rulesVersion").textContent = "Rules: " + (S.rules_version || "");
  const has = !!S.experiment;
  $("#noExp").classList.toggle("hidden", has);
  document.querySelectorAll(".view").forEach(v => {
    const allowed = has || ["pro", "experiment", "crypto"].includes(v.dataset.view);  // market-wide views work without a portfolio
    v.classList.toggle("hidden", !(allowed && v.dataset.view === tab));
  });
  renderPro();
  if (!has) { renderExperiment(); return; }
  renderHome(); renderYourCall();
  if (tab === "trades") renderTrades();
  if (tab === "experiment") renderExperiment();
}
function renderTab() {
  if (!S) return; render();
  if (tab === "reports") loadReports();
  if (tab === "trades") { loadChart(); loadOrdersPanels(); }
  if (tab === "dailytrades") loadDailyTrades();
  if (tab === "toptrades") loadTop();
  if (tab === "holdtimes") loadHoldTimes();
  if (tab === "analysis") { loadAnalysis(); loadNotebook(); }
  if (tab === "crypto") { loadWrap(); loadCrypto(); }
  if (tab === "buzz") { loadDeep(); loadBuzz(); }
}

// ------------------------------------------------------------------ home
function renderHome() {
  const p = S.portfolio, t = S.today, g = S.goal;
  $("#kEquity").textContent = money(p.equity);
  $("#kToday").innerHTML = t.change == null ? "Cash " + money(p.cash) :
    `<span class="${cls(t.change)}">${money(t.change)} today</span> · cash ${money(p.cash)}`;
  const botRet = p.equity / S.experiment.starting_equity - 1;
  let bench = `<div><span style="color:${COLORS.bot}">AI bot</span><b class="${cls(botRet)}">${pct(botRet)}</b></div>`;
  for (const [k, b] of Object.entries(S.benchmarks || {}))
    bench += `<div><span style="color:${COLORS[k]}">${esc(b.label)}</span><b class="${cls(b.return)}">${b.pending ? "buys at open" : pct(b.return)}</b></div>`;
  $("#kBench").innerHTML = bench;
  if (g.target_value) {
    $("#kGoal").textContent = money(g.target_value);
    $("#kGoalBar").style.width = Math.max(0, Math.min(100, (g.progress || 0) * 100)) + "%";
    $("#kGoalText").innerHTML = esc(S.goal_sentence) + (g.difficulty !== "extreme" ? "" : S.plan?.risk_level != null
      ? ' <span class="down">The Auto strategy takes more risk to try to catch up, so expect bigger swings.</span>'
      : ' <span class="down">This fixed strategy will not take extra risk to catch up.</span>');
  } else { $("#kGoal").textContent = "No target"; $("#kGoalText").textContent = ""; }
  $("#kTrades").textContent = `${t.trades_used} of ${t.trades_allowed}`;
  const n = ST && ST.next_cycle_at ? new Date(ST.next_cycle_at) : null;
  $("#kNext").textContent = !ST?.enabled ? "Automation paused" : n ? "Next check " + (n - Date.now() < 60000 ? "any moment" : "at " + n.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})) : "";
  renderPlan();
  drawEquity();
  $("#decisions").innerHTML = S.decisions.slice(0, 6).map(decisionRow).join("") || '<p class="muted">No decisions yet. The first one appears after the first analysis cycle.</p>';
  $("#positions").innerHTML = mixBar(S.portfolio.allocation) + positionsTable();
}
const ACTION_LABEL = {BUY: "Buy / go long", SELL: "Sell", TRIM: "Trim (sell half)", BUY_CALL: "Buy call option", BUY_PUT: "Buy put option",
                      SHORT: "Short sell", COVER: "Buy to cover (close short)", HOLD: "Hold"};
const STATUS_LABEL = {FILLED: ["Done: paper order filled", "up"], QUEUED: ["Queued for the open", ""], REJECTED: ["Blocked by the safety rules", "down"],
                      VETOED: ["Vetoed by the critic", "down"], SKIPPED: ["Skipped", "muted"], HOLD: ["Hold: no action", "muted"]};
function renderPlan() {
  const box = $("#planHome"), pl = S.latest_plan;
  if (!pl) { box.innerHTML = `<h2>The bot's plan</h2><p class="muted">The first plan appears after the first analysis cycle.
    Every cycle the bot works through eight steps: scan everything → technicals and measured odds → news, sentiment and prediction markets → read the facts → look at the charts → plan a strategy toward your goal → critic review → execute.</p>`; return; }
  const steps = pl.steps.length ? pl.steps.map((st, i) => {
    const [label, c] = STATUS_LABEL[st.status] || [st.status || "", ""];
    return `<div class="step"><div class="row between wrap"><div><b>${i + 1}. ${esc(ACTION_LABEL[st.action] || st.action)} ${esc(st.symbol)}</b>
      <span class="small muted">· ${(st.confidence * 100).toFixed(0)}% confident</span></div><span class="small ${c}">${esc(label)}</span></div>
      <div class="small">${esc(st.reason)}</div>
      ${st.bull_case ? `<div class="small"><span class="up">Bull case:</span> ${esc(st.bull_case)}</div>` : ""}
      ${st.bear_case ? `<div class="small"><span class="down">Bear case:</span> ${esc(st.bear_case)}</div>` : ""}
      ${st.instrument_choice ? `<div class="small muted">How to play it: ${esc(st.instrument_choice)}</div>` : ""}
      ${st.critic_reason ? `<div class="small muted">Critic: ${esc(st.verdict || "")} · ${esc(st.critic_reason)}</div>` : ""}
      ${st.status && !["HOLD", "VETOED"].includes(st.status) && st.message ? `<div class="small muted">${esc(st.message)}</div>` : ""}
      ${st.decision_id ? `<a class="small" href="#" onclick="showDecision(${st.decision_id});return false">full reasoning</a>` : ""}</div>`;
  }).join("") : '<p class="small muted">No trades this cycle: nothing was convincing enough.</p>';
  const setupsRows = Object.entries(pl.setups || {}).map(([sym, st]) => {
    const b = st.best || {}, d = st[b.direction] || {}, t = (pl.technicals || {})[sym] || {};
    return `<tr><td><b>${esc(sym)}</b></td><td>${esc(b.direction || "-")}</td><td class="num">${d.p_target != null ? Math.round(d.p_target * 100) + "%" : "-"}${d.low_confidence ? "*" : ""}</td>
      <td class="num ${cls(b.move_ev_pct)}">${b.move_ev_pct != null ? b.move_ev_pct.toFixed(2) + "%" : "-"}</td><td class="num">${d.reward_to_risk ?? "-"}</td>
      <td>${esc(t.label || "-")} <span class="muted">${t.composite_score ?? ""}</span></td><td class="small">${esc(t.regime || "")}</td></tr>`;
  }).join("");
  const mc = pl.market_context || {}, fg = mc.fear_greed;
  const odds = (mc.prediction_market_odds || []).slice(0, 4).map(o => `<li>${esc(o.question)}: <b>${Math.round(o.implied_probability * 100)}%</b> <span class="muted">(reliability ${o.reliability})</span></li>`).join("");
  const dial = S.plan?.risk_level != null ? `<div class="small"><b>Risk dial: ${Math.round(S.plan.risk_level * 100)}/100.</b> ${esc(S.plan.risk_reason || "")}
    <div class="bar"><div style="width:${S.plan.risk_level * 100}%;background:${S.plan.risk_level > 0.7 ? "var(--red)" : S.plan.risk_level > 0.4 ? "var(--gold)" : "var(--green)"}"></div></div></div>` : "";
  box.innerHTML = `<div class="row between"><h2>The bot's plan</h2><span class="small muted">${when(pl.finished_at || pl.created_at)}</span></div>
    ${dial}
    <div class="good">${esc(pl.plain_english)}</div>
    ${pl.rounds ? `<div class="rounds">${pl.rounds.map(r => `<div class="round"><b>Round ${r.round}</b><span class="rc">${(+r.count).toLocaleString()}</span><span class="small">${esc(r.name)}</span></div>`).join('<span class="arrow">→</span>')}</div>` : ""}
    ${fg || odds ? `<p class="small"><b>Market backdrop:</b> ${fg ? `Fear &amp; Greed ${fg.value} (${esc(fg.label)}, a week ago ${fg.week_ago})` : ""}</p>${odds ? `<details class="small"><summary>Prediction-market odds it considered</summary><ul>${odds}</ul></details>` : ""}` : ""}
    ${setupsRows ? `<details class="small" open><summary><b>Top setups</b> (odds measured from each asset's own history: target 3x ATR before a 2x ATR stop within 5 days)</summary>
      <div class="tablewrap"><table><tr><th>Asset</th><th>Best side</th><th class="num">Chance of target</th><th class="num">Expected value</th><th class="num">Reward:risk</th><th>Technicals</th><th>Regime</th></tr>${setupsRows}</table></div>
      <p class="muted">* fewer than 20 similar past setups, so treat the odds as rough.</p></details>` : ""}
    ${Object.keys(pl.charts || {}).length ? `<div class="row wrap">${Object.entries(pl.charts).map(([sym, url]) => `<a href="${url}" target="_blank" title="The chart the bot looked at for ${esc(sym)}"><img src="${url}" alt="${esc(sym)} chart" style="width:220px;border-radius:8px;border:1px solid var(--line)"></a>`).join("")}</div>
      <p class="small muted">The charts the AI looked at this cycle (tap to enlarge).</p>` : ""}
    <p class="small"><b>Goal check:</b> ${esc(pl.goal_assessment)}</p>
    <p class="small"><b>Strategy:</b> ${esc(pl.strategy)}</p>
    ${pl.scan ? `<details class="small"><summary><b>What it scanned:</b> ${pl.scan.universe?.crypto ?? 0} Robinhood coins${pl.scan.universe?.stocks ? ` and ${pl.scan.universe.stocks.toLocaleString()} US stocks` : ""}; took a close look at ${Object.keys(pl.scan.why || {}).length}${pl.scan.market_open ? "" : " (stock market closed: crypto only)"}</summary>
      <ul>${Object.entries(pl.scan.why || {}).map(([s, w]) => `<li><b>${esc(s)}</b>: ${esc(w)}</li>`).join("")}</ul>
      ${(pl.scan.errors || []).length ? `<p class="down">Data problems: ${pl.scan.errors.map(esc).join("; ")}</p>` : ""}</details>` : ""}
    ${steps}
    ${pl.critic ? `<p class="small muted"><b>Critic overall:</b> ${esc(pl.critic)}</p>` : ""}`;
}
function decisionRow(d) {
  const res = d.risk_result || "";
  const filled = res.startsWith("FILLED"), queued = res.includes("queued");
  const outcome = d.action === "HOLD" ? (d.proposed_action && d.proposed_action !== "HOLD" ? `Wanted to ${d.proposed_action}; held instead` : "No trade")
    : filled ? "Paper order filled" : queued ? "Queued for the open" : "Blocked by the rules engine";
  return `<div class="dec" onclick="showDecision(${d.id})">
    <span class="badge ${d.action}">${d.action}</span> <b>${esc(d.symbol === "NONE" ? "—" : d.symbol)}</b>
    <span class="muted small">· ${(d.confidence * 100).toFixed(0)}% confident · ${when(d.ts)}</span>
    <div>${esc(d.plain_english || d.rationale)}</div><div class="small muted">${esc(outcome)}</div></div>`;
}
function positionsTable() {
  const rows = S.portfolio.positions;
  if (!rows.length) return '<p class="muted">No holdings yet: all cash.</p>';
  return `<div class="tablewrap"><table><tr><th>Stock</th><th class="num">Shares</th><th class="num">Avg cost</th><th class="num">Price</th><th class="num">Value</th><th class="num">P/L</th><th class="num"><span class="t" data-tip="If the price falls to this level, the bot sells automatically (deterministic code, not the AI). Stop-losses don't count toward your daily trade limit.">Stop</span></th><th></th></tr>` +
    rows.map(p => `<tr><td><b>${esc(p.symbol)}</b>${p.qty < 0 ? ' <span class="badge SELL">SHORT</span>' : ""}<div class="small" style="color:${(MIX[p.asset_class] || MIX.stocks).color}">${(MIX[p.asset_class] || MIX.stocks).label}</div></td><td class="num">${["options", "futures"].includes(p.asset_class) ? (+p.qty).toFixed(0) + " ctr" : (+p.qty).toFixed(4)}</td><td class="num">${money(p.avg_cost)}</td>
    <td class="num">${money(p.mark)}<div class="small muted">${ago(p.mark_ts)}</div></td><td class="num">${money(p.value)}</td>
    <td class="num ${cls(p.pnl)}">${money(p.pnl)}<div class="small">${pct(p.pnl_pct)}</div></td><td class="num">${money(S.stops[p.symbol])}</td>
    <td>${p.asset_class === "predictions" ? `<button class="ghost small" onclick="sellPrediction('${esc(p.symbol)}')">Sell</button>` : p.asset_class === "futures" ? `<button class="ghost small" onclick="closeFuture('${esc(p.symbol)}', ${p.qty})">Close</button>` : p.asset_class === "perps" ? `<button class="ghost small" onclick="closePerp('${esc(p.symbol)}', ${p.qty})">Close</button>` : p.asset_class === "options" ? `<button class="ghost small" onclick="closeOption('${esc(p.symbol)}')">Close</button>` : p.qty < 0 ? `<button class="ghost small" onclick="openTrade({symbol:'${esc(p.symbol)}',side:'COVER',qty:'${(-p.qty).toFixed(6)}'})">Cover</button>` : `<button class="ghost small" onclick="openTrade({symbol:'${esc(p.symbol)}',side:'SELL',qty:'${(+p.qty).toFixed(6)}'})">Sell</button>`}</td></tr>`).join("") +
    `</table></div><p class="small muted">Buying power: ${money(S.portfolio.buying_power?.crypto ?? S.portfolio.settled_cash)}${S.portfolio.unsettled_cash ? ` · <span class="t" data-tip="Money from a stock sale takes one business day to settle (T+1). An Instant account (Robinhood's default) can use it right away; a cash account has to wait.">unsettled</span> ${money(S.portfolio.unsettled_cash)}` : ""} · ${esc(S.portfolio.account_label || "")}</p>`;
}

// ------------------------------------------------------------------ charts
function setupCanvas(c) {
  const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = +c.getAttribute("height");
  c.width = w * dpr; c.height = h * dpr; c.style.height = h + "px";
  const x = c.getContext("2d"); x.setTransform(dpr, 0, 0, dpr, 0, 0); return [x, w, h];
}
function drawEquity() {
  const c = $("#equityChart"); if (!c.clientWidth) return;
  const [x, w, h] = setupCanvas(c), series = S.series || {};
  const all = Object.values(series).flat();
  $("#legend").innerHTML = Object.keys(series).map(k => `<span><i style="background:${COLORS[k]}"></i>${LABELS[k]}</span>`).join("");
  if (all.length < 2) { x.fillStyle = "#8ea3b0"; x.fillText("The chart fills in as the bot runs.", 10, 20); return; }
  const t0 = Math.min(...all.map(p => +new Date(p.ts))), t1 = Math.max(...all.map(p => +new Date(p.ts)));
  let lo = Math.min(...all.map(p => p.equity)), hi = Math.max(...all.map(p => p.equity));
  const pad = (hi - lo) * 0.1 || hi * 0.01 || 1; lo -= pad; hi += pad;
  const L = 60, R = 10, T = 10, B = 22;
  const X = t => L + (t - t0) / Math.max(1, t1 - t0) * (w - L - R), Y = v => T + (hi - v) / (hi - lo) * (h - T - B);
  const fpx = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--fs")) || 15;
  x.font = `600 ${Math.round(fpx * 0.8)}px system-ui`; x.strokeStyle = "#2d4659"; x.fillStyle = "#aebfcb"; x.lineWidth = 1;
  for (let i = 0; i <= 4; i++) { const v = lo + (hi - lo) * i / 4, y = Y(v); x.beginPath(); x.moveTo(L, y); x.lineTo(w - R, y); x.stroke(); x.fillText(money(v), 2, y + 4); }
  x.fillText(new Date(t0).toLocaleDateString(), L, h - 6); x.textAlign = "right"; x.fillText(new Date(t1).toLocaleDateString(), w - R, h - 6); x.textAlign = "left";
  const start = S.experiment.starting_equity; x.setLineDash([4, 4]); x.strokeStyle = "#556"; x.beginPath(); x.moveTo(L, Y(start)); x.lineTo(w - R, Y(start)); x.stroke(); x.setLineDash([]);
  for (const [k, pts] of Object.entries(series)) {
    if (!pts.length) continue;
    x.strokeStyle = COLORS[k]; x.lineWidth = k === "bot" ? 2.5 : 1.5; x.beginPath();
    pts.forEach((p, i) => { const px = X(+new Date(p.ts)), py = Y(p.equity); i ? x.lineTo(px, py) : x.moveTo(px, py); });
    x.stroke();
  }
}
async function loadChart() {
  const sel = $("#chartSymbol");
  const syms = [...new Set([...(S.portfolio?.positions || []).map(p => p.symbol), ...S.config.watchlist])];
  if (!chartSym || !syms.includes(chartSym)) chartSym = syms[0];
  sel.innerHTML = syms.map(s => `<option ${s === chartSym ? "selected" : ""}>${esc(s)}</option>`).join("");
  sel.onchange = () => { chartSym = sel.value; loadChart(); };
  try { drawPrice(await api("/api/chart/" + encodeURIComponent(chartSym))); } catch (e) { $("#chartNote").textContent = e.message; }
}
function drawPrice(d) {
  const c = $("#priceChart"), [x, w, h] = setupCanvas(c), bars = d.bars;
  if (!bars.length) return;
  const t0 = +new Date(bars[0].t), t1 = +new Date(bars[bars.length - 1].t);
  const vals = bars.map(b => b.c).concat(d.stop ? [d.stop] : []).concat(d.avg_cost ? [d.avg_cost] : []);
  let lo = Math.min(...vals), hi = Math.max(...vals); const pad = (hi - lo) * 0.08 || 1; lo -= pad; hi += pad;
  const L = 60, R = 10, T = 10, B = 22, n = bars.length;
  const X = i => L + i / Math.max(1, n - 1) * (w - L - R), Y = v => T + (hi - v) / (hi - lo) * (h - T - B);
  x.font = "11px system-ui"; x.strokeStyle = "#223543"; x.fillStyle = "#8ea3b0";
  for (let i = 0; i <= 4; i++) { const v = lo + (hi - lo) * i / 4, y = Y(v); x.beginPath(); x.moveTo(L, y); x.lineTo(w - R, y); x.stroke(); x.fillText(money(v), 2, y + 4); }
  x.strokeStyle = "#4ea8ff"; x.lineWidth = 2; x.beginPath(); bars.forEach((b, i) => i ? x.lineTo(X(i), Y(b.c)) : x.moveTo(X(i), Y(b.c))); x.stroke();
  const hline = (v, col, label) => { x.setLineDash([5, 4]); x.strokeStyle = col; x.beginPath(); x.moveTo(L, Y(v)); x.lineTo(w - R, Y(v)); x.stroke(); x.setLineDash([]); x.fillStyle = col; x.fillText(label, L + 4, Y(v) - 4); };
  if (d.avg_cost) hline(d.avg_cost, "#8ea3b0", "your average cost " + money(d.avg_cost));
  if (d.stop) hline(d.stop, "#ff6b6b", "stop-loss " + money(d.stop));
  const idx = ts => { const t = +new Date(ts); let best = 0; bars.forEach((b, i) => { if (+new Date(b.t) <= t) best = i; }); return t < t0 || t > t1 + 9e5 ? -1 : best; };
  for (const o of d.orders) {
    const i = idx(o.ts); if (i < 0) continue;
    const px = X(i), py = Y(o.price), buy = o.side === "BUY";
    x.fillStyle = buy ? "#3ecf8e" : "#ff6b6b"; x.beginPath();
    if (buy) { x.moveTo(px, py + 2); x.lineTo(px - 7, py + 14); x.lineTo(px + 7, py + 14); } else { x.moveTo(px, py - 2); x.lineTo(px - 7, py - 14); x.lineTo(px + 7, py - 14); }
    x.fill();
  }
  $("#chartNote").textContent = `${d.name || d.symbol} · 15-minute bars over the last ~5 trading days · last price ${money(d.price)} (${ago(d.quote_ts)}). ▲ bot buy, ▼ bot sell.`;
}

// ------------------------------------------------------------------ your call
function renderYourCall() {
  const box = $("#yourCall"); if (!S || !S.experiment) { box.classList.add("hidden"); return; }
  const busy = ST && ST.cycle_id && ST.phase !== "idle";
  const rec = S.predictions || {count: 0, correct: 0};
  if (!busy) { box.classList.add("hidden"); return; }
  if (box.dataset.cycle === ST.cycle_id && !box.classList.contains("hidden")) { box.querySelector(".phase").textContent = ST.detail; return; }
  box.dataset.cycle = ST.cycle_id; box.classList.remove("hidden");
  box.innerHTML = `<b>Your call:</b> the bot is analyzing ${esc(S.config.watchlist.join(", "))} right now.
    What do you think it should do? <span class="small muted phase">${esc(ST.detail)}</span>
    <div class="row wrap" style="margin-top:8px">${["BUY", "SELL", "HOLD"].map(a => `<button onclick="predict('${a}')">${a}</button>`).join("")}
    <span class="small muted">Your record so far: ${rec.correct} of ${rec.count} matched the bot.</span></div>`;
}
async function predict(a) {
  try { await post("/api/predictions", {prediction: a}); $("#yourCall").innerHTML = `Locked in <b>${a}</b>. Compare with the bot's decision when it finishes.`; }
  catch (e) { alert(e.message); }
}

// ------------------------------------------------------------------ why card
async function showDecision(id) {
  const d = await api("/api/decisions/" + id);
  const p = d.proposal || {}, v = d.verdict, r = d.rules, o = d.order;
  const evid = {}; Object.values(d.evidence?.symbols || {}).forEach(s => [...s.news, ...s.discussion, ...s.filings].forEach(e => evid[e.id] = e.title || `${e.form} filed ${e.filed}`));
  const cites = (p.evidence_ids || []).filter(i => evid[i]).map(i => `<li><span class="muted">${esc(i)}</span> ${esc(evid[i])}</li>`).join("");
  const runs = d.model_runs.map(m => `${esc(m.stage)}: ${esc(m.model)} · ${m.duration_s}s · ${m.status}${m.error ? " · " + esc(m.error.slice(0, 120)) : ""}`).join("<br>");
  openModal(`<h2><span class="badge ${d.action}">${d.action}</span> ${esc(d.symbol)} <span class="muted small">${when(d.ts)}</span></h2>
    <div class="good">${esc(p.plain_english || d.rationale)}</div>
    <h3>1 · The strategist's reasoning <span class="muted small">(${(d.confidence * 100).toFixed(0)}% confident${p.horizon ? " · horizon " + esc(p.horizon) : ""})</span></h3>
    <p>${esc(p.thesis || p.reason || d.rationale)}</p>
    ${p.invalidation ? `<p><b>What would prove it wrong:</b> ${esc(p.invalidation)}</p>` : ""}
    ${p.risk_flags?.length ? `<p class="small"><b>Risks flagged:</b> ${p.risk_flags.map(esc).join(" · ")}</p>` : ""}
    ${cites ? `<p class="small"><b>Evidence it cited:</b></p><ul class="small">${cites}</ul>` : ""}
    <h3>2 · The critic</h3>
    ${v && v.verdict ? `<p><span class="badge ${v.verdict === "AGREE" ? "BUY" : "SELL"}">${v.verdict}</span> ${esc(v.plain_english)}</p>`
        : `<p class="muted">Not needed: the analyst chose HOLD, and the critic only reviews trades.</p>`}
    <h3>3 · The rules engine <span class="muted small">(plain code, can't be overridden by AI)</span></h3>
    ${r ? `<div class="checks">${r.checks.map(c => `<div><span class="${c.passed ? "ok" : "no"}">${c.passed ? "✓" : "✗"}</span><div><b>${esc(c.name)}</b> <span class="muted">${esc(c.detail)}</span></div></div>`).join("")}</div>`
        : `<p class="muted">${esc(d.risk_result)}</p>`}
    ${o ? `<h3>4 · The paper order</h3><p class="${o.status}"><b>${o.status}</b> ${esc(o.side)} ${(+o.qty).toFixed(6)} ${esc(o.symbol)} @ ${money(o.price)} = ${money(o.notional)}
      ${o.cost_bps ? `<span class="small muted">(includes ${o.cost_bps} bps simulated spread/slippage)</span>` : ""}</p>` : ""}
    ${d.plan ? `<p class="small muted">Plan: ${esc(d.plan.label)} v${d.plan.version}</p>` : ""}
    <details><summary class="small muted">Model runs</summary><p class="small">${runs}</p></details>`);
}

// ------------------------------------------------------------------ trades
function renderTrades() {
  const p = S.pnl || {}, showAll = $("#showBlocked")?.checked;
  $("#pnlSummary").innerHTML = `<div class="kpis" style="margin-bottom:12px">
    <div class="kpi"><div class="label"><span class="t" data-tip="Current total value minus what you started with. Includes open positions.">Total profit / loss</span></div><div class="value ${cls(p.total)}">${money(p.total)}</div><div class="small ${cls(p.total)}">${pct(p.total_pct)}</div></div>
    <div class="kpi"><div class="label"><span class="t" data-tip="Profit or loss locked in by selling. In a real account, these are what get taxed.">Realized (from sales)</span></div><div class="value ${cls(p.realized)}">${money(p.realized)}</div><div class="small muted">${p.wins || 0} winning / ${p.losses || 0} losing sales</div></div>
    <div class="kpi"><div class="label"><span class="t" data-tip="Profit or loss on what you still hold, measured against your average cost (including any gain from before this portfolio started). It changes with the price until you sell.">Unrealized (still held)</span></div><div class="value ${cls(p.unrealized)}">${money(p.unrealized)}</div></div>
    <div class="kpi"><div class="label"><span class="t" data-tip="What the simulated bid/ask spread and slippage cost across all trades. Real trading has this hidden cost too.">Trading costs</span></div><div class="value">${money(p.trading_costs)}</div><div class="small muted">${p.trades || 0} trades filled</div></div></div>`;
  const rows = S.orders.filter(o => showAll || o.status === "FILLED").slice().reverse();
  let running = 0;
  const withRunning = rows.map(o => { if (o.status === "FILLED" && o.realized_pnl != null) running += o.realized_pnl; return {...o, running}; }).reverse();
  const why = o => o.trigger === "stop_loss" ? "Automatic stop-loss: " + o.reason
    : o.explanation || (o.status === "REJECTED" ? "Blocked: " + o.reason : o.reason);
  const kind = o => ({stop_loss: "stop-loss", model: "AI decision", manual: "manual"}[o.trigger] || o.trigger);
  $("#orders").innerHTML = withRunning.length ? `<div class="tablewrap"><table><tr><th>When</th><th>Trade</th><th class="num">Shares / coins</th><th class="num">Price</th><th class="num">Amount</th><th class="num">Profit / loss</th><th class="num">Running realized</th><th>Why</th></tr>` +
    withRunning.map(o => `<tr><td>${when(o.filled_at || o.ts)}<div class="small ${o.status}">${o.status === "FILLED" ? "" : o.status}</div></td>
      <td><span class="badge ${o.side}">${o.side}</span> <b>${esc(o.symbol)}</b><div class="small muted">${esc(kind(o))}</div></td>
      <td class="num">${o.qty ? (+o.qty).toFixed(o.symbol.endsWith("-USD") ? 6 : 4) : "—"}</td><td class="num">${o.status === "FILLED" ? money(o.price) : "—"}</td>
      <td class="num">${money(o.notional)}</td>
      <td class="num ${cls(o.realized_pnl)}">${o.realized_pnl == null ? (o.side === "BUY" && o.status === "FILLED" ? '<span class="small muted">opened</span>' : "") : money(o.realized_pnl)}</td>
      <td class="num ${cls(o.running)}">${o.status === "FILLED" ? money(o.running) : ""}</td>
      <td class="small">${esc((why(o) || "").slice(0, 260))}${o.decision_id ? ` <a href="#" onclick="showDecision(${o.decision_id});return false">details</a>` : ""}</td></tr>`).join("") + "</table></div>"
    : '<p class="muted">No trades yet. Every buy and sell will show here with its profit or loss and a short explanation.</p>';
}

// ------------------------------------------------------------------ reports
async function loadReports() {
  if (!S.experiment) return;
  const list = await api(`/api/experiments/${S.experiment.id}/reports`);
  $("#reportList").innerHTML = list.length ? list.map((r, i) => `<div class="dec" onclick="showReport(${i})"><b>${r.market_date}</b>
     <span class="${cls(r.report.daily_return)}">${pct(r.report.daily_return)}</span> · equity ${money(r.report.closing_equity)}
     · ${r.report.trades.filled} trades ${r.report.reconciliation.ok ? "" : '<span class="down">· reconciliation mismatch</span>'}</div>`).join("")
    : '<p class="muted">No reports yet. The first one arrives after the first full trading day.</p>';
  window._reports = list; if (list.length) showReport(0);
}
function showReport(i) {
  const r = window._reports[i], x = r.report, l = r.lesson;
  const bench = Object.values(x.benchmarks).map(b => `<tr><td>${esc(b.label)}</td><td class="num">${money(b.equity)}</td><td class="num ${cls(b.return)}">${pct(b.return)}</td></tr>`).join("");
  $("#reportView").innerHTML = `<div class="card"><h2>Report card · ${x.market_date}</h2>
    ${l && !l.error ? `<div class="lesson"><b>${esc(l.headline)}</b><p>${esc(l.what_happened)}</p><p><b>Lesson:</b> ${esc(l.lesson)}</p><p class="small"><b>Watch tomorrow:</b> ${esc(l.watch_tomorrow)}</p></div>` : ""}
    <div class="grid2"><table>
      <tr><td>Opening equity</td><td class="num">${money(x.opening_equity)}</td></tr>
      <tr><td>Closing equity</td><td class="num">${money(x.closing_equity)}</td></tr>
      <tr><td>Day</td><td class="num ${cls(x.change)}">${money(x.change)} (${pct(x.daily_return)})</td></tr>
      <tr><td>Since start</td><td class="num ${cls(x.cumulative_return)}">${pct(x.cumulative_return)}</td></tr>
      <tr><td>Realized P/L today</td><td class="num">${money(x.realized_pnl)}</td></tr>
      <tr><td>Change in unrealized P/L</td><td class="num">${money(x.unrealized_change)}</td></tr>
      <tr><td><span class="t" data-tip="What the simulated bid/ask spread and slippage cost today. Real trading has this cost too; ignoring it makes paper results look too good.">Spread &amp; slippage cost</span></td><td class="num">${money(x.spread_and_slippage_cost)}</td></tr>
      <tr><td>Max drawdown so far</td><td class="num down">${pct(x.goal.max_drawdown)}</td></tr>
    </table><div>
      <table><tr><th>Comparison</th><th class="num">Equity</th><th class="num">Since start</th></tr>
      <tr><td>AI bot</td><td class="num">${money(x.closing_equity)}</td><td class="num ${cls(x.cumulative_return)}">${pct(x.cumulative_return)}</td></tr>${bench}</table>
      <p class="small">${esc(x.goal_sentence)}</p>
      <p class="small ${x.reconciliation.ok ? "up" : "down"}">${x.reconciliation.ok ? "✓ Ledger reconciles: equity change = realized + unrealized change." : "✗ Reconciliation difference " + money(x.reconciliation.difference)}</p>
      <p class="small muted">Trades: ${x.trades.filled} filled, ${x.trades.rejected} blocked, ${x.trades.stop_losses} stop-losses · cycles ${esc(JSON.stringify(x.cycles))}</p>
      ${x.estimated_tax_note ? `<p class="small muted">${esc(x.estimated_tax_note)}</p>` : ""}
    </div></div>
    <h2 style="margin-top:14px">Decisions that day</h2>${x.decisions.map(d => decisionRow({...d, rationale: d.plain_english})).join("") || '<p class="muted">None</p>'}</div>`;
}
async function reportNow() {
  $("#reportList").innerHTML = '<p class="muted">Building (the coach model may take a minute)…</p>';
  try { await post("/api/reports/today"); } catch (e) { alert(e.message); }
  loadReports();
}

// ------------------------------------------------------------------ experiment + plans
function planCard(pl, selectable, sel) {
  const p = pl.params;
  return `<div class="plan ${sel ? "sel" : ""}" ${selectable ? `onclick="pickPlan('${pl.template}')"` : ""}>
    <b>${esc(pl.label)}</b><p class="small">${esc(pl.thesis)}</p>
    <table class="small"><tr><td>Max per stock</td><td class="num">${(p.max_position_pct * 100).toFixed(0)}%</td></tr>
    <tr><td>Min confidence</td><td class="num">${(p.min_confidence * 100).toFixed(0)}%</td></tr>
    <tr><td>Trades per day</td><td class="num">${p.max_trades_per_day}</td></tr>
    <tr><td>Stop-loss</td><td class="num">${(p.stop_loss_pct * 100).toFixed(0)}%</td></tr>
    <tr><td>Daily loss breaker</td><td class="num">${(p.max_daily_loss_pct * 100).toFixed(0)}%</td></tr>
    <tr><td>Max positions</td><td class="num">${p.max_positions}</td></tr></table>
    <div class="small"><b>Risks</b><ul>${pl.risks.map(r => `<li>${esc(r)}</li>`).join("")}</ul></div></div>`;
}
function renderExperiment() {
  const e = S.experiment;
  $("#archived").innerHTML = (S.archived || []).map(a => `<div class="row between dec" style="cursor:default"><div><b>${esc(a.name)}</b>
    <div class="small muted">${when(a.created_at)} → ${when(a.archived_at)} · started at ${money(a.starting_equity)}</div></div>
    <div class="row"><a class="small" href="/api/experiments/${a.id}/export">JSON</a> <a class="small" href="/api/experiments/${a.id}/orders.csv">orders CSV</a></div></div>`).join("") || '<p class="muted">None yet.</p>';
  if (!e) { $("#expCard").innerHTML = '<h2>No portfolio running</h2><button class="primary" onclick="openPicker()">Choose a portfolio to run</button>'; $("#planCard").innerHTML = ""; return; }
  const acct = `${esc(S.portfolio.account_label || e.account_mode)} <button class="ghost small" onclick="changeAccount()">Change account type</button>`;
  $("#expCard").innerHTML = `<div class="row between"><h2>${esc(e.name)}</h2><div class="row"><button onclick="openHoldings()">Edit holdings</button><button onclick="openGoal()">Change goal</button><button onclick="openPicker()">Switch portfolio</button><button class="stop" onclick="stopPortfolio()">Stop this portfolio</button></div></div>
    <p class="small">Started ${when(e.created_at)} with ${money(e.starting_cash)} fake cash (${money(e.starting_equity)} total equity).
    Target ${money(e.target_value)} by ${esc(e.target_date)}. ${acct}.</p>
    <p class="small">Stopping or switching archives this run read-only (nothing is deleted); your saved portfolio stays in the list to run again.
    <a href="/api/experiments/${e.id}/export">Export JSON</a> · <a href="/api/experiments/${e.id}/orders.csv">orders CSV</a></p>`;
  const pl = S.plan;
  $("#planCard").innerHTML = `<div class="row between"><h2>Active plan: ${esc(pl.label)} <span class="muted small">v${pl.version}</span></h2>
    <div class="row"><select id="planSel">${["conservative", "moderate", "aggressive"].map(t => `<option value="${t}" ${t === pl.template ? "selected" : ""}>${t}</option>`).join("")}</select>
    <input id="planTrades" type="number" min="1" max="20" value="${pl.params.max_trades_per_day}" style="width:80px" title="Trades per day">
    <button onclick="changePlan()">Switch plan</button></div></div>
    <div class="plans" style="grid-template-columns:1fr">${planCard(pl, false, true)}</div>
    <p class="small"><b>Entry:</b> ${pl.entry_rules.map(esc).join(" ")} <b>Exit:</b> ${pl.exit_rules.map(esc).join(" ")} <b>Loss:</b> ${esc(pl.loss_behavior)}</p>
    <p class="small"><b>Forced HOLD when:</b> ${pl.forced_hold.map(esc).join(" ")}</p>`;
}
// Screenshots -> holdings: the Brain's vision model reads them, code checks them, you confirm -------------------
function dropFiles(ev, target) { ev.preventDefault(); ev.currentTarget.classList.remove("over"); importFiles(ev.dataTransfer.files, target); }
async function importFiles(files, target) {
  const list = [...files].filter(f => /^image\//.test(f.type));
  if (!list.length) { $("#impStatus").innerHTML = '<span class="down">Those files aren\'t pictures (use PNG, JPG or WebP).</span>'; return; }
  const images = await Promise.all(list.map(f => new Promise((ok, bad) => { const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = bad; r.readAsDataURL(f); })));
  runImport(() => post("/api/portfolio/from-images", {images}), target);
}
function importFolder(target) { runImport(() => post("/api/portfolio/from-folder"), target); }
async function runImport(start, target) {
  const el = () => $("#impStatus");
  let job;
  try { job = await start(); } catch (e) { el().innerHTML = `<span class="down">${esc(e.message)}</span>`; return; }
  el().innerHTML = `Reading ${job.files ? job.files.length : ""} picture(s)… about ${dur(job.estimate.expected_s)}`;
  for (;;) {
    await new Promise(r => setTimeout(r, 3000));
    let st;
    try { st = await api(`/api/portfolio/from-images/${job.job_id}`); } catch (e) { if (el()) el().innerHTML = `<span class="down">${esc(e.message)}</span>`; return; }
    if (!el()) return;  // the window was closed
    if (st.status === "running") {
      el().innerHTML = `Reading picture ${Math.min(st.done + 1, st.total)} of ${st.total} · about ${dur(st.remaining_s)} left` +
        (st.waiting_for_models ? " (waiting for the trading cycle to free the AI)" : "") +
        `<div class="bar" style="margin-top:4px"><div style="width:${Math.round(st.done / st.total * 100)}%;background:var(--blue)"></div></div>`;
      continue;
    }
    if (st.status === "error") { el().innerHTML = `<span class="down">Couldn't read the pictures: ${esc(st.error)}</span>`; return; }
    applyImport(st.result, target); return;
  }
}
function importSummary(r) {
  const tc = r.total_check;
  const flags = r.holdings.filter(h => h.flags.length).map(h => `<li><b>${esc(h.symbol)}</b>: ${h.flags.map(esc).join("; ")}</li>`).join("");
  return `<div class="${tc && !tc.ok ? "warn" : "good"}" style="margin-top:6px">Read <b>${r.holdings.length}</b> holding(s)` +
    (r.cash != null ? ` and ${money(r.cash)} ${esc(r.cash_source || "cash")}` : "") + ". " +
    (tc ? `${esc(tc.note)} (${money(tc.on_screenshot)} on the screenshot, ${money(tc.now)} at today's prices).` : "No account total was visible to check against.") +
    ` Check the rows below${flags ? ", especially:" : "."}</div>` + (flags ? `<ul class="small">${flags}</ul>` : "") +
    `<p class="small muted">The price on each screenshot row is used as the average cost when it could be read.</p>`;
}
function applyImport(r, target) {
  if (target === "wizard") {
    wizSave();
    r.holdings.forEach(h => {
      const row = wiz.holdings.find(x => x.symbol.toUpperCase() === h.symbol);
      const vals = {asset: h.asset, symbol: h.symbol, qty: h.qty ?? "", amount: h.qty == null ? (h.amount ?? "") : "", avg_cost: h.avg_cost ?? ""};
      if (row) Object.assign(row, vals); else wiz.holdings.push(vals);
    });
    if (r.cash != null) wiz.cash = r.cash;
    wiz.importNote = importSummary(r);
    drawWizard();
  } else {
    heSave();
    r.holdings.forEach(h => {
      const row = HE.rows.find(x => x.symbol.toUpperCase() === h.symbol);
      if (row) { row.qty = h.qty ?? row.qty; }
      else HE.rows.push({asset: h.asset, symbol: h.symbol, qty: h.qty ?? "", amount: h.qty == null ? (h.amount ?? "") : ""});
    });
    if (r.cash != null) HE.cash = r.cash;
    HE.importNote = importSummary(r) + '<p class="small">Holdings not on the screenshots are kept; remove them if you sold them.</p>';
    drawHoldings();
  }
}

// Edit holdings: pause -> change stocks/bonds/crypto/cash -> save -> Start re-analyzes right away
let HE = null;
async function openHoldings() {
  if (!S?.experiment) { alert("Start a portfolio first (Portfolios button)."); return; }
  let autoPaused = false;
  if (ST?.enabled) {  // pause automatically so nothing trades while you edit; Cancel turns it back on
    try { await post("/api/pause"); autoPaused = true; await refresh(); } catch (e) { alert(e.message); return; }
  }
  const editable = (S.portfolio.positions || []).filter(p => ["stocks", "bonds", "crypto"].includes(p.asset_class) && p.qty > 0);
  HE = {rows: editable.map(p => ({symbol: p.symbol.replace(/-USD$/, ""), asset: p.asset_class, qty: +(+p.qty).toFixed(8), price: p.value / p.qty, existing: true})),
        cash: S.portfolio.cash, autoPaused};
  drawHoldings();
}
async function cancelHoldings() {
  const resume = HE?.autoPaused; closeModal(); HE = null;
  if (resume) { try { await post("/api/start"); } catch (e) {} }
  refresh();
}
function heSave() {
  document.querySelectorAll("[data-he]").forEach(el => { const [i, k] = el.dataset.he.split(":"); HE.rows[+i][k] = k === "qty" || k === "amount" ? el.value : el.value; });
  HE.cash = $("#heCash") ? $("#heCash").value : HE.cash;
}
function drawHoldings(previewHtml = "") {
  const opt = (v, cur) => `<option value="${v}" ${v === cur ? "selected" : ""}>${{stocks: "Stock / ETF", bonds: "Bond ETF", crypto: "Crypto"}[v]}</option>`;
  openModal(`<h2>Edit holdings</h2>${HE.autoPaused ? '<p class="small"><b>The bot is paused while you edit.</b> Cancel turns it back on.</p>' : ""}${ST?.phase && ST.phase !== "idle" ? '<p class="small">An analysis is finishing; you can edit now and it saves as soon as that is done.</p>' : ""}<p class="small muted">Set what the portfolio holds now. Changes count as transfers in or out at today's prices,
      not trades: they don't show up as the bot's profit or loss, and your goal keeps the same percentage. Options, futures and shorts stay as they are.</p>
    <table><tr><th>Type</th><th>Symbol</th><th class="num">Shares / coins</th><th class="num">Or dollars</th><th></th></tr>
    ${HE.rows.map((r, i) => `<tr><td>${r.existing ? esc({stocks: "Stock / ETF", bonds: "Bond ETF", crypto: "Crypto"}[r.asset]) : `<select data-he="${i}:asset" style="margin:0">${["stocks", "bonds", "crypto"].map(v => opt(v, r.asset)).join("")}</select>`}</td>
      <td>${r.existing ? `<b>${esc(r.symbol)}</b>` : `<input data-he="${i}:symbol" value="${esc(r.symbol || "")}" placeholder="e.g. SOL or MSFT" style="margin:0">`}</td>
      <td class="num"><input data-he="${i}:qty" type="number" step="any" min="0" value="${r.qty ?? ""}" style="margin:0;text-align:right"></td>
      <td class="num">${r.existing ? `<span class="small muted">${r.price ? money(r.price * (+r.qty || 0)) : ""}</span>` : `<input data-he="${i}:amount" type="number" step="any" min="0" value="${r.amount ?? ""}" placeholder="$" style="margin:0;text-align:right">`}</td>
      <td><button class="ghost small" onclick="heSave(); HE.rows.splice(${i}, 1); drawHoldings()">Remove</button></td></tr>`).join("")}</table>
    <div class="row" style="margin:8px 0"><button class="ghost small" onclick="heSave(); HE.rows.push({asset: 'crypto', symbol: '', qty: '', amount: ''}); drawHoldings()">+ Add a holding</button></div>
    <label>Cash, $</label><input id="heCash" type="number" step="0.01" min="0" value="${(+HE.cash).toFixed(2)}">
    <details ${HE.importNote ? "open" : ""}><summary class="small"><b>Update from Robinhood screenshots</b></summary><div class="builder"><div class="bhead"><b>Fill from Robinhood screenshots (optional)</b></div>
      <p class="small muted">Add screenshots of your Robinhood account: the list of holdings, and the page with your total if you like. The Brain's own vision model reads them (about a minute each) and code checks every number against live prices; you review it all before anything is used.</p>
      <div class="drop" ondragover="event.preventDefault();this.classList.add('over')" ondragleave="this.classList.remove('over')" ondrop="dropFiles(event, 'holdings')">
        Drop screenshots here, or <label class="linkish"><input type="file" accept="image/png,image/jpeg,image/webp" multiple style="display:none" onchange="importFiles(this.files, 'holdings')">choose files</label>
        ${S?.config?.screenshot_auto === false ? `· <button class="ghost small" onclick="importFolder('holdings')">Use new pictures in the Brain's "Shared Images" folder</button>` : ""}</div>
      ${S?.config?.screenshot_auto !== false ? '<p class="small muted">Tip: Robinhood screenshots put in the "Shared Images" folder (in Trading Bot on the Mac, or on the Brain\'s desktop) become a portfolio automatically.</p>' : ""}
      <div id="impStatus" class="small">${HE.importNote || ""}</div></div></details>
    <div id="hePrev" class="small">${previewHtml}</div>
    <div class="row"><button onclick="heSubmit(true)">Preview changes</button><button class="go" onclick="heSubmit(false, true)">Save and analyze now</button>
      <button onclick="heSubmit(false, false)">Save (stay paused)</button><button class="ghost" onclick="cancelHoldings()">Cancel</button></div>`);
}
function heBody() {
  heSave();
  return {cash: +HE.cash || 0, holdings: HE.rows.filter(r => r.symbol).map(r => ({symbol: r.symbol.trim().toUpperCase(), asset: r.asset,
    qty: r.qty === "" || r.qty == null ? null : +r.qty, amount: r.amount === "" || r.amount == null ? null : +r.amount}))
    .filter(h => (h.qty || 0) > 0 || (h.amount || 0) > 0)};
}
async function heSubmit(preview, start, tries = 0) {
  const body = heBody();
  try {
    const r = await post(`/api/experiments/${S.experiment.id}/holdings`, {...body, preview});
    const lines = r.changes.map(c => `<li><b>${esc(c.symbol.replace(/-USD$/, ""))}</b>: ${+c.from.toFixed(8)} → ${+c.to.toFixed(8)} (${c.value >= 0 ? "adds" : "removes"} ${money(Math.abs(c.value))})</li>`).join("") +
      (Math.abs(r.cash_change) >= 0.01 ? `<li>Cash: ${money(r.cash_from)} → ${money(r.cash_to)}</li>` : "");
    const html = (lines ? `<ul>${lines}</ul>` : "<p>No changes.</p>") + `<p>Net transfer ${money(r.net_transfer)}. Starting value becomes ${money(r.starting_equity_to)}` +
      (r.target_to ? ` and the goal ${money(r.target_to)} (same % gain).` : ".") + (r.canceled_orders?.length ? ` ${r.canceled_orders.length} waiting order(s) on removed holdings will be canceled.` : "") + "</p>";
    if (preview) { drawHoldings(html); return; }
    HE.autoPaused = false;
    if (start) { await post("/api/start"); try { await post("/api/run"); } catch (e) {} }
    closeModal(); HE = null; await refresh();
    alert(start ? "Saved. The bot is analyzing your new holdings now (about 7-8 minutes)." : "Saved and paused. Press Start when you're ready; it re-analyzes right away.");
  } catch (e) {
    const el = $("#hePrev");
    if (!preview && /analysis cycle is still running/i.test(e.message) && tries < 120) {  // wait for the cycle, then save
      if (el) el.innerHTML = `Waiting for the current analysis to finish${ST?.cycle_eta ? " (about " + dur(ST.cycle_eta.remaining_s) + ")" : ""}; it saves automatically…`;
      setTimeout(() => heSubmit(false, start, tries + 1), 5000); return;
    }
    if (el) el.innerHTML = `<span class="down">${esc(e.message)}</span>`; else alert(e.message);
  }
}
async function changeAccount() {
  const cur = S.experiment.account_mode;
  openModal(`<h2>Account type</h2><p class="small muted">Match your real Robinhood account. Most accounts are Instant accounts (the default); Robinhood Gold with margin investing turned on can borrow and short.</p>
    ${[["limited_margin", "<b>Instant account (Robinhood's default)</b>: sale money usable right away, no borrowing"], ["cash", "Cash account: stock sale money usable the next business day"],
       ["margin", "Margin (Robinhood Gold with margin investing on): borrow up to 2x for stocks and short sell ($2,000+)"]]
      .map(([v, l]) => `<label class="check"><input type="radio" name="acctMode" value="${v}" ${v === cur ? "checked" : ""}> <span>${l}</span></label>`).join("")}
    <div class="row"><button class="primary" onclick="saveAccount()">Save</button><button class="ghost" onclick="closeModal()">Cancel</button></div>`);
}
async function saveAccount() {
  const v = document.querySelector("input[name=acctMode]:checked")?.value;
  try { await post(`/api/experiments/${S.experiment.id}/account`, {account_mode: v}); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
function openGoal() {
  const e = S.experiment, eq = S.portfolio?.equity || e.starting_equity;
  const pct = e.target_value ? ((e.target_value / eq - 1) * 100).toFixed(1) : "5";
  openModal(`<h2>Change goal</h2><p class="small muted">Your holdings and history stay. With the Auto strategy the bot takes more risk when the goal is
      bigger or the time shorter, and less when it's easier; it adjusts from the next cycle.</p>
    <div class="grid2" style="margin:0"><div><label>Gain from today's value (${money(eq)}), %</label><input id="gPct" type="number" step="0.5" value="${pct}" oninput="goalFromPct()"></div>
      <div><label>Or target value, $</label><input id="gVal" type="number" step="1" value="${(+e.target_value || eq * 1.05).toFixed(2)}" oninput="goalPreview()"></div></div>
    <label>By date</label><input id="gDate" type="date" value="${esc(e.target_date)}" oninput="goalPreview()">
    <div id="gPrev" class="small" style="min-height:3em"></div>
    <div class="row"><button class="primary" onclick="saveGoal()">Save goal</button><button class="ghost" onclick="closeModal()">Cancel</button></div>`);
  window._goalEq = eq; goalPreview();
}
function goalFromPct() { $("#gVal").value = (window._goalEq * (1 + (+$("#gPct").value || 0) / 100)).toFixed(2); goalPreview(); }
async function goalPreview() {
  try {
    const r = await post(`/api/experiments/${S.experiment.id}/goal`, {target_value: +$("#gVal").value, target_date: $("#gDate").value, preview: true});
    const g = r.goal;
    $("#gPrev").innerHTML = `${esc(r.summary)}<br>Needs <b>${pct(g.required_daily_return)}</b> per trading day for ${g.remaining_trading_days} trading days (${esc(g.difficulty)}).`;
  } catch (err) { $("#gPrev").innerHTML = `<span class="down">${esc(err.message)}</span>`; }
}
async function saveGoal() {
  try { await post(`/api/experiments/${S.experiment.id}/goal`, {target_value: +$("#gVal").value, target_date: $("#gDate").value}); closeModal(); await refresh(); }
  catch (err) { alert(err.message); }
}
async function changePlan() {
  const body = {template: $("#planSel").value, max_trades_per_day: +$("#planTrades").value};
  try {
    const imp = await post(`/api/experiments/${S.experiment.id}/plan/preview`, body);
    const msg = `Switch to ${imp.plan.label} with ${body.max_trades_per_day} trades/day?\n\n` + (imp.conflicts.length ? "Conflicts:\n- " + imp.conflicts.join("\n- ") : "No conflicts with current positions.") + "\n\nAutomation must be paused.";
    if (!confirm(msg)) return;
    await post(`/api/experiments/${S.experiment.id}/plan`, body); await refresh();
  } catch (e) { alert(e.message); }
}

// wizard: portfolio builder ------------------------------------------------
const MIX = {stocks: {label: "Stocks", color: "#4ea8ff"}, bonds: {label: "Bonds", color: "#3ecf8e"},
             crypto: {label: "Crypto", color: "#f5a623"}, options: {label: "Options", color: "#e05dcc"},
             futures: {label: "Futures P/L", color: "#39c5cf"}, perps: {label: "Hyperliquid perp P/L", color: "#97fce4"},
             predictions: {label: "Predictions", color: "#9ccc65"},
             cash: {label: "Cash", color: "#7d8f9b"}};
const SECTIONS = [
  {asset: "stocks", title: "Stocks & stock funds", what: "stock", hint: "Company shares or stock ETFs, e.g. AAPL, NVDA, SPY, QQQ. Leveraged/inverse funds also go here: TQQQ moves about 3x the Nasdaq-100 each day, SQQQ about -3x (it rises when the market falls).", chips: ["AAPL", "MSFT", "NVDA", "SPY", "QQQ", "TQQQ", "SQQQ"], ph: "AAPL"},
  {asset: "bonds", title: "Bonds", what: "bond fund", hint: "On Robinhood you hold bonds through bond ETFs: BND (total bond market), AGG, TLT (long Treasuries), SHY (short Treasuries).", chips: ["BND", "AGG", "TLT", "SHY", "SGOV"], ph: "BND"},
  {asset: "crypto", title: "Crypto", what: "coin", hint: "Type the coin (BTC, ETH, SOL…). Crypto trades 24/7 and swings a lot more than stocks.", chips: ["BTC", "ETH", "SOL", "DOGE"], ph: "BTC"},
];
function mixBar(alloc) {
  if (!alloc) return "";
  const seg = Object.entries(alloc).filter(([, v]) => v.pct > 0.0005);
  return `<div class="mix">${seg.map(([k, v]) => `<span style="width:${(v.pct * 100).toFixed(2)}%;background:${MIX[k].color}" title="${MIX[k].label} ${(v.pct * 100).toFixed(1)}%"></span>`).join("")}</div>
    <div class="mixlegend">${Object.entries(alloc).map(([k, v]) => `<span><i style="background:${MIX[k].color}"></i>${MIX[k].label} <b>${(v.pct * 100).toFixed(0)}%</b> <span class="muted">${money(v.value)}</span></span>`).join("")}</div>`;
}
async function openWizard(profile) {
  const t = await api("/api/plans/templates");
  const p = profile?.payload;
  wiz = {step: 1, profileId: profile?.id || null, name: p?.name || "", cash: p?.cash ?? 500, mode: p?.account_mode || "limited_margin",
         holdings: (p?.holdings || []).map(h => ({asset: h.asset || "stocks", symbol: (h.symbol || "").replace(/-USD$/, ""), amount: h.amount ?? "", qty: h.qty ?? "", avg_cost: h.avg_cost ?? ""})),
         target_value: p?.target_value || 1000, targetTouched: !!p, target_date: p?.target_date || t.default_target_date,
         trades: p?.max_trades_per_day || 3, plan: p?.plan || "auto", focus: p?.focus || "crypto", preview: null};
  if (wiz.target_date < new Date().toISOString().slice(0, 10)) wiz.target_date = t.default_target_date;
  drawWizard();
}

// ------------------------------------------------------------------ portfolio picker
async function openPicker() {
  let list = [];
  try { list = await api("/api/profiles"); } catch (e) {}
  const running = S?.experiment;
  const card = p => {
    const pl = p.payload, d = p.summary.dollars_entered;
    const isRunning = running && running.notes === `profile:${p.id}`;
    return `<div class="plan" style="cursor:default"><div class="row between"><b>${esc(p.name)}</b>${isRunning ? '<span class="badge BUY">RUNNING</span>' : ""}</div>
      <div class="small">Cash ${money(pl.cash)}${p.summary.holdings.length ? " · " + p.summary.holdings.map(esc).join(", ") : ""}</div>
      <div class="small muted">Goal ${pl.target_value ? money(pl.target_value) : "none"}${pl.target_date ? " by " + esc(pl.target_date) : ""} · ${esc({crypto: "crypto-focused", balanced: "balanced", stocks: "stocks only", hyperliquid: "Hyperliquid perps"}[pl.focus || "crypto"])} · strategy ${esc(pl.plan === "auto" ? "Auto (match my goal)" : pl.plan)} · ${pl.max_trades_per_day || 3} trades/day</div>
      <div class="small muted">${p.last_run_at ? "Last run " + when(p.last_run_at) : "Never run"}</div>
      <div class="row wrap" style="margin-top:8px"><button class="primary" onclick="runProfile(${p.id})">${isRunning ? "Restart fresh" : "Start"}</button>
      <button class="ghost" onclick='editProfile(${p.id})'>Edit</button><button class="ghost" onclick="deleteProfile(${p.id})">Delete</button></div></div>`;
  };
  window._profiles = list;
  openModal(`<h2>Choose a portfolio to run</h2>
    ${running ? `<div class="good">Now running: <b>${esc(running.name)}</b>. Starting another one archives this run (its history is kept).</div>` : `<p class="muted">Nothing is running. Pick a portfolio and press Start; the bot then trades it automatically toward your goal.</p>`}
    <div class="plans">${list.map(card).join("")}
      <div class="plan" style="display:flex;align-items:center;justify-content:center;min-height:150px" onclick="openWizard()"><b>+ Build a new portfolio</b></div></div>
    <div class="row between" style="margin-top:14px"><button class="ghost" onclick="closeModal()">${running ? "Close" : "Not now"}</button></div>`);
}
function editProfile(id) { openWizard(window._profiles.find(p => p.id === id)); }
async function deleteProfile(id) {
  const p = window._profiles.find(x => x.id === id);
  if (!confirm(`Delete the saved portfolio "${p.name}"? Past runs stay in history.`)) return;
  await api("/api/profiles/" + id, {method: "DELETE"}); openPicker();
}
async function runProfile(id) {
  const p = window._profiles.find(x => x.id === id);
  if (S?.experiment && !confirm(`Start "${p.name}"? The portfolio running now will be archived (history kept).`)) return;
  openModal('<h2>Starting…</h2><p class="muted">Pricing your holdings at live prices and setting up the run.</p>');
  try {
    await post(`/api/profiles/${id}/run`); closeModal(); await refresh();
    alert(`"${p.name}" is running. The bot is analyzing it now (about 2-3 minutes; watch the status at the top), then keeps trading it automatically during market hours. Crypto is watched 24/7.`);
  } catch (e) { alert(e.message); openPicker(); }
}
async function stopPortfolio() {
  if (!confirm("Stop this portfolio? The bot stops trading it and the run is archived (history kept). You can start it again from Portfolios.")) return;
  try { await post("/api/stop"); pickerShown = false; await refresh(); } catch (e) { alert(e.message); }
}
function readRows() {
  return [...document.querySelectorAll(".hrow[data-asset]")].map(r => ({asset: r.dataset.asset,
    symbol: r.querySelector(".hs").value.trim().toUpperCase(), amount: r.querySelector(".ha").value,
    qty: r.querySelector(".hq").value, avg_cost: r.querySelector(".hc").value}));
}
function wizSave() {
  const v = id => { const el = document.getElementById(id); return el ? el.value : undefined; };
  if (wiz.step === 1) { wiz.name = v("wName"); wiz.mode = document.querySelector("input[name=wMode]:checked").value;
    wiz.focus = document.querySelector("input[name=wFocus]:checked").value; }
  if (wiz.step === 2) { wiz.cash = +v("wCash") || 0; wiz.holdings = readRows(); }
  if (wiz.step === 3) { wiz.target_value = +v("wTarget"); wiz.target_date = v("wDate"); wiz.trades = +v("wTrades"); }
}
function payload() {
  const holdings = wiz.holdings.filter(h => h.symbol).map(h => ({asset: h.asset, symbol: h.symbol,
    amount: +h.amount || null, qty: +h.qty || null, avg_cost: +h.avg_cost || null}));
  return {name: wiz.name, cash: wiz.cash, account_mode: wiz.mode, holdings, target_value: wiz.target_value,
          target_date: wiz.target_date, max_trades_per_day: wiz.trades, plan: wiz.plan, focus: wiz.focus};
}
async function wizGo(d) {
  wizSave();
  if (d > 0 && wiz.step === 2) {
    const bad = wiz.holdings.find(h => h.symbol && !(+h.amount > 0) && !(+h.qty > 0));
    if (bad) { alert(`${bad.symbol}: enter how much you own, in dollars ("Worth now") or in shares/coins.`); return; }
    if (!wiz.targetTouched) {
      try {  // default goal: 10% above the portfolio's value at live prices
        const pv = await post("/api/experiments/preview", {...payload(), target_value: null});
        wiz.target_value = Math.round(pv.starting_equity * 1.10);
      } catch (e) { alert(e.message); return; }
    }
  }
  if (d > 0 && wiz.step === 3) {
    try { wiz.preview = await post("/api/experiments/preview", payload()); } catch (e) { alert(e.message); return; }
  }
  wiz.step = Math.max(1, Math.min(4, wiz.step + d)); drawWizard();
}
function pickPlan(t) { wiz.plan = t; drawWizard(); }
function addHolding(asset, symbol = "") { wizSave(); wiz.holdings.push({asset, symbol, amount: "", qty: "", avg_cost: ""}); drawWizard(); }
function delHolding(i) { wizSave(); wiz.holdings.splice(i, 1); drawWizard(); }
function builderTotals() {
  const rows = readRows(), cash = +($("#wCash")?.value || 0);
  const alloc = {stocks: 0, bonds: 0, crypto: 0, cash};
  let unpriced = 0;
  rows.forEach(r => { if (!r.symbol) return; if (+r.amount > 0) alloc[r.asset] += +r.amount; else if (+r.qty > 0) unpriced++; });
  const total = Object.values(alloc).reduce((a, b) => a + b, 0);
  const box = $("#wTotals"); if (!box) return;
  box.innerHTML = total > 0 ? mixBar(Object.fromEntries(Object.entries(alloc).map(([k, v]) => [k, {value: v, pct: v / total}]))) +
    `<div class="small muted">About ${money(total)} so far${unpriced ? ` + ${unpriced} holding(s) entered in shares (priced on the last step)` : ""}.</div>` :
    '<div class="small muted">Your mix appears here as you type.</div>';
}
async function createExperiment(start) {
  document.querySelectorAll("#wCreate, #wSave").forEach(b => b.disabled = true);
  try {
    const saved = await post("/api/profiles", {...payload(), id: wiz.profileId});
    if (start) {
      await post(`/api/profiles/${saved.id}/run`); closeModal(); await refresh();
      alert("Saved and started. The bot is analyzing your portfolio now (about 2-3 minutes; watch the status at the top), then keeps trading it automatically toward your goal. Stocks and bonds trade 9:30 am-4:00 pm ET; crypto is watched 24/7.");
    } else { wiz = null; openPicker(); }
  } catch (e) { alert(e.message); document.querySelectorAll("#wCreate, #wSave").forEach(b => b.disabled = false); }
}
function drawWizard() {
  const w = wiz, steps = `<div class="steps">${[1, 2, 3, 4].map(i => `<span class="${i <= w.step ? "on" : ""}"></span>`).join("")}</div>`;
  let body = "";
  if (w.step === 1) body = `<h2>1 · Name your portfolio</h2>
    <p class="small muted">Your portfolio is saved so you can run it again or edit it later.</p>
    <label>Portfolio name</label><input id="wName" value="${esc(w.name)}" placeholder="e.g. My mix: stocks, bonds and crypto">
    <label>What should the bot hunt for?</label>
    <label class="check"><input type="radio" name="wFocus" value="crypto" ${w.focus === "crypto" ? "checked" : ""}> <span><b>Crypto-focused (recommended)</b>: scans every Robinhood coin and every US stock, but most picks are crypto. Keeps trading crypto 24/7, including nights and weekends.</span></label>
    <label class="check"><input type="radio" name="wFocus" value="balanced" ${w.focus === "balanced" ? "checked" : ""}> <span><b>Balanced</b>: stock and crypto movers about equally; crypto still trades 24/7.</span></label>
    <label class="check"><input type="radio" name="wFocus" value="stocks" ${w.focus === "stocks" ? "checked" : ""}> <span><b>Stocks only</b>: stock and ETF movers, trading only 9:30 am-4:00 pm ET.</span></label>
    <label class="check"><input type="radio" name="wFocus" value="hyperliquid" ${w.focus === "hyperliquid" ? "checked" : ""}> <span><b>Hyperliquid perps (simulated)</b>: the same AI analysis of every coin Hyperliquid lists, traded as 1x perpetual futures at real Hyperliquid prices, fees and hourly funding, 24/7. Starts from cash only. Paper money: nothing reaches Hyperliquid.</span></label>
    <label>Robinhood account type to simulate</label>
    <label class="check"><input type="radio" name="wMode" value="limited_margin" ${w.mode === "limited_margin" ? "checked" : ""}> <span><b>Instant account (Robinhood's default)</b>: sale money usable right away, no borrowing</span></label>
    <label class="check"><input type="radio" name="wMode" value="cash" ${w.mode === "cash" ? "checked" : ""}> Cash account (you chose to downgrade): stock sale money usable the next business day</label>
    <label class="check"><input type="radio" name="wMode" value="margin" ${w.mode === "margin" ? "checked" : ""}> <span>Margin (Robinhood Gold): borrow up to 2x for stocks and short sell (needs $2,000+; 5% interest above the first $1,000; margin calls if losses get too big). Crypto and options still need cash.</span></label>`;
  if (w.step === 2) {
    body = `<h2>2 · Build your portfolio</h2>
    <p class="small muted">Enter what you have. For each holding, type what it's <b>worth now in dollars</b> <i>or</i> how many shares/coins you have. Average cost is optional: it's used to show your profit/loss, and today's price is assumed if you leave it blank.</p>
<div class="builder"><div class="bhead"><b>Fill from Robinhood screenshots (optional)</b></div>
      <p class="small muted">Add screenshots of your Robinhood account: the list of holdings, and the page with your total if you like. The Brain's own vision model reads them (about a minute each) and code checks every number against live prices; you review it all before anything is used.</p>
      <div class="drop" ondragover="event.preventDefault();this.classList.add('over')" ondragleave="this.classList.remove('over')" ondrop="dropFiles(event, 'wizard')">
        Drop screenshots here, or <label class="linkish"><input type="file" accept="image/png,image/jpeg,image/webp" multiple style="display:none" onchange="importFiles(this.files, 'wizard')">choose files</label>
        ${S?.config?.screenshot_auto === false ? `· <button class="ghost small" onclick="importFolder('wizard')">Use new pictures in the Brain's "Shared Images" folder</button>` : ""}</div>
      ${S?.config?.screenshot_auto !== false ? '<p class="small muted">Tip: Robinhood screenshots put in the "Shared Images" folder (in Trading Bot on the Mac, or on the Brain\'s desktop) become a portfolio automatically.</p>' : ""}
      <div id="impStatus" class="small">${w.importNote || ""}</div></div>
    <div class="builder cash"><div class="bhead"><b style="color:${MIX.cash.color}">Cash</b></div>
      <label>Fake cash available to trade ($)</label><input id="wCash" type="number" min="0" step="1" value="${w.cash}" oninput="builderTotals()"></div>
    ${SECTIONS.map(sec => {
      const rows = w.holdings.map((h, i) => [h, i]).filter(([h]) => h.asset === sec.asset);
      return `<div class="builder"><div class="bhead"><b style="color:${MIX[sec.asset].color}">${sec.title}</b>
        <span class="chips">${sec.chips.map(c => `<button class="chip" onclick="addHolding('${sec.asset}','${c}')">+ ${c}</button>`).join("")}</span></div>
        <p class="small muted">${sec.hint}</p>
        ${rows.length ? `<div class="hrow hhead small muted"><span>Symbol</span><span>Worth now $</span><span>or ${sec.what === "coin" ? "coins" : "shares"}</span><span>Avg cost $ (optional)</span><span></span></div>` : ""}
        ${rows.map(([h, i]) => `<div class="hrow" data-asset="${sec.asset}"><input class="hs" value="${esc(h.symbol)}" placeholder="${sec.ph}" oninput="builderTotals()">
          <input class="ha" type="number" min="0" step="any" value="${esc(h.amount)}" placeholder="$" oninput="builderTotals()">
          <input class="hq" type="number" min="0" step="any" value="${esc(h.qty)}" placeholder="#" oninput="builderTotals()">
          <input class="hc" type="number" min="0" step="any" value="${esc(h.avg_cost)}" placeholder="optional">
          <button class="ghost" onclick="delHolding(${i})">✕</button></div>`).join("")}
        <button class="ghost small" onclick="addHolding('${sec.asset}')">+ Add a ${sec.what}</button></div>`;
    }).join("")}
    <div class="builder"><div class="bhead"><b>Your mix</b></div><div id="wTotals"></div></div>`;
  }
  if (w.step === 3) body = `<h2>3 · Goal and discipline</h2>
    <label>Target total value ($) <span class="muted">(defaults to 10% above your portfolio)</span></label><input id="wTarget" type="number" min="1" value="${w.target_value}" oninput="wiz.targetTouched=true">
    <label>Target date</label><input id="wDate" type="date" value="${w.target_date}">
    <label>Maximum trades per day (your personal rule; stop-losses are exempt)</label><input id="wTrades" type="number" min="1" max="20" value="${w.trades}">
    <p class="small muted">The next screen shows what this goal requires per trading day. Robinhood no longer limits day trades, so this cap is yours.</p>`;
  if (w.step === 4) {
    const p = w.preview;
    body = `<h2>4 · Check your portfolio, pick a style, start</h2>
      <div class="good">Total <b>${money(p.starting_equity)}</b> (priced ${when(p.priced_at)}). ${esc(p.goal_sentence)}</div>
      ${mixBar(p.allocation)}
      ${p.holdings.length ? `<div class="tablewrap"><table class="small"><tr><th>Holding</th><th>Type</th><th class="num">Amount</th><th class="num">Price now</th><th class="num">Worth</th></tr>
        ${p.holdings.map(h => `<tr><td><b>${esc(h.symbol)}</b> <span class="muted">${esc(h.name || "")}</span></td><td style="color:${MIX[h.asset_class].color}">${MIX[h.asset_class].label}</td>
        <td class="num">${(+h.qty).toFixed(h.asset_class === "crypto" ? 6 : 4)}</td><td class="num">${money(h.mark)}</td><td class="num">${money(h.value)}</td></tr>`).join("")}</table></div>` : ""}
      ${p.warnings.map(x => `<div class="warn">${esc(x)}</div>`).join("")}
      <h3>Pick a strategy</h3>
      <div class="plan ${w.plan === "auto" ? "sel" : ""}" onclick="pickPlan('auto')" style="margin-bottom:12px"><b>Auto: match my goal (recommended)</b>
        <p class="small">The bot picks how aggressive to be from how fast your goal needs the account to grow.
        ${p.auto_reason ? "<br><b>For this goal:</b> " + esc(p.auto_reason) : ""}</p></div>
      <div class="plans">${p.all_plans.map(pl => planCard({...pl, params: {...pl.params, max_trades_per_day: w.trades || pl.params.max_trades_per_day}}, true, pl.template === w.plan)).join("")}</div>
      <p class="small muted">Only one strategy trades. Hard safety limits (stop-losses, daily loss breaker, position sizes) always apply, so an extreme goal may be missed rather than chased.</p>`;
  }
  const nav = `<div class="row between" style="margin-top:14px"><button class="ghost" onclick="${w.step === 1 ? "closeModal()" : "wizGo(-1)"}">${w.step === 1 ? "Cancel" : "Back"}</button>
    ${w.step < 4 ? `<button class="primary" onclick="wizGo(1)">Next</button>` : `<div class="row"><button id="wSave" class="ghost" onclick="createExperiment(false)">Save for later</button><button id="wCreate" class="primary big" onclick="createExperiment(true)">Save and start</button></div>`}</div>`;
  openModal(steps + body + nav);
  if (w.step === 2) builderTotals();
}

// ------------------------------------------------------------------ trade ticket (your own orders)
let T = null;
function openTrade(pre = {}) {
  if (!S?.experiment) { alert("Start a portfolio first (Portfolios button)."); return; }
  T = {tab: pre.tab || "trade", asset: pre.asset || (pre.symbol?.endsWith("-USD") ? "crypto" : "stocks"), symbol: (pre.symbol || "").replace(/-USD$/, ""),
       side: pre.side || "BUY", mode: pre.side === "SELL" ? "qty" : "amount", amount: pre.amount || "", qty: pre.qty || "", type: "market",
       limit: "", stop: "", trail: "", tif: "gfd", q: null, right: "C", contracts: 1, oq: null, freq: "weekly"};
  drawTrade(); if (T.symbol) tradeQuote();
}
function tSave() {
  document.querySelectorAll("[data-t]").forEach(el => { T[el.dataset.t] = el.type === "radio" ? (el.checked ? el.value : T[el.dataset.t]) : el.value; });
  T.symbol = (T.symbol || "").trim().toUpperCase().replace(/-USD$/, "");
}
async function tradeQuote() {
  tSave(); if (!T.symbol) return;
  try { T.q = await api(`/api/quote/${encodeURIComponent(T.symbol)}?asset=${T.asset}`); } catch (e) { T.q = {error: e.message}; }
  drawTrade();
}
function tRedraw() { tSave(); drawTrade(); }
function drawTrade() {
  const tab = (id, label) => `<button class="${T.tab === id ? "primary" : "ghost"} small" onclick="T.tab='${id}';tRedraw()">${label}</button>`;
  const q = T.q, held = (S.portfolio?.positions || []).filter(p => p.asset_class !== "options");
  const qline = !q ? "" : q.error ? `<div class="warn">${esc(q.error)}</div>` :
    `<div class="good"><b>${esc(q.symbol)}</b> ${esc(q.name || "")}: <b>${money(q.price)}</b>${q.change_24h_pct != null ? ` · 24h ${(+q.change_24h_pct).toFixed(1)}%` : ""} <span class="small muted">(${esc(q.source || "")}, ${ago(q.quote_ts)})</span></div>`;
  let body = "";
  if (T.tab === "trade") {
    const needLimit = ["limit", "stop_limit"].includes(T.type), needStop = ["stop", "stop_limit"].includes(T.type);
    body = `<div class="row wrap"><label class="check"><input type="radio" name="tAsset" data-t="asset" value="stocks" ${T.asset === "stocks" ? "checked" : ""} onchange="tRedraw()"> Stock / ETF</label>
      <label class="check"><input type="radio" name="tAsset" data-t="asset" value="crypto" ${T.asset === "crypto" ? "checked" : ""} onchange="tRedraw()"> Crypto</label></div>
      <label>Symbol ${T.asset === "crypto" ? "(e.g. BTC, ETH, SOL)" : "(e.g. AAPL, SPY)"}</label>
      <div class="row"><input data-t="symbol" value="${esc(T.symbol)}" placeholder="${T.asset === "crypto" ? "BTC" : "AAPL"}" onchange="tradeQuote()"><button class="ghost" onclick="tradeQuote()">Quote</button></div>
      ${held.length ? `<div class="chips small">You own: ${held.map(p => `<button class="chip" onclick="T.symbol='${p.symbol.replace(/-USD$/, "")}';T.asset='${p.symbol.endsWith("-USD") ? "crypto" : "stocks"}';T.side='SELL';T.mode='qty';T.qty='${(+p.qty).toFixed(6)}';tradeQuote()">${esc(p.symbol)}</button>`).join("")}</div>` : ""}
      ${qline}
      <div class="row wrap">${[["BUY", "Buy"], ["SELL", "Sell"], ...(S.experiment.account_mode === "margin" && T.asset === "stocks" ? [["SHORT", "Short"], ["COVER", "Buy to cover"]] : [])].map(([v, l]) =>
        `<label class="check"><input type="radio" name="tSide" data-t="side" value="${v}" ${T.side === v ? "checked" : ""} onchange="tRedraw()"> ${l}</label>`).join("")}</div>
      ${T.side === "SHORT" ? '<div class="warn">Short selling: you sell borrowed shares and profit if the price falls. If it rises, losses have no limit. Borrow fee ~0.5%/year.</div>' : ""}
      <label>Order type</label><select data-t="type" onchange="tRedraw()">${[["market", "Market: fill now at the current price"], ["limit", "Limit: only at my price or better"],
        ["stop", "Stop: becomes a market order when the price hits the stop"], ["stop_limit", "Stop-limit: becomes a limit order when the stop is hit"],
        ...(T.side === "SELL" ? [["trailing_stop", "Trailing stop: sell if it drops X% from its peak"]] : [])].map(([v, l]) => `<option value="${v}" ${T.type === v ? "selected" : ""}>${l}</option>`).join("")}</select>
      <div class="row wrap"><label class="check"><input type="radio" name="tMode" data-t="mode" value="amount" ${T.mode === "amount" ? "checked" : ""} onchange="tRedraw()"> Dollars</label>
        <label class="check"><input type="radio" name="tMode" data-t="mode" value="qty" ${T.mode === "qty" ? "checked" : ""} onchange="tRedraw()"> ${T.asset === "crypto" ? "Coins" : "Shares"}</label></div>
      ${T.mode === "amount" ? `<input data-t="amount" type="number" min="1" step="any" placeholder="$ amount" value="${esc(T.amount)}">` : `<input data-t="qty" type="number" min="0" step="any" placeholder="quantity" value="${esc(T.qty)}">`}
      ${needLimit ? `<label>Limit price ($)</label><input data-t="limit" type="number" step="any" value="${esc(T.limit)}">` : ""}
      ${needStop ? `<label>Stop price ($)</label><input data-t="stop" type="number" step="any" value="${esc(T.stop)}">` : ""}
      ${T.type === "trailing_stop" ? `<label>Trail (%)</label><input data-t="trail" type="number" step="any" min="0.5" max="49" value="${esc(T.trail || 5)}">` : ""}
      ${T.type !== "market" ? `<label>Good for</label><select data-t="tif"><option value="gfd" ${T.tif === "gfd" ? "selected" : ""}>Today only (good for day)</option><option value="gtc" ${T.tif === "gtc" ? "selected" : ""}>Until canceled</option></select>` : ""}
      <p class="small muted">Your orders follow Robinhood's rules (market hours for stocks, 24/7 for crypto, settled cash, $1 minimum) and don't use up the bot's daily trade limit.</p>
      <button class="primary big" onclick="submitTrade()">Review and place order</button>`;
  } else if (T.tab === "options") {
    const oq = T.oq;
    body = `<label>Stock or ETF</label><div class="row"><input data-t="symbol" value="${esc(T.symbol)}" placeholder="SPY"><button class="ghost" onclick="previewOption()">Price it</button></div>
      <div class="row wrap"><label class="check"><input type="radio" name="tRight" data-t="right" value="C" ${T.right === "C" ? "checked" : ""}> Call (profits if it goes up)</label>
        <label class="check"><input type="radio" name="tRight" data-t="right" value="P" ${T.right === "P" ? "checked" : ""}> Put (profits if it goes down)</label></div>
      ${oq ? `<div class="good"><b>${esc(oq.describe)}</b><br>Ask ${money(oq.ask)} per share = <b>${money(oq.contract_cost)} per contract</b> (x100 shares) ·
        delta ${oq.delta} · loses about ${money(Math.abs(oq.theta_day) * 100)}/day to time decay per contract ·
        breakeven at expiry ${money(oq.right === "C" ? oq.strike + oq.ask : oq.strike - oq.ask)}<br><span class="small muted">${esc(oq.source)}. Options are whole contracts; the most you can lose is what you pay.</span></div>
        <label>Contracts</label><input data-t="contracts" type="number" min="1" step="1" value="${esc(T.contracts)}">
        <button class="primary big" onclick="buyOption()">Buy ${T.right === "C" ? "call" : "put"}</button>` : ""}
      ${(S.portfolio?.positions || []).filter(p => p.asset_class === "options").map(p => `<div class="row between dec" style="cursor:default"><span>${esc(p.name || p.symbol)} · ${(+p.qty).toFixed(0)} ctr · ${money(p.value)} (<span class="${cls(p.pnl)}">${pct(p.pnl_pct)}</span>)</span><button class="stop small" onclick="closeOption('${esc(p.symbol)}')">Close</button></div>`).join("")}`;
  } else {
    body = `<div class="row wrap"><label class="check"><input type="radio" name="tAsset" data-t="asset" value="stocks" ${T.asset === "stocks" ? "checked" : ""}> Stock / ETF</label>
      <label class="check"><input type="radio" name="tAsset" data-t="asset" value="crypto" ${T.asset === "crypto" ? "checked" : ""}> Crypto</label></div>
      <label>Symbol</label><input data-t="symbol" value="${esc(T.symbol)}" placeholder="SPY or BTC">
      <label>Amount each time ($)</label><input data-t="amount" type="number" min="1" step="any" value="${esc(T.amount)}">
      <label>How often</label><select data-t="freq">${["daily", "weekly", "biweekly", "monthly"].map(f => `<option ${T.freq === f ? "selected" : ""}>${f}</option>`).join("")}</select>
      <p class="small muted">Buys at the next market open (crypto: right away) and then on schedule. Pause or delete it in the Trades tab.</p>
      <button class="primary big" onclick="addRecurring()">Start recurring buy</button>`;
  }
  if (T.tab === "futures") body = futuresBody();
  if (T.tab === "perps") body = perpsBody();
  if (T.tab === "predictions") body = predictionsBody();
  openModal(`<h2>Trade</h2><div class="row wrap" style="margin-bottom:10px">${tab("trade", "Buy / sell")}${tab("options", "Options")}${tab("futures", "Futures")}${tab("perps", "Hyperliquid")}${tab("predictions", "Predictions")}${tab("recurring", "Recurring")}</div>${body}`);
  if (T.tab === "futures" && !T.fut) loadFutures();
  if (T.tab === "perps" && !T.perp) loadPerps();
  if (T.tab === "predictions" && !T.pm) loadPredictions();
}
async function loadFutures() {
  try { T.fut = await api("/api/futures/contracts"); } catch (e) { T.fut = {error: e.message}; }
  if (T && T.tab === "futures") drawTrade();
}
function futuresBody() {
  const f = T.fut;
  if (!f) return '<p class="muted">Loading live futures prices…</p>';
  if (f.error) return `<div class="warn">${esc(f.error)}</div>`;
  T.fsym = T.fsym || "/MES"; T.fside = T.fside || "BUY"; T.fn = T.fn || 1;
  const c = f.contracts.find(x => x.symbol === T.fsym) || f.contracts[0];
  const held = (S.portfolio?.positions || []).filter(p => p.asset_class === "futures");
  return `${f.session_open ? "" : '<div class="warn">The futures market is closed right now (CME: Sunday 6 pm to Friday 5 pm ET, with a 5-6 pm daily break).</div>'}
    <label>Contract</label><select onchange="T.fsym=this.value;drawTrade()">${f.contracts.map(x => `<option value="${x.symbol}" ${x.symbol === c.symbol ? "selected" : ""}>${esc(x.symbol)} · ${esc(x.name)} · ${x.price ? x.price.toLocaleString() : "no price"}</option>`).join("")}</select>
    <div class="good small">${esc(c.name)}: price ${c.price?.toLocaleString()} ${c.change_pct != null ? `(${c.change_pct > 0 ? "+" : ""}${c.change_pct}% today)` : ""}<br>
      One contract controls <b>${money(c.notional)}</b> but needs only about <b>${money(c.margin)}</b> of margin, so gains and losses are leveraged.
      Every 1-point move = ${money(c.multiplier)} per contract. Fees ${money(c.fees_per_side)} per contract each way.</div>
    <div class="row wrap"><label class="check"><input type="radio" name="fside" ${T.fside === "BUY" ? "checked" : ""} onclick="T.fside='BUY'"> Long (profit if it rises)</label>
      <label class="check"><input type="radio" name="fside" ${T.fside === "SHORT" ? "checked" : ""} onclick="T.fside='SHORT'"> Short (profit if it falls)</label></div>
    <label>Contracts</label><input type="number" min="1" step="1" value="${T.fn}" onchange="T.fn=+this.value">
    <button class="primary big" onclick="submitFuture()">Place futures order</button>
    ${held.map(p => `<div class="row between dec" style="cursor:default"><span>${esc(p.symbol)} ${p.qty > 0 ? "long" : "short"} ${Math.abs(p.qty)} ctr · open P/L <span class="${cls(p.pnl)}">${money(p.pnl)}</span></span>
      <button class="stop small" onclick="closeFuture('${esc(p.symbol)}', ${p.qty})">Close</button></div>`).join("")}
    <p class="small muted">${esc(f.note)}</p>`;
}
async function submitFuture() {
  const c = T.fut.contracts.find(x => x.symbol === T.fsym);
  if (!confirm(`${T.fside === "BUY" ? "Buy (long)" : "Sell short"} ${T.fn} x ${T.fsym} (${c.name})? Margin ~${money(c.margin * T.fn)}. Paper money only.`)) return;
  try { const r = await post("/api/futures/order", {symbol: T.fsym, side: T.fside, contracts: T.fn}); alert(r.message); if (r.status === "FILLED") { closeModal(); await refresh(); } }
  catch (e) { alert(e.message); }
}
async function closeFuture(symbol, qty) {
  if (!confirm(`Close your ${symbol} position at the market?`)) return;
  try { const r = await post("/api/futures/order", {symbol, side: qty > 0 ? "SELL" : "COVER"}); alert(r.message); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
async function loadPerps() {
  try { T.perp = await api("/api/perps/markets"); } catch (e) { T.perp = {error: e.message}; }
  if (T && T.tab === "perps") drawTrade();
}
function perpsBody() {
  const f = T.perp;
  if (!f) return '<p class="muted">Loading live Hyperliquid prices…</p>';
  if (f.error) return `<div class="warn">${esc(f.error)}</div>`;
  T.psym = T.psym || "HL:BTC"; T.pside = T.pside || "BUY"; T.pamt = T.pamt || 100; T.plev = T.plev || 1;
  const m = f.markets.find(x => x.symbol === T.psym) || f.markets[0];
  T.plev = Math.min(T.plev, m.max_leverage);
  const held = (S.portfolio?.positions || []).filter(p => p.asset_class === "perps");
  return `<label>Perp</label><select onchange="T.psym=this.value;drawTrade()">${f.markets.map(x => `<option value="${x.symbol}" ${x.symbol === m.symbol ? "selected" : ""}>${esc(x.coin)} · ${x.price ? (+x.price).toLocaleString() : "no price"}</option>`).join("")}</select>
    <div class="good small">${esc(m.coin)} perp ${(+m.price).toLocaleString()} ${m.change_pct != null ? `(${m.change_pct > 0 ? "+" : ""}${m.change_pct}% in 24 h)` : ""}<br>
      Funding ${m.funding_apr_pct != null ? `<b>${m.funding_apr_pct > 0 ? "+" : ""}${m.funding_apr_pct}% a year</b> (${m.funding_apr_pct > 0 ? "longs pay shorts" : "shorts pay longs"}, charged every hour)` : "unknown"}.
      Fee ${f.fee_pct.toFixed(3)}% each way; minimum order ${money(f.min_order_usd)}. Up to ${m.max_leverage}x here.</div>
    <div class="row wrap"><label class="check"><input type="radio" name="pside" ${T.pside === "BUY" ? "checked" : ""} onclick="T.pside='BUY'"> Long (profit if it rises)</label>
      <label class="check"><input type="radio" name="pside" ${T.pside === "SHORT" ? "checked" : ""} onclick="T.pside='SHORT'"> Short (profit if it falls)</label></div>
    <label>Position size ($ notional)</label><input type="number" min="10" step="any" value="${T.pamt}" onchange="T.pamt=+this.value">
    <label>Leverage</label><input type="number" min="1" max="${m.max_leverage}" step="1" value="${T.plev}" onchange="T.plev=+this.value">
    <p class="small muted">Margin set aside: ${money(T.pamt / T.plev)}. At ${T.plev}x a ${(100 / T.plev).toFixed(0)}% move against you wipes out the margin (liquidation comes a little before that).</p>
    <button class="primary big" onclick="submitPerp()">Place Hyperliquid order</button>
    ${held.map(p => `<div class="row between dec" style="cursor:default"><span>${esc(p.symbol)} ${p.qty > 0 ? "long" : "short"} ${Math.abs(p.qty)} · ${p.leverage}x · open P/L <span class="${cls(p.pnl)}">${money(p.pnl)}</span></span>
      <button class="stop small" onclick="closePerp('${esc(p.symbol)}', ${p.qty})">Close</button></div>`).join("")}
    <p class="small muted">${esc(f.note)}</p>`;
}
async function submitPerp() {
  if (!confirm(`${T.pside === "BUY" ? "Go long" : "Go short"} ${money(T.pamt)} of ${T.psym} at ${T.plev}x? Paper money only.`)) return;
  try { const r = await post("/api/perps/order", {symbol: T.psym, side: T.pside, amount: T.pamt, leverage: T.plev}); alert(r.message); if (r.status === "FILLED") { closeModal(); await refresh(); } }
  catch (e) { alert(e.message); }
}
async function closePerp(symbol, qty) {
  if (!confirm(`Close your ${symbol} position at the market?`)) return;
  try { const r = await post("/api/perps/order", {symbol, side: qty > 0 ? "SELL" : "COVER"}); alert(r.message); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
async function loadPredictions(q) {
  T.pm = {loading: true};
  try { T.pm = await api("/api/predictions/markets" + (q ? "?q=" + encodeURIComponent(q) : "")); T.pmq = q || ""; } catch (e) { T.pm = {error: e.message}; }
  if (T && T.tab === "predictions") drawTrade();
}
function predictionsBody() {
  const pm = T.pm, held = (S.portfolio?.positions || []).filter(p => p.asset_class === "predictions");
  const head = `<div class="row"><input id="pmq" placeholder="Search events (e.g. Fed, Bitcoin, election)" value="${esc(T.pmq || "")}"
      onkeydown="if(event.key==='Enter')loadPredictions(this.value)"><button class="ghost" onclick="loadPredictions(document.getElementById('pmq').value)">Search</button></div>
    <p class="small muted">Buy YES or NO on real Kalshi markets (what Robinhood's prediction markets use). A contract pays $1.00 if you're right and $0 if not; its price is roughly the market's probability. Fees $0.02 per contract each way. The bot doesn't trade these; they're for you.</p>`;
  const mine = held.map(p => `<div class="row between dec" style="cursor:default"><span>${esc(p.name || p.symbol)} · ${(+p.qty).toFixed(0)} @ ${money(p.avg_cost)} · worth ${money(p.value)}</span>
      <button class="stop small" onclick="sellPrediction('${esc(p.symbol)}')">Sell</button></div>`).join("");
  if (!pm || pm.loading) return head + '<p class="muted">Loading markets…</p>' + mine;
  if (pm.error) return head + `<div class="warn">${esc(pm.error)}</div>` + mine;
  return head + (mine ? `<h3>Your contracts</h3>${mine}` : "") + `<div class="log">${pm.markets.map(m => `<div class="dec" style="cursor:default">
      <b>${esc(m.title)}</b>${m.choice ? ` <span class="muted">· ${esc(m.choice)}</span>` : ""}<div class="small muted">24h volume ${Math.round(m.volume_24h).toLocaleString()} · closes ${when(m.close_time)}</div>
      <div class="row wrap" style="margin-top:6px"><input type="number" min="1" step="1" value="10" style="width:80px" id="n_${esc(m.ticker)}">
      <button class="small go" onclick="buyPrediction('${esc(m.ticker)}','YES')">Yes ${money(m.yes_ask)}</button>
      <button class="small stop" onclick="buyPrediction('${esc(m.ticker)}','NO')">No ${money(m.no_ask)}</button></div></div>`).join("") || '<p class="muted">No markets found.</p>'}</div>`;
}
async function buyPrediction(ticker, side) {
  const n = +document.getElementById("n_" + ticker).value || 1, m = T.pm.markets.find(x => x.ticker === ticker);
  const price = side === "YES" ? m.yes_ask : m.no_ask;
  if (!confirm(`Buy ${n} ${side} on "${m.title}${m.choice ? " - " + m.choice : ""}" at ${money(price)} each (${money(n * price)} + ${money(n * 0.02)} fees)? Pays ${money(n)} if ${side} wins.`)) return;
  try { const r = await post("/api/predictions/order", {ticker, side, contracts: n}); alert(r.message); if (r.status === "FILLED") { closeModal(); await refresh(); } } catch (e) { alert(e.message); }
}
async function sellPrediction(symbol) {
  if (!confirm("Sell these contracts at the current bid?")) return;
  try { const r = await post("/api/predictions/order", {symbol, action: "SELL"}); alert(r.message); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
async function submitTrade() {
  tSave();
  const o = {symbol: T.symbol, asset: T.asset, side: T.side, order_type: T.type, time_in_force: T.tif,
             amount: T.mode === "amount" ? +T.amount : null, qty: T.mode === "qty" ? +T.qty : null,
             limit_price: +T.limit || null, stop_price: +T.stop || null, trail_pct: +T.trail || (T.type === "trailing_stop" ? 5 : null)};
  const what = `${["BUY", "COVER"].includes(o.side) ? "Buy" : "Sell"} ${o.amount ? money(o.amount) + " of" : o.qty + (T.asset === "crypto" ? " coins of" : " shares of")} ${o.symbol}` +
               (o.order_type === "market" ? " at the market price" : ` (${o.order_type.replace("_", "-")}${o.limit_price ? " limit " + money(o.limit_price) : ""}${o.stop_price ? " stop " + money(o.stop_price) : ""}${o.order_type === "trailing_stop" ? " trail " + o.trail_pct + "%" : ""})`);
  if (!confirm(what.replace(/^Buy (.*) at/, o.side === "COVER" ? "Buy to cover $1 at" : "Buy $1 at").replace(/^Sell/, o.side === "SHORT" ? "Short" : "Sell") + "?\n\nPaper money only.")) return;
  try { const r = await post("/api/orders", o); alert(r.message || r.status); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
async function previewOption() {
  tSave();
  try { T.oq = await post("/api/options/preview", {underlying: T.symbol, right: T.right}); } catch (e) { alert(e.message); T.oq = null; }
  drawTrade();
}
async function buyOption() {
  tSave();
  if (!confirm(`Buy ${T.contracts} x ${T.oq.describe} for about ${money(T.oq.contract_cost * T.contracts)}? Paper money only.`)) return;
  try { const r = await post("/api/options/order", {side: "BUY", underlying: T.symbol, right: T.right, contracts: +T.contracts}); alert(r.message); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
async function closeOption(symbol) {
  if (!confirm("Sell to close this option at the current bid?")) return;
  try { const r = await post("/api/options/order", {side: "SELL", symbol}); alert(r.message); closeModal(); await refresh(); } catch (e) { alert(e.message); }
}
async function addRecurring() {
  tSave();
  try { await post("/api/recurring", {symbol: T.symbol, asset: T.asset, amount: +T.amount, frequency: T.freq}); closeModal(); tab = "trades"; await refresh(); loadOrdersPanels(); }
  catch (e) { alert(e.message); }
}
async function loadOrdersPanels() {
  try {
    const [open, rec] = await Promise.all([api("/api/orders/open"), api("/api/recurring")]);
    $("#openOrders").innerHTML = open.length ? open.map(o => `<div class="row between dec" style="cursor:default"><div><span class="badge ${o.side}">${o.side}</span> <b>${esc(o.symbol)}</b>
      <div class="small">${esc(o.reason)}${o.order_type === "trailing_stop" && o.peak_price ? ` · peak ${money(o.peak_price)}` : ""} · ${o.requested_amount ? money(o.requested_amount) : (o.requested_qty ? o.requested_qty + " units" : "whole position")}</div>
      <div class="small muted">${o.time_in_force === "gtc" ? "Until canceled" : "Today only"}</div></div><button class="ghost small" onclick="cancelOrder(${o.id})">Cancel</button></div>`).join("")
      : '<p class="small muted">No open orders. Limit, stop and trailing-stop orders you place wait here until they trigger.</p>';
    $("#recurringList").innerHTML = rec.length ? rec.map(r => `<div class="row between dec" style="cursor:default"><div><b>${esc(r.symbol)}</b> ${money(r.amount)} ${esc(r.frequency)}
      <div class="small muted">${r.active ? "Next " + esc(r.next_run) : "Paused"}${r.last_result ? " · last: " + esc(r.last_result.slice(0, 60)) : ""}</div></div>
      <div class="row"><button class="ghost small" onclick="toggleRecurring(${r.id})">${r.active ? "Pause" : "Resume"}</button><button class="ghost small" onclick="deleteRecurring(${r.id})">Delete</button></div></div>`).join("")
      : '<p class="small muted">No recurring buys.</p>';
  } catch (e) {}
}
async function cancelOrder(id) { try { await post(`/api/orders/${id}/cancel`); loadOrdersPanels(); } catch (e) { alert(e.message); } }
async function toggleRecurring(id) { await post(`/api/recurring/${id}/toggle`); loadOrdersPanels(); }
async function deleteRecurring(id) { if (confirm("Delete this recurring buy?")) { await api(`/api/recurring/${id}`, {method: "DELETE"}); loadOrdersPanels(); } }

// ------------------------------------------------------------------ daily trades + daily analysis
async function loadDailyTrades() {
  let d;
  try { d = await api("/api/daily/trades"); } catch (e) { $("#dailyTrades").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  $("#dtNote").textContent = d.note + (d.cash_hurdle_pct != null ? ` Cash earns about ${d.cash_hurdle_pct}% over the same 5 days, so that's the bar to beat.` : "");
  const card = (t, i) => `<div class="step"><div class="row between wrap"><div><b>${i + 1}. ${t.direction === "long" ? "Buy" : "Sell short / bet against"} ${esc(t.symbol)}</b>
      <span class="muted small">${esc(t.name || "")}</span></div>
      <div class="small"><span class="${cls(t.ev_pct)}"><b>${t.ev_pct != null ? (t.ev_pct > 0 ? "+" : "") + t.ev_pct.toFixed(2) + "%" : "-"}</b> expected</span>
      · ${t.p_target != null ? Math.round(t.p_target * 100) + "% chance of target" : ""}${t.low_confidence ? " (few samples)" : ""}</div></div>
    <div class="small"><b>Entry:</b> ${esc(t.entry)} · <b>When:</b> ${esc(t.when)}</div>
    <div class="small"><b>Hold:</b> ${esc(t.hold)} · <b>Target</b> ${money(t.target)} · <b>Stop</b> ${money(t.stop)} · reward:risk ${t.reward_to_risk}</div>
    <div class="small"><b>Suggested size:</b> ${t.size_pct != null ? t.size_pct + "% of the account (half-Kelly, capped at your plan's maximum)" : "-"}${t.low_confidence ? ' · <span class="down">too few past examples to trade</span>' : ""} · <b>Best way to play:</b> ${esc(t.best_way)}
      ${Object.keys(t.ways || {}).length > 1 ? `<span class="muted">(${Object.entries(t.ways).map(([k, v]) => `${esc(k)} ${v != null ? v + "%" : "-"}`).join(", ")})</span>` : ""}</div>
    <div class="small muted">Technicals: ${esc(t.technicals || "-")} (${esc(t.regime || "")})${t.chart_read ? " · chart looks " + esc(t.chart_read) : ""}
      ${t.bot ? ` · <b>The bot:</b> ${esc(t.bot.action)} → ${esc(t.bot.status || "")}` : ""} · as of ${when(t.as_of)}</div>
    ${t.not_tradable_because ? `<div class="small"><b>Not a trade yet:</b> ${esc(t.not_tradable_because)}</div>` : ""}</div>`;
  $("#dailyTrades").innerHTML = (d.trades.length ? d.trades.map(card).join("") :
      '<p class="muted">No setups beat holding cash yet today. The bot keeps looking every cycle; sometimes the best trade is no trade.</p>') +
    (d.watch?.length ? `<h3>Watching (not a trade yet)</h3>${d.watch.map(card).join("")}` : "");
}
async function loadTop() {
  let d;
  try { d = await api("/api/top-trades"); } catch (e) { $("#ttList").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const a = d.account || {};
  $("#ttStatus").textContent = d.refreshing ? "Refreshing the coin analysis…" : d.crypto_report_at ? `Coins analyzed ${ago(d.crypto_report_at)}` : "";
  if (d.refreshing) setTimeout(() => { if (tab === "toptrades") loadTop(); }, 8000);
  $("#ttAccount").innerHTML = a.equity == null ? "" : `Portfolio ${money(a.equity)} · buying power <b>${money(a.buying_power)}</b> · positions ${a.positions} of ${a.max_positions}
    (${a.slots_free ? a.slots_free + " free" : "<b>none free</b>"}) · max ${(a.max_position_pct * 100).toFixed(0)}% per position` +
    (d.make_room?.length && (!a.slots_free || a.buying_power < 5) ? `<br>To make room, the weakest holdings are: ${d.make_room.map(m => `<b>${esc(m.symbol.replace("-USD", ""))}</b> (${money(m.value)}${m.ev_pct != null ? ", expected " + (m.ev_pct > 0 ? "+" : "") + m.ev_pct + "%" : ""})`).join(", ")}.` : "");
  const card = (t, i) => `<div class="card"><div class="row between wrap"><div><span class="muted">#${i + 1}</span> <span class="badge ${t.action === "BUY" ? "BUY" : "SELL"}">${esc(t.action)}</span>
        <b style="font-size:1.15em">${esc(t.symbol.replace("-USD", ""))}</b> <span class="muted">${esc(t.name || "")}</span>${t.held ? ' <span class="badge HOLD">you hold it</span>' : ""}</div>
      <div class="row">${t.can_do_now ? '<span class="badge BUY">can do now</span>' : '<span class="badge HOLD">not yet</span>'}
        <button class="primary small" onclick="${t.futures_contract ? `openTrade({tab:'futures'})` : `openTrade({symbol:'${esc(t.symbol)}',side:'${t.action === "BUY" ? "BUY" : "SHORT"}',amount:'${t.suggested_dollars}'})`}">Trade${t.futures_contract ? " " + esc(t.futures_contract) : ""}</button></div></div>
    <div class="grid2" style="margin:8px 0 0"><div class="small">
        <div><b>Put in:</b> about ${money(t.suggested_dollars)} <span class="muted">(half-Kelly, capped at your plan's max)</span></div>
        <div><b>Price</b> ${t.price != null ? (t.price >= 1 ? money(t.price) : "$" + (+t.price).toPrecision(4)) : "—"} → <b>target</b> ${(+t.target).toPrecision(5)} · <b>stop</b> ${(+t.stop).toPrecision(5)}</div>
        <div><b>Odds:</b> target first ${(t.p_target * 100).toFixed(0)}%, stop first ${(t.p_stop * 100).toFixed(0)}% · <b>expected</b> ${p2(t.ev_pct)} after costs (${t.samples} past examples)</div></div>
      <div class="small"><div><b>Enter:</b> ${esc(t.entry)}</div><div><b>When:</b> ${esc(t.when)}</div><div><b>Hold:</b> ${esc(t.hold)}</div>
        <div class="muted">Technicals ${esc(t.technicals || "-")} (${esc(t.regime || "")}) · from ${esc(t.source)}, ${ago(t.as_of)}</div></div></div>
    ${t.why?.length ? `<div class="small" style="margin-top:6px"><b>Why:</b> ${t.why.map(esc).join("; ")}${t.strength === "strong" ? ' <span class="badge BUY">strong</span>' : ""}</div>` : ""}
    ${t.blockers.length ? `<div class="small" style="margin-top:4px"><b>In the way:</b> ${t.blockers.map(esc).join("; ")}</div>` : ""}</div>`;
  $("#ttList").innerHTML = d.trades.length ? d.trades.map(card).join("") :
    '<div class="card"><p class="muted">Nothing beats holding cash with enough history behind it right now. That is a normal answer; check back after the next update.</p></div>';
  $("#ttSells").innerHTML = d.sells.length ? d.sells.map(s => `<div class="row between small" style="padding:6px 0;border-top:1px solid var(--line)"><span><b>${esc(s.symbol.replace("-USD", ""))}</b>
      ${s.held_value != null ? money(s.held_value) : ""} · ${esc((s.why || []).join("; "))}</span>
      <button class="ghost small" onclick="openTrade({symbol:'${esc(s.symbol)}',side:'SELL'})">Sell</button></div>`).join("")
    : '<p class="muted small">None of your holdings has a sell signal right now.</p>';
}
async function loadHoldTimes() {
  let d;
  try { d = await api("/api/hold-times"); } catch (e) { $("#htBoard").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const px = v => v == null ? "—" : v >= 1 ? money(v) : "$" + (+v).toPrecision(4);
  const tkr = s => esc(s.replace("-USD", ""));
  $("#htNote").textContent = d.note + (d.crypto_report_at ? ` Coins analyzed ${ago(d.crypto_report_at)}.` : "");
  $("#htMine").innerHTML = d.holdings.length ? `<div style="overflow-x:auto"><table><tr><th>Holding</th><th>Value</th><th>Price</th><th>Plan</th><th>Held until</th><th>Target</th><th>Stop-loss</th></tr>` +
    d.holdings.map(h => `<tr><td><b>${tkr(h.symbol)}</b></td><td>${money(h.value)}</td><td>${px(h.price)}</td><td>${h.hold_days ? h.hold_days + " days" : "—"}</td>
      <td>${h.hold_until ? when(h.hold_until) : "—"}</td><td>${px(h.target)}</td><td>${px(h.stop)}</td></tr>`).join("") + "</table></div>"
    : '<p class="muted small">No holdings.</p>';
  const table = (rows, short) => rows.length ? `<div style="overflow-x:auto"><table><tr><th>#</th><th>${short ? "Short" : "Buy"}</th><th>Chance of target</th><th>Price → target</th><th>${short ? "Gain if it falls" : "Upside"}</th><th>Stop</th><th>Expected after costs</th><th>Past examples</th>${short ? "<th>How on Robinhood</th>" : ""}</tr>` +
    rows.map((r, i) => `<tr><td>${i + 1}</td><td><b>${tkr(r.symbol)}</b>${r.held ? ' <span class="badge HOLD">you hold it</span>' : ""}${!short && r.hold_days < d.min_hold_days ? (r.allowed ? ' <span class="badge BUY">exceptional</span>' : ' <span class="badge HOLD">too short for the bot</span>') : ""}<div class="muted small">${esc(r.name || "")}</div></td>
      <td><b>${(r.p_target * 100).toFixed(0)}%</b> <span class="muted small">(stop first ${(r.p_stop * 100).toFixed(0)}%)</span></td>
      <td>${px(r.price)} → ${px(r.target)}</td><td class="up">+${r.reward_pct.toFixed(1)}%</td><td>${px(r.stop)} <span class="muted small">(−${r.risk_pct.toFixed(1)}%)</span></td>
      <td>${p2(r.ev_pct)}</td><td>${r.samples}</td>${short ? `<td class="small">${esc(r.how || "")}</td>` : ""}</tr>`).join("") + "</table></div>"
    : `<p class="muted small">Nothing with enough history beats holding cash for this period.</p>`;
  $("#htBoard").innerHTML = d.horizons.map(h => `<div class="card"><h2>${h}-day holds ${h < d.min_hold_days ? '<span class="muted small">(the bot uses these only when exceptional)</span>' : ""}</h2>${table(d.board[h] || [], false)}</div>`).join("");
  const ts = d.top_short;
  $("#htTopShort").innerHTML = ts ? `<div class="step"><b>Her best short idea:</b> <b>${tkr(ts.symbol)}</b> over ${ts.hold_days} days:
      ${(ts.p_target * 100).toFixed(0)}% chance it falls ${ts.reward_pct.toFixed(1)}% to ${px(ts.target)} before rising ${ts.risk_pct.toFixed(1)}% to ${px(ts.stop)};
      expected ${p2(ts.ev_pct)} after costs (${ts.samples} past examples). <span class="muted">How: ${esc(ts.how || "")}. A suggestion only: the bot never places shorts.</span></div>`
    : '<p class="small"><b>Her best short idea:</b> none right now. No coin or stock has a short with at least a 25% measured chance of working that beats cash after costs (most are in uptrends).</p>';
  $("#htShorts").innerHTML = d.horizons.map(h => `<h3>${h} days</h3>${table(d.shorts[h] || [], true)}`).join("");
}
async function loadAnalysis() {
  let d;
  try { d = await api("/api/daily/analysis"); } catch (e) { $("#analysisList").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const badge = v => v === "bullish" ? "BUY" : v === "bearish" ? "SELL" : "HOLD";
  $("#analysisList").innerHTML = (d.reports.length ? d.reports.map(r => `<div class="step">
      <div class="row between wrap"><div><b>${esc(r.symbol)}</b> <span class="muted">${esc(r.name || "")}</span> · ${esc(r.headline)}</div>
        <span class="badge ${badge(r.verdict)}">${esc(r.verdict)}</span></div>
      <div class="small"><b>Price</b> ${money(r.price)} ${[["today", r.change_today_pct], ["24h", r.change_24h_pct], ["7d", r.change_7d_pct]].filter(([, v]) => v != null)
        .map(([k, v]) => `<span class="${cls(v)}">${k} ${v > 0 ? "+" : ""}${(+v).toFixed(2)}%</span>`).join(" · ")} · technicals ${esc(r.technicals || "-")}</div>
      <p>${esc(r.summary)}</p>
      <div class="grid2" style="margin:0"><div class="small"><b class="up">The good</b><ul>${(r.good || []).map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>
        <div class="small"><b class="down">The bad</b><ul>${(r.bad || []).map(x => `<li>${esc(x)}</li>`).join("")}</ul></div></div>
      <div class="small"><b>What people are saying:</b> ${esc(r.what_people_say)}</div>
      <div class="small"><b>Short term:</b> ${esc(r.short_term)} · <b>Long term:</b> ${esc(r.long_term)}</div>
      <div class="small muted">Updated ${when(r.updated_at)}</div></div>`).join("") : '<p class="muted">No reports yet today.</p>') +
    (d.pending.length ? `<p class="small muted">Still writing: ${d.pending.map(esc).join(", ")} (a few at a time, between trading cycles; about ${dur(d.pending_estimate_s)} of model time at ~${dur(d.per_report.expected_s)} each${d.per_report.n ? ", from " + d.per_report.n + " past reports" : ""}).</p>` : "");
}
// ------------------------------------------------------------------ crypto report
let CR = null;
const p2 = v => v == null ? "—" : `<span class="${cls(v)}">${v > 0 ? "+" : ""}${(+v).toFixed(2)}%</span>`;
const hhmm = ts => ts ? new Date(ts).toLocaleString([], {weekday: "short", hour: "numeric", minute: "2-digit"}) : "";
const recBadge = r => `<span class="badge ${{BUY: "BUY", SHORT: "SELL", SELL: "SELL"}[r.action] || "HOLD"}">${esc(r.action === "SELL" ? "SELL / AVOID" : r.action)}</span>`;
async function loadCrypto() {
  let d;
  try { d = await api("/api/crypto-report"); } catch (e) { $("#crHead").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  CR = d.report;
  drawCryptoTiming(d.timing);
  if (d.building) setTimeout(() => { if (tab === "crypto") loadCrypto(); }, 4000);
  if (!CR) { $("#crHead").innerHTML = '<p class="muted">No report yet. The first one builds within a few minutes of the app starting, or press Rebuild now.</p>'; return; }
  const o = CR.overview, ai = CR.ai, fg = o.fear_greed;
  $("#crHead").innerHTML = ai ? `<div class="row between wrap"><h3 style="margin:0">${esc(ai.headline)}</h3><span class="badge ${ai.verdict === "bullish" ? "BUY" : ai.verdict === "bearish" ? "SELL" : "HOLD"}">${esc(ai.verdict)}</span></div>`
    : `<p class="small muted">${CR.ai_error ? "The AI summary failed this time: " + esc(CR.ai_error) : "The AI summary is written when the models are free (between trading cycles)."}</p>`;
  const kpi = (label, value, tip) => `<div class="card kpi"><div class="label">${tip ? `<span class="t" data-tip="${esc(tip)}">${label}</span>` : label}</div><div class="value">${value}</div></div>`;
  $("#crKpis").innerHTML = kpi("Coins up / down (24h)", `<span class="up">${o.up}</span> / <span class="down">${o.down}</span>`) +
    kpi("Median coin, 24h", p2(o.median_24h_pct)) + kpi("Bitcoin, 24h", p2(o.btc_24h_pct)) +
    kpi("Moving with Bitcoin", o.avg_btc_corr == null ? "—" : (o.avg_btc_corr * 100).toFixed(0) + "%", "Average 30-day correlation of daily moves with Bitcoin. High means most coins are just following Bitcoin, so picking coins matters less than Bitcoin's direction.") +
    kpi("In daily uptrends", (o.daily_uptrend_share * 100).toFixed(0) + "%") +
    kpi("Fear & Greed", fg ? `${fg.value} <span class="small muted">${esc(fg.label)}</span>` : "—") +
    kpi("Setups: buy / short", `${o.recommendations.BUY} / ${o.recommendations.SHORT}`) + kpi("Sell or avoid", o.recommendations.SELL);
  $("#crStory").innerHTML = ai ? `<div class="card">${[["The market", ai.market_summary], ["Best performers", ai.best_performers], ["Moves you could have made", ai.missed_moves], ["What to watch", ai.what_to_watch]]
      .map(([h, t]) => `<h3>${h}</h3><p>${esc(t)}</p>`).join("")}<div class="small"><b>Lesson:</b> ${esc(ai.lesson)}</div></div>` : "";
  const L = CR.leaders, ex = CR.example_dollars;
  const moveRows = (list, short) => list.length ? `<table><tr><th>Coin</th><th class="num">After costs</th><th class="num">On $${ex.toLocaleString()}</th><th>When</th><th>On Robinhood</th></tr>` +
    list.map(x => `<tr><td><b>${esc(x.symbol.replace("-USD", ""))}</b></td><td class="num">${p2(x.move.net_pct)}</td><td class="num ${cls(x.move.dollars_on_example)}">${money(x.move.dollars_on_example)}</td>
      <td class="small">${hhmm(x.move.from)} → ${hhmm(x.move.to)}</td><td class="small">${x.move.robinhood_way ? esc(x.move.robinhood_way) : '<span class="muted">not possible (coins can\'t be shorted)</span>'}</td></tr>`).join("") + "</table>" : '<p class="muted">None.</p>';
  $("#crLongs").innerHTML = moveRows(L.best_longs.slice(0, 6));
  const shorts = [...L.tradable_shorts, ...L.best_shorts.filter(x => !L.tradable_shorts.some(t => t.symbol === x.symbol))].slice(0, 6);
  $("#crShorts").innerHTML = moveRows(shorts, true);
  const mini = (list, key) => list.map(x => `<div class="row between small"><span><b>${esc(x.symbol.replace("-USD", ""))}</b> <span class="muted">${esc(x.name)}</span></span>${p2(x[key])}</div>`).join("");
  $("#crMovers").innerHTML = `<div class="grid2" style="margin:0"><div><h3>24 hours</h3>${mini(L.gainers_24h.slice(0, 6), "change_24h_pct")}<h3>Biggest drops</h3>${mini(L.losers_24h.slice(0, 4), "change_24h_pct")}</div>
    <div><h3>7 days</h3>${mini(L.gainers_7d.slice(0, 6), "change_7d_pct")}</div></div>`;
  $("#crSetups").innerHTML = L.buy_setups.length ? L.buy_setups.map(x => `<div class="row between small" style="padding:4px 0"><span><b>${esc(x.symbol.replace("-USD", ""))}</b>
      ${x.strength === "strong" ? '<span class="badge BUY">strong</span>' : ""} <span class="t" data-tip="In this coin's past, from the same trend state: how often price reached the target (+3 daily ranges) first, how often the stop (-2) first, and otherwise where it drifted after 5 days. Expected = the average of all those outcomes after costs.">target first ${(x.p_target * 100).toFixed(0)}%${x.p_stop != null ? ` · stop first ${(x.p_stop * 100).toFixed(0)}%` : ""}</span> · expected ${p2(x.ev_pct)}</span>
      <button class="ghost small" onclick="openTrade({symbol:'${esc(x.symbol)}',side:'BUY'})">Trade</button></div>`).join("") +
      '<p class="small muted">Measured from each coin\'s own history over the next 5 days, after costs, and beating what cash earns. The bot also looks at these first.</p>'
    : '<p class="muted">No coin has a setup that beats holding cash right now. That is a normal answer.</p>';
  drawCoins();
}
async function loadWrap(date) {
  let d;
  try { d = await api("/api/daily-wrap" + (date ? "?date=" + encodeURIComponent(date) : "")); } catch (e) { $("#dwBody").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const w = d.wrap, e = d.estimate;
  $("#dwDate").innerHTML = d.dates.map(x => `<option ${w && x === w.market_date ? "selected" : ""}>${esc(x)}</option>`).join("");
  $("#dwDate").classList.toggle("hidden", d.dates.length < 2);
  $("#dwStatus").innerHTML = d.building ? `Writing… about ${dur(e.expected_s)} in total` :
    `<span class="t" data-tip="Written automatically every day at ${d.hour_et > 12 ? d.hour_et - 12 + " PM" : d.hour_et + " AM"} Eastern. Usually ${dur(e.low_s)} to ${dur(e.high_s)} (${e.n ? "from " + e.n + " past wraps" : "first guess"}).">daily at ${d.hour_et > 12 ? d.hour_et - 12 + " PM" : d.hour_et + " AM"} ET · takes about ${dur(e.expected_s)}</span>`;
  if (d.building) setTimeout(() => { if (tab === "crypto") loadWrap(); }, 5000);
  if (!w) { $("#dwBody").innerHTML = '<p class="muted">No daily wrap yet. It is written every evening, or press Write now.</p>'; return; }
  const ai = w.ai, order = ai ? ai.top_story_ids : [];
  const picked = order.map(id => w.stories.find(s => s.id === id)).filter(Boolean);
  const rest = w.stories.filter(s => !order.includes(s.id));
  const sg = v => (v > 0 ? "+" : "") + v + "%";
  const react = s => s.reaction ? `<span class="t badge ${s.reaction.extra_pct > 0 ? "BUY" : s.reaction.extra_pct < 0 ? "SELL" : "HOLD"}" data-tip="${esc(s.reaction.symbol)} moved ${sg(s.reaction.pct)} in the ${s.reaction.hours} hours after the story, versus ${sg(s.reaction.before_pct)} in the ${s.reaction.hours} hours before. The difference (${sg(s.reaction.extra_pct)}) is ${s.reaction.vs_normal} times a normal ${s.reaction.hours}-hour move.">${esc(s.reaction.symbol.replace("-USD", ""))} ${sg(s.reaction.pct)} after (${sg(s.reaction.before_pct)} before) · ${s.reaction.vs_normal}× normal</span>` : '<span class="small muted">no measurable reaction</span>';
  const story = (s, full) => `<div class="step"><div><a href="${esc(s.url)}" target="_blank" rel="noopener"><b>${esc(s.title)}</b></a></div>
      <div class="small muted">${esc(s.publisher)} (${esc(s.tier)}) · ${when(s.published)} · ${s.coverage} outlet${s.coverage > 1 ? "s" : ""}${s.coins.length ? " · about " + s.coins.map(esc).join(", ") : s.market_wide ? " · whole market" : ""}</div>
      <div class="row wrap" style="gap:8px;margin-top:4px">${react(s)}</div>${full && s.why_it_mattered ? `<p style="margin:6px 0 0">${esc(s.why_it_mattered)}</p>` : ""}</div>`;
  const mini = (list, key) => list.map(x => `<div class="row between small"><b>${esc(x.symbol.replace("-USD", ""))}</b>${p2(x[key])}</div>`).join("");
  $("#dwBody").innerHTML = (ai ? `<div class="row between wrap"><h3 style="margin:4px 0">${esc(ai.headline)}</h3><span class="badge ${ai.verdict === "bullish" ? "BUY" : ai.verdict === "bearish" ? "SELL" : "HOLD"}">${esc(ai.verdict)}</span></div><p>${esc(ai.summary)}</p>`
      : `<p class="small muted">${w.ai_error ? "The AI write-up failed: " + esc(w.ai_error) : "Numbers only (the AI write-up was skipped)."}</p>`) +
    `<h3>Stories that likely moved the market</h3><p class="small muted">Ranked by source credibility, how many outlets ran the story, and how much the price moved in the 2 hours after it came out, versus a normal 2 hours. A move right after a headline suggests, but doesn't prove, that the story caused it. ${w.headlines_read} headlines read.</p>` +
    ((picked.length ? picked : w.stories.slice(0, 5)).map(s => story(s, true)).join("") || '<p class="muted">No stories found.</p>') +
    (rest.length && picked.length ? `<details class="small"><summary>${rest.length} other stories considered</summary>${rest.map(s => story(s, false)).join("")}</details>` : "") +
    `<div class="grid2" style="margin:12px 0 0"><div><h3>Best of the day</h3>${ai ? `<p>${esc(ai.best_of_day)}</p>` : ""}${mini(w.gainers, "change_24h_pct")}</div>
      <div><h3>Worst of the day</h3>${mini(w.losers, "change_24h_pct")}</div></div>` +
    (ai ? `<div class="small" style="margin-top:8px"><b>Lesson:</b> ${esc(ai.lesson)}</div>` : "") +
    `<div class="small muted" style="margin-top:6px">Written ${when(w.created_at)} · covers ${when(w.window.from)} to ${when(w.window.to)}${w.news_errors?.length ? " · some feeds failed: " + w.news_errors.map(esc).join("; ") : ""}</div>`;
}
async function refreshWrap() {
  try { const r = await post("/api/daily-wrap/refresh"); $("#dwStatus").textContent = r.message; setTimeout(() => loadWrap(), 3000); } catch (e) { alert(e.message); }
}
function drawCryptoTiming(t) {
  if (!t) { $("#crStatus").textContent = ""; return; }
  const e = t.estimate, basis = e.build.n ? `based on ${e.build.n} past report${e.build.n > 1 ? "s" : ""}` : "first guess until a few reports have run";
  if (t.building) {
    const frac = t.phase === "analyzing coins" && t.total ? t.done / t.total : Math.min(0.97, t.elapsed_s / Math.max(1, t.elapsed_s + t.remaining_s));
    $("#crStatus").innerHTML = `<span class="t" data-tip="Usually ${dur(e.low_s)} to ${dur(e.high_s)} in total (${basis}). The estimate uses past runs with the same conditions (first report of the day, trading cycle running) and the speed so far.">
      ${esc(t.phase)}${t.phase === "analyzing coins" ? ` ${t.done}/${t.total}` : ""} · about ${dur(t.remaining_s)} left</span>
      <span class="bar" style="display:inline-block;width:120px;height:6px;background:var(--line);border-radius:3px;vertical-align:middle;margin-left:6px"><span style="display:block;height:6px;border-radius:3px;background:var(--blue);width:${Math.round(frac * 100)}%"></span></span>`;
  } else {
    $("#crStatus").innerHTML = (CR ? `Updated ${ago(CR.created_at)}` : "") + (t.next_at ? ` · next automatic update ${when(t.next_at)}` : "") +
      ` · <span class="t" data-tip="A full report usually takes ${dur(e.low_s)} to ${dur(e.high_s)}: ${dur(e.build.expected_s)} of math over every coin plus ${e.ai ? dur(e.ai.expected_s) : "—"} for the AI summary (${basis}; median ${dur(e.build.median_s)}, average ${dur(e.build.mean_s)}, slowest ${dur(e.build.max_s)} for the math).">takes about ${dur(e.expected_s)}</span>`;
  }
}
function drawCoins() {
  if (!CR) return;
  const f = $("#crFilter").value, s = $("#crSort").value;
  const ev = c => (c.setup?.long?.move_ev_pct ?? -99) - (c.setup?.long?.low_confidence ? 1000 : 0);  // thin history ranks last
  let list = CR.coins.filter(c => !f || c.recommendation.action === f);
  list.sort(s === "24h" ? (a, b) => Math.abs(b.change_24h_pct || 0) - Math.abs(a.change_24h_pct || 0) : s === "7d" ? (a, b) => Math.abs(b.change_7d_pct || 0) - Math.abs(a.change_7d_pct || 0)
    : s === "name" ? (a, b) => a.symbol.localeCompare(b.symbol) : (a, b) => ev(b) - ev(a));
  $("#crCoins").innerHTML = `<table><tr><th>Coin</th><th class="num">Price</th><th class="num">1h</th><th class="num">24h</th><th class="num">7d</th>
      <th class="num"><span class="t" data-tip="24-hour move minus Bitcoin's 24-hour move">vs BTC</span></th><th class="num"><span class="t" data-tip="How closely daily moves follow Bitcoin (30 days). 100% = moves exactly with Bitcoin.">Follows BTC</span></th>
      <th>Technicals</th><th class="num"><span class="t" data-tip="Chance of hitting the target before the stop within 5 days, from this coin's own history in the same trend state">Odds</span></th><th class="num">Expected</th><th>Call</th><th></th></tr>` +
    list.map(c => { const lg = c.setup?.long, t = c.technicals;
      return `<tr><td><b>${esc(c.symbol.replace("-USD", ""))}</b><div class="small muted">${esc(c.name)}</div></td><td class="num">${c.price == null ? "—" : c.price >= 1 ? money(c.price) : "$" + (+c.price).toPrecision(4)}</td>
      <td class="num">${p2(c.change_1h_pct)}</td><td class="num">${p2(c.change_24h_pct)}</td><td class="num">${p2(c.change_7d_pct)}</td><td class="num">${p2(c.vs_btc_24h_pct)}</td>
      <td class="num">${c.btc_link ? (c.btc_link.corr * 100).toFixed(0) + "%" : "—"}</td><td class="small">${t ? esc(t.label) + `<div class="muted">${esc(t.regime)} · RSI ${t.rsi14 ?? "—"}</div>` : "—"}</td>
      <td class="num">${lg ? (lg.p_target * 100).toFixed(0) + "%" : "—"}</td><td class="num">${lg ? p2(lg.move_ev_pct) : "—"}</td>
      <td>${recBadge(c.recommendation)}<div class="small muted">${esc(c.recommendation.why.join("; "))}</div></td>
      <td><button class="ghost small" onclick="openTrade({symbol:'${esc(c.symbol)}',side:'BUY'})">Trade</button></td></tr>`; }).join("") + "</table>";
}
async function refreshCrypto() {
  try { const r = await post("/api/crypto-report/refresh"); $("#crStatus").textContent = r.message; setTimeout(loadCrypto, 5000); } catch (e) { alert(e.message); }
}

// ------------------------------------------------------------------ buzz
async function loadBuzz() {
  let d;
  try { d = await api("/api/buzz"); } catch (e) { $("#bzHead").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const r = d.report;
  if (d.building) setTimeout(() => { if (tab === "buzz") loadBuzz(); }, 5000);
  $("#bzStatus").textContent = d.building ? "Measuring… about 2 minutes" : r ? `Updated ${ago(r.created_at)} · every ${d.every_minutes} minutes` : "";
  if (!r) { $("#bzTable").innerHTML = '<p class="muted">Nothing measured yet. The first measurement runs within a few minutes of the app starting, or press Measure now.</p>'; $("#bzHead").innerHTML = ""; return; }
  const src = r.sources, errs = Object.entries(r.errors || {});
  $("#bzHead").innerHTML = `Read ${src.reddit_posts} Reddit posts and ${src.news_headlines} headlines from the last ${r.window_hours} hours, Bluesky searches for every coin,
    CoinGecko trending (${src.trending.slice(0, 7).map(esc).join(", ")}…) and futures data for ${src.okx_coins} markets.
    ${src.history_reports < 6 ? `<br><b>Volume and futures change fill in after about a day of measurements</b> (${src.history_reports} so far); until then Buzz uses chatter, news and searches.` : ""}
    ${errs.length ? `<br><span class="down">Some sources failed this time: ${errs.map(([k, v]) => esc(k) + " (" + esc(v) + ")").join("; ")}</span>` : ""}`;
  const bar = v => v == null ? "—" : `<span class="t" data-tip="${v} of 100: higher than ${v}% of Robinhood coins">${Math.round(v)}</span>`;
  const reads = r.reads || {}, toRead = r.to_read || [], nRead = toRead.filter(s => reads[s]).length;
  $("#bzHead").innerHTML += `<br><b>AI reads:</b> ${nRead} of ${toRead.length} coins read so far (your holdings, the most talked-about and the fastest-rising).
    The local model reads every post and headline about a coin, weighs it against the coin's technicals and measured odds, and decides whether the
    attention is early, late or hype. Reads run between trading cycles, a few coins at a time; the bot's strategist and critic see them.`;
  const callBadge = c => ({consider_buy: '<span class="badge BUY">consider buying</span>', watch: '<span class="badge HOLD">watch</span>',
    avoid_chasing: '<span class="badge SELL">don\'t chase</span>', avoid: '<span class="badge SELL">avoid</span>'})[c] || "";
  const readCell = (sym) => { const x = reads[sym];
    if (!x) return toRead.includes(sym) ? '<span class="small muted">waiting for the AI</span>' : '<span class="small muted">—</span>';
    if (x.error) return `<span class="small down">read failed: ${esc(x.error)}</span>`;
    return `${callBadge(x.call)} <span class="small muted">${esc(x.stage)} · priced in: ${esc(x.already_priced_in)} · technicals agree: ${esc(x.technicals_agree)}</span>
      <div class="small">${esc(x.reasoning)}</div>${x.code_note ? `<div class="small down">${esc(x.code_note)}</div>` : ""}
      <details class="small"><summary>what it read (${x.items_read} items)</summary>
        <div><b>People say:</b> ${esc(x.what_people_say)}</div><div><b>Catalyst:</b> ${esc(x.catalyst)}</div>
        <div><b>Hype signs:</b> ${esc(x.hype_signs)}</div><div><b>Red flags:</b> ${esc(x.red_flags)}</div>
        <div class="muted">${esc(x.sentiment)} · ${esc(x.chatter_quality.replaceAll("_", " "))} · confidence ${Math.round(x.confidence * 100)}%${x.already_ran ? " · code: already " + esc(x.already_ran) : ""}</div></details>`; };
  $("#bzTable").innerHTML = `<table><tr><th>Coin</th><th class="num">Buzz</th><th class="num"><span class="t" data-tip="Buzz now minus its average over the past week of measurements">vs. usual</span></th>
      <th class="num"><span class="t" data-tip="Reddit posts naming the coin in the last 24 hours">Reddit</span></th>
      <th class="num"><span class="t" data-tip="Different Bluesky accounts posting about it in the last 24 hours (a spam bot counts once)">Bluesky</span></th>
      <th class="num"><span class="t" data-tip="Headlines naming it in the last 24 hours">News</span></th>
      <th class="num"><span class="t" data-tip="Its place on CoinGecko's trending searches (1 = most searched)">Trending</span></th>
      <th class="num"><span class="t" data-tip="24-hour trading volume divided by its average over the past week">Volume</span></th>
      <th class="num"><span class="t" data-tip="Change in futures open interest (money bet on it with leverage) over 24 hours, OKX">Futures bets</span></th>
      <th class="num">24h</th><th>AI read</th><th>What people say</th></tr>` +
    r.coins.map(c => `<tr><td><b>${esc(c.symbol.replace("-USD", ""))}</b><div class="small muted">${esc(c.name)}</div></td>
      <td class="num"><b>${bar(c.buzz)}</b></td><td class="num">${c.buzz_change == null ? "—" : `<span class="${cls(c.buzz_change)}">${c.buzz_change > 0 ? "+" : ""}${c.buzz_change}</span>`}</td>
      <td class="num">${c.reddit}</td><td class="num">${c.bluesky}${c.bluesky_capped ? "+" : ""}</td><td class="num">${c.news}</td>
      <td class="num">${c.trending_rank ? "#" + c.trending_rank : "—"}</td><td class="num">${c.volume_vs_7d == null ? "—" : c.volume_vs_7d + "×"}</td>
      <td class="num">${c.oi_change_24h_pct == null ? (c.oi_usd ? '<span class="muted small">tomorrow</span>' : "—") : p2(c.oi_change_24h_pct)}</td>
      <td class="num">${p2(c.change_24h_pct)}</td><td style="min-width:260px">${readCell(c.symbol)}</td>
      <td class="small">${c.samples.map(x => `<div><span class="muted">${esc(x.source)}:</span> <a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.title)}</a></div>`).join("") || '<span class="muted">nothing found</span>'}</td></tr>`).join("") + "</table>";
}
const gb = b => b == null ? "—" : b >= 1e9 ? (b / 1e9).toFixed(2) + " GB" : (b / 1e6).toFixed(1) + " MB";
async function loadDeep() {
  let d;
  try { d = await api("/api/deep"); } catch (e) { $("#dpLive").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const live = d.live?.today, src = live?.sources || {};
  const inTotal = Object.values(src).reduce((a, x) => a + (x.bytes_in || 0), 0);
  const kept = k => (src[k]?.kept || 0).toLocaleString();
  $("#dpLive").innerHTML = live ? `<b>Today so far (UTC):</b> ${gb(inTotal)} taken in · ${kept("trades")} trades · ${kept("books")} order-book snapshots ·
      ${kept("bluesky")} coin posts from ${(src.bluesky?.messages || 0).toLocaleString()} Bluesky posts read · ${kept("reddit")} Reddit posts and comments ·
      ${kept("news")} headlines · ${gb(live.stored_bytes)} on disk until tonight's boil-down (updated ${ago(live.updated_at)}).`
    : '<span class="muted">The collector has not written anything today yet.</span>';
  if (!d.day) { $("#dpTable").innerHTML = '<p class="muted">The first deep read starts after the first full day of collection (shortly after midnight UTC).</p>'; return; }
  const h = d.harvest || {};
  const callBadge = c => ({consider_buy: '<span class="badge BUY">consider buying</span>', watch: '<span class="badge HOLD">watch</span>',
    avoid_chasing: '<span class="badge SELL">don\'t chase</span>', avoid: '<span class="badge SELL">avoid</span>'})[c] || "";
  $("#dpTable").innerHTML = `<p class="small"><b>${esc(d.day)}:</b> ${gb(h.bytes_in)} taken in, ${d.coins} coins summarized; the AI has read ${d.reads.length} of ${d.coins}${d.pending ? ` (${d.pending} to go)` : ""}.</p>` +
    (d.reads.length ? `<table><tr><th>Coin</th><th>Call</th><th>Order flow</th><th>Thinking</th></tr>` + d.reads.map(x => x.error
      ? `<tr><td><b>${esc(x.symbol.replace("-USD", ""))}</b></td><td colspan="3" class="small down">read failed: ${esc(x.error)}</td></tr>`
      : `<tr><td><b>${esc(x.symbol.replace("-USD", ""))}</b></td><td>${callBadge(x.call)}<div class="small muted">${esc(x.stage)} · priced in: ${esc(x.already_priced_in)} · ${Math.round(x.confidence * 100)}%</div></td>
        <td class="small">${esc(x.order_flow)}</td>
        <td class="small">${esc(x.reasoning)}${x.code_note ? `<div class="down">${esc(x.code_note)}</div>` : ""}
          <details><summary>everything it weighed (${x.items_read.headlines} headlines, ${x.items_read.reddit} Reddit, ${x.items_read.bluesky} Bluesky; ${dur(x.seconds)})</summary>
          <div><b>People say:</b> ${esc(x.what_people_say)}</div><div><b>Catalyst:</b> ${esc(x.catalyst)}</div><div><b>Hype signs:</b> ${esc(x.hype_signs)}</div>
          <div><b>Red flags:</b> ${esc(x.red_flags)}</div><div><b>Outlook:</b> ${esc(x.outlook)}</div></details></td></tr>`).join("") + "</table>" : "");
}
async function refreshBuzz() {
  try { const r = await post("/api/buzz/refresh"); $("#bzStatus").textContent = r.message; setTimeout(loadBuzz, 5000); } catch (e) { alert(e.message); }
}

async function loadNotebook() {
  let d;
  try { d = await api("/api/memory"); } catch (e) { $("#notebook").innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  const n = d.notes, titles = {portfolio: "Decisions journal", macro: "Market backdrop", class: "Asset classes", report: "Report verdicts", asset: "Assets"};
  const section = scope => n[scope] ? `<h3>${titles[scope]}</h3>` + Object.entries(n[scope]).map(([k, list]) =>
      `<details class="small"><summary><b>${esc(k)}</b> <span class="muted">(${list.length} note${list.length > 1 ? "s" : ""}, latest ${esc(list.at(-1).at)} ET)</span></summary>
      <ul>${list.slice().reverse().map(x => `<li><span class="muted">${esc(x.at)}</span> ${esc(x.text)}</li>`).join("")}</ul></details>`).join("") : "";
  const html = ["portfolio", "macro", "class", "report", "asset"].map(section).join("");
  $("#notebook").innerHTML = html || '<p class="muted">Nothing filed yet today. Notes appear after the first analysis cycle.</p>';
}

// ------------------------------------------------------------------ pro
function renderPro() {
  const c = S.config;
  if (!settingsLoaded) { $("#sWatch").value = c.watchlist.join(", "); $("#sCycle").value = c.cycle_minutes; $("#sLimit").value = c.daily_trade_limit ?? 4; $("#sNtfy").value = c.ntfy_url || ""; $("#sSec").value = c.sec_contact || ""; $("#sLesson").checked = !!c.daily_lesson;
    $("#sShotAuto").checked = c.screenshot_auto !== false; $("#sShotStart").checked = c.screenshot_autostart !== false; $("#sShotPct").value = c.screenshot_goal_pct ?? 10; $("#sShotDays").value = c.screenshot_goal_days ?? 10; settingsLoaded = true; }
  const lc = S.last_collection, h = lc?.source_health || {};
  $("#collection").innerHTML = lc ? `Last evidence: ${when(lc.ts)} (${esc(lc.trigger)}, ${esc(lc.status)}) · ${h.news_items ?? 0} news, ${h.discussion_items ?? 0} discussion, ${h.sec_filings ?? 0} filings, <span class="${h.source_errors ? "down" : ""}">${h.source_errors ?? 0} source errors</span>` : "No evidence collected yet.";
  $("#toolsList").innerHTML = (S.tools || []).map(t => `<label class="check"><input type="checkbox" ${t.enabled ? "checked" : ""}
      onchange="setTool('${t.name}', this.checked)"> ${esc(t.label)}</label>`).join("") +
    '<p class="small muted">Turn analysis tools on or off; changes apply from the next cycle. Adding your own tool is explained in EXTENDING.md.</p>';
  if (!window._timingsLoaded) { window._timingsLoaded = true; loadTimings(); }
  if (!window._modelsLoaded) {
    window._modelsLoaded = true;
    api("/api/models").then(m => {
      const opts = sel => (m.installed.some(x => x.name === sel) ? "" : `<option selected value="${esc(sel)}">${esc(sel)} (NOT INSTALLED)</option>`) +
        m.installed.map(x => `<option ${x.name === sel ? "selected" : ""} value="${esc(x.name)}">${esc(x.name)} (${x.size_gb} GB)</option>`).join("");
      $("#models").innerHTML = Object.entries(m.stages).map(([k, label]) => `<label>${esc(label)}</label><select data-stage="${k}">${opts(m.assigned[k])}</select>`).join("") +
        `<button class="primary" onclick="saveModels()">Save models</button><p class="small muted">One model is loaded at a time and unloaded after each step (keep_alive 0), so any model that fits in memory (~24 GB) works. Each step has a fixed output length and time limit, then falls back to HOLD, so a slow or confused model can't get stuck.</p>`;
    }).catch(() => { $("#models").textContent = "Couldn't reach Ollama."; });
  }
  $("#events").innerHTML = S.events.map(e => `<div><b class="${e.level === "ERROR" ? "down" : e.level === "WARN" ? "" : ""}">${esc(e.kind)}</b> ${esc(e.message)} <span class="small muted">${when(e.ts)}</span></div>`).join("");
}
async function loadTimings() {
  let d;
  try { d = await api("/api/timings"); } catch (e) { $("#timings").textContent = e.message; return; }
  const names = {trading_cycle: "Trading cycle", crypto_report_build: "Crypto report: math over every coin", crypto_report_ai: "Crypto report: AI summary", asset_report: "Daily analysis: one asset"};
  $("#timings").innerHTML = `<table><tr><th>Job</th><th class="num">Runs</th><th class="num">Next (estimate)</th><th class="num">Median</th><th class="num">Average</th><th class="num">Usual range</th><th class="num">Slowest</th><th class="num">Last</th></tr>` +
    Object.entries(d).map(([k, v]) => { const e = v.estimate, last = v.history.at(-1);
      return `<tr><td>${names[k] || esc(k)}</td><td class="num">${e.n}</td><td class="num"><b>${dur(e.expected_s)}</b></td><td class="num">${dur(e.median_s)}</td><td class="num">${dur(e.mean_s)}</td>
        <td class="num">${e.n ? dur(e.p10_s) + " – " + dur(e.p90_s) : "—"}</td><td class="num">${dur(e.max_s)}</td><td class="num">${last ? dur(last.duration_s) + (last.ok ? "" : " (failed)") : "—"}</td></tr>`; }).join("") + "</table>";
}
async function saveSettings() {
  try {
    await post("/api/config", {watchlist: $("#sWatch").value.split(","), cycle_minutes: +$("#sCycle").value, daily_trade_limit: +$("#sLimit").value, ntfy_url: $("#sNtfy").value.trim(), sec_contact: $("#sSec").value.trim(), daily_lesson: $("#sLesson").checked,
      screenshot_auto: $("#sShotAuto").checked, screenshot_autostart: $("#sShotStart").checked, screenshot_goal_pct: +$("#sShotPct").value, screenshot_goal_days: +$("#sShotDays").value});
    settingsLoaded = false; await refresh(); alert("Saved.");
  } catch (e) { alert(e.message); }
}
async function setTool(name, on) {
  try { await post("/api/config", {tools: {[name]: on}}); } catch (e) { alert(e.message); }
}
async function saveModels() {
  const models = Object.fromEntries([...document.querySelectorAll("#models select")].map(x => [x.dataset.stage, x.value]));
  try { await post("/api/config", {models}); alert("Models saved. They're used from the next cycle."); } catch (e) { alert(e.message); }
}
async function runNow() { try { const r = await post("/api/run"); alert(r.message); refreshState(); } catch (e) { alert(e.message); } }
async function collectNow() { $("#collection").textContent = "Collecting…"; try { await post("/api/collect"); } catch (e) { alert(e.message); } refresh(); }

$("#toggleBtn").onclick = async () => {
  try {
    if (ST.enabled) { const r = await post("/api/pause"); if (r.cycle_running) alert("Paused. The cycle in progress will finish but won't place an order."); }
    else await post("/api/start");
    await refresh();
  } catch (e) { alert(e.message); }
};
window.addEventListener("resize", () => { if (S?.experiment) drawEquity(); });
// A link like http://localhost:8765/#trades opens that tab (handy for bookmarks); otherwise the last tab used.
function openTabFromHash() { const h = location.hash.slice(1); const b = h && document.querySelector(`#tabs button[data-tab="${CSS.escape(h)}"]`); if (b) b.click(); return !!b; }
window.addEventListener("hashchange", openTabFromHash);
if (!openTabFromHash()) { try { const t = localStorage.getItem("tab"); if (t) document.querySelector(`#tabs button[data-tab=${t}]`)?.click(); } catch (e) {} }
fontSize(0); window.S_ready = true;
refresh(); setInterval(refresh, 15000); setInterval(refreshState, 3000);
