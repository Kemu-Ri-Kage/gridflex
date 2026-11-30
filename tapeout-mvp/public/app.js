// GRIDFLEX Cap: price a Cap on real Texas prices, then settle each day
// through a TapeOut circuit on X Layer mainnet and check the price against
// GRIDFLEX's oracle on X Layer testnet. Read-only: no wallet, no keys.
'use strict';

const CFG = { ...window.GRIDFLEX_TAPEOUT };
const qs = new URLSearchParams(location.search);
if (qs.get('rpc')) CFG.mainnetRpc = qs.get('rpc');
if (qs.get('circuits')) CFG.circuits = qs.get('circuits');
if (qs.get('circuit')) CFG.circuitId = qs.get('circuit');

// ---------------------------------------------------------------- model
// Tomorrow's price = F x shock, F = median of the last 7 days, the shock a
// mix of a calm regime and a spike regime (fitted to 425 daily errors).
const REGIMES = [
  { w: 0.938, m: -0.017, s: 0.269 },
  { w: 0.062, m: 0.316, s: 1.15 },
];
const FLOOR = -50; // the circuit's price floor, $/MWh
const CIRCUIT_MAX = 605.35; // 16 bits of cents above the floor

function ncdf(x) {
  // Abramowitz-Stegun 7.1.26
  const t = 1 / (1 + 0.3275911 * Math.abs(x) / Math.SQRT2);
  const y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-(x * x) / 2);
  return x >= 0 ? (1 + y) / 2 : (1 - y) / 2;
}
function call(F, m, s, k) {
  const d1 = (Math.log(F / k) + m + s * s) / s;
  return F * Math.exp(m + s * s / 2) * ncdf(d1) - k * ncdf(d1 - s);
}
function fair(F, strike, limit) {
  return REGIMES.reduce((sum, r) => sum + r.w * (call(F, r.m, r.s, strike) - call(F, r.m, r.s, limit)), 0);
}
const quote = (F, strike, limit) => 1.3 * fair(F, strike, limit) + 0.25;
const median = (xs) => { const a = [...xs].sort((p, q) => p - q); const h = a.length >> 1; return a.length % 2 ? a[h] : (a[h - 1] + a[h]) / 2; };
const settlePrice = (p, limit) => Math.min(Math.max(p, FLOOR), limit);
const payoutPerMWh = (p, strike, limit) => Math.max(settlePrice(p, limit) - strike, 0);

// ---------------------------------------------------------------- chain
const EVAL = '0x934d06ea'; // eval(uint256,bytes)
const GET_READING = '0x6bd0a0ea'; // getReading(bytes32,uint32)
const METRIC = '7a88591e3d45a73e2e1fe40bdeb1f25fceeb286320608175e92d9060460ba419'; // keccak256("ERCOT_HBNORTH_DA_AVG")
const word = (n) => BigInt(n).toString(16).padStart(64, '0');

function circuitInput(price, strike, limit) {
  // two little-endian uint16s: price and strike in cents above the -$50 floor
  const a = Math.round((settlePrice(price, limit) - FLOOR) * 100);
  const b = Math.round((strike - FLOOR) * 100);
  const le = (v) => (v & 0xff).toString(16).padStart(2, '0') + ((v >> 8) & 0xff).toString(16).padStart(2, '0');
  return le(a) + le(b);
}
function evalData(id, inputHex) {
  return EVAL + word(id) + word(64) + word(inputHex.length / 2) + inputHex.padEnd(64, '0');
}
async function rpcBatch(url, calls) {
  const out = [];
  // X Layer's public RPCs refuse batches of 20 or more calls
  for (let i = 0; i < calls.length; i += 10) {
    const chunk = calls.slice(i, i + 10).map((c, j) => ({ jsonrpc: '2.0', id: i + j, method: 'eth_call', params: [c, 'latest'] }));
    const res = await fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(chunk) });
    if (!res.ok) throw new Error(`RPC ${res.status}`);
    const body = await res.json();
    if (!Array.isArray(body)) throw new Error(body && body.error ? body.error.message : 'unexpected RPC answer');
    body.sort((p, q) => p.id - q.id).forEach((r) => out.push(r));
  }
  return out;
}
function decodeEval(hex) {
  // bytes return: offset, length, data
  if (!hex || hex.length < 2 + 64 * 3) return null;
  const len = parseInt(hex.slice(2 + 64, 2 + 128), 16);
  if (len < 1) return null;
  const byte = parseInt(hex.slice(2 + 128, 2 + 130), 16);
  return { callPays: (byte & 1) === 1, putPays: (byte & 2) === 2 };
}
function decodeReading(hex) {
  if (!hex || hex.length < 2 + 64 * 8) return null;
  const w = (i) => hex.slice(2 + 64 * i, 2 + 64 * (i + 1));
  const publishedAt = parseInt(w(6), 16);
  if (!publishedAt) return null;
  let v = BigInt('0x' + w(4));
  if (v >> 255n) v -= 1n << 256n;
  return { cents: Number(v), hash: w(5), final: parseInt(w(7), 16) === 1 };
}

// ---------------------------------------------------------------- state
const $ = (id) => document.getElementById(id);
const money = (v, d = 0) => '$' + Number(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
const perMWh = (v) => money(v, 2);
const fmtDay = (iso) => new Date(iso + 'T12:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
const shortDay = (iso) => new Date(iso + 'T12:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });

let DAYS = [];
let limit = 500;
let settled = {}; // day -> { answer, error }
let onChain = {}; // day -> reading | null

function periods() {
  // calendar months with a full set of days, plus the latest 7 days
  const byMonth = {};
  DAYS.forEach((d, i) => { (byMonth[d.day.slice(0, 7)] ||= []).push(i); });
  const list = [];
  Object.entries(byMonth).forEach(([m, idx]) => {
    const dim = new Date(Date.UTC(+m.slice(0, 4), +m.slice(5, 7), 0)).getUTCDate();
    // a month with most of its days (a daylight-saving day never has a file)
    if (idx.length >= 25 && idx[0] >= 7) {
      const name = new Date(m + '-15T12:00:00Z').toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' });
      const lastDay = +DAYS[idx.at(-1)].day.slice(8);
      list.push({ key: m, label: lastDay < dim ? `${name} (to ${shortDay(DAYS[idx.at(-1)].day)})` : name, from: idx[0], to: idx.at(-1) });
    }
  });
  const last = DAYS.length - 1;
  list.push({ key: 'last7', label: `Last 7 days (${shortDay(DAYS[last - 6].day)} to ${shortDay(DAYS[last].day)})`, from: last - 6, to: last });
  return list;
}

function inputs() {
  const num = (id, lo, hi, dflt) => { const v = parseFloat($(id).value); return Number.isFinite(v) ? Math.min(Math.max(v, lo), hi) : dflt; };
  const per = PERIODS.find((p) => p.key === $('period').value) || PERIODS[0];
  return { mw: num('mw', 0.1, 1000, 10), cover: num('cover', 1, 100, 80) / 100, strike: num('strike', 0, limit - 5, 45), limit, per };
}

function compute() {
  const { mw, cover, strike, per } = inputs();
  const days = DAYS.slice(per.from, per.to + 1);
  const F = median(DAYS.slice(per.from - 7, per.from).map((d) => d.cents / 100));
  const q = quote(F, strike, limit);
  const mwhDay = mw * 24;
  const hedgedMWh = mwhDay * cover * days.length;
  const premium = q * hedgedMWh;
  let paid = 0; let paidDays = 0; let worst = days[0];
  const prices = days.map((d) => d.cents / 100);
  days.forEach((d) => {
    const p = d.cents / 100;
    const x = payoutPerMWh(p, strike, limit);
    if (x > 0) { paid += x * mwhDay * cover; paidDays += 1; }
    if (p > worst.cents / 100) worst = d;
  });
  const total = prices.reduce((s, p) => s + p, 0) * mwhDay;
  return { mw, cover, strike, per, days, F, q, premium, paid, paidDays, worst, mwhDay, hedgedMWh,
    unhedged: total / (mwhDay * days.length), hedged: (total - paid + premium) / (mwhDay * days.length),
    locked: (limit - strike) * hedgedMWh, soldOn: DAYS[per.from - 1].day };
}

// ---------------------------------------------------------------- render
function render() {
  const r = compute();
  $('resultSub').textContent = `${fmtDay(r.days[0].day)} to ${fmtDay(r.days.at(-1).day)}, ${r.days.length} days. Priced on ${fmtDay(r.soldOn)} from the last 7 days' median, ${perMWh(r.F)}.`;
  $('premium').textContent = money(r.premium);
  $('premiumPer').textContent = `${perMWh(r.q)} per MWh hedged, ${Math.round(r.hedgedMWh).toLocaleString('en-US')} MWh, paid up front`;
  $('unhedged').textContent = perMWh(r.unhedged);
  $('hedged').textContent = perMWh(r.hedged);
  $('hedged').className = 'v ' + (r.hedged <= r.unhedged ? 'gain' : 'loss');
  $('paidDays').textContent = `${r.paidDays} of ${r.days.length}`;
  $('paidTotal').textContent = money(r.paid);
  $('worst').textContent = `${perMWh(r.worst.cents / 100)} on ${fmtDay(r.worst.day)}`;
  $('locked').textContent = money(r.locked);
  const top = r.worst.cents / 100;
  const worstCost = top - r.cover * payoutPerMWh(top, r.strike, limit);
  $('billNote').textContent = top > r.strike
    ? `The Cap limits the payout on the hedged ${Math.round(r.cover * 100)}%, not your whole bill. On ${fmtDay(r.worst.day)} you still paid ${perMWh(worstCost)} per MWh across all your power: the unhedged share at the market price${top > limit ? ' and every dollar above the protection limit' : ''}.`
    : `No day in this period went above your cap, so the Cap cost ${perMWh(r.q * r.cover)} per MWh of all your power and paid nothing back. That is the price of being covered.`;
  drawChart(r);
  drawRows(r);
}

function drawChart(r) {
  const svg = $('chart');
  const W = svg.clientWidth || 800; const H = 220; const padL = 44; const padB = 22; const padT = 10;
  const prices = r.days.map((d) => d.cents / 100);
  const maxV = Math.max(...prices, r.strike * 1.2, 10);
  const top = Math.min(maxV, Math.max(limit * 1.08, r.strike * 1.5));
  const yMax = maxV > limit ? top : maxV * 1.1;
  const y = (v) => padT + (H - padT - padB) * (1 - Math.min(v, yMax) / yMax);
  const bw = (W - padL - 8) / r.days.length;
  const ticks = [0, yMax / 2, yMax].map((v) => Math.round(v));
  let s = `<g font-size="11" fill="#93918b">`;
  ticks.forEach((t) => { s += `<line x1="${padL}" x2="${W}" y1="${y(t)}" y2="${y(t)}" stroke="#1f1f1f"/><text x="${padL - 8}" y="${y(t) + 4}" text-anchor="end">$${t}</text>`; });
  s += '</g>';
  let lastLabel = -Infinity;
  r.days.forEach((d, i) => {
    const p = d.cents / 100;
    const x = padL + i * bw + bw * 0.18;
    const w = Math.max(bw * 0.64, 1.5);
    const pays = payoutPerMWh(p, r.strike, limit) > 0;
    const ans = settled[d.day];
    const fill = pays ? '#35d39a' : '#3a3a3a';
    s += `<rect x="${x}" y="${y(p)}" width="${w}" height="${Math.max(y(0) - y(p), 1)}" rx="${Math.min(w / 2, 3)}" fill="${fill}" opacity="${ans && !ans.answer ? 0.5 : 1}"><title>${fmtDay(d.day)}: ${perMWh(p)}</title></rect>`;
    if (p > yMax && x - lastLabel > 34) {
      // a bar cut at the top of the scale: print its real price (one label per 34 px)
      s += `<text x="${x + w / 2}" y="${padT + 10}" text-anchor="middle" font-size="10.5" fill="#f2f2ee">${money(p)}</text>`;
      lastLabel = x;
    }
  });
  s += `<line x1="${padL}" x2="${W}" y1="${y(r.strike)}" y2="${y(r.strike)}" stroke="#f2f2ee" stroke-width="1.25"/>`;
  if (limit <= yMax) s += `<line x1="${padL}" x2="${W}" y1="${y(limit)}" y2="${y(limit)}" stroke="#f4b860" stroke-width="1.25" stroke-dasharray="5 5"/>`;
  const step = Math.ceil(r.days.length / 8);
  r.days.forEach((d, i) => { if (i % step === 0) s += `<text x="${padL + i * bw + bw / 2}" y="${H - 6}" text-anchor="middle" font-size="11" fill="#93918b">${shortDay(d.day)}</text>`; });
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.innerHTML = s;
}

function drawRows(r) {
  const live = Boolean(CFG.circuits && CFG.circuitId);
  $('settleBtn').disabled = !live;
  $('settleBtn').textContent = `Settle all ${r.days.length} days`;
  const rows = r.days.map((d) => {
    const p = d.cents / 100;
    const x = payoutPerMWh(p, r.strike, limit);
    const reading = onChain[d.day];
    let chainCell = '<span class="mist">Checking…</span>';
    if (reading === null) chainCell = '<span class="mist">Not on chain</span>';
    else if (reading) {
      const same = reading.cents === d.cents && reading.hash === d.hash;
      chainCell = same ? `<span class="tag pay">${reading.final ? 'Final' : 'Published'}, matches</span>` : '<span class="tag bad">Differs from the file</span>';
      if (d.tx) chainCell = `<a href="https://www.oklink.com/x-layer-testnet/tx/${d.tx}" target="_blank" rel="noopener">${chainCell}</a>`;
    } else if (onChain.__error) chainCell = '<span class="mist">Could not read</span>';
    const ans = settled[d.day];
    let answer = '<span class="mist">Not settled yet</span>';
    if (ans && ans.error) answer = `<span class="tag bad">${ans.error}</span>`;
    else if (ans) {
      const agrees = ans.answer.callPays === (x > 0);
      answer = !agrees ? '<span class="tag bad">Disagrees</span>' : ans.answer.callPays ? '<span class="tag pay">Pays</span>' : '<span class="tag no">Doesn\'t pay</span>';
    }
    const paidCell = ans && !ans.error ? (ans.answer.callPays ? `<span class="gain">${money(x * r.mwhDay * r.cover)}</span>` : '<span class="mist">$0</span>') : '<span class="mist">–</span>';
    return `<tr><td>${fmtDay(d.day)}</td><td class="n">${perMWh(p)}</td><td>${chainCell}</td><td>${answer}</td><td class="n">${paidCell}</td><td class="mono mist" title="sha256 of ${d.files} raw GridStatus files">${d.hash.slice(0, 10)}…${d.hash.slice(-6)}</td></tr>`;
  });
  $('rows').innerHTML = rows.join('');
  const done = r.days.filter((d) => settled[d.day] && !settled[d.day].error);
  if (!live) $('settleNote').textContent = 'The circuit address appears here once it is taped out on X Layer mainnet.';
  else if (done.length) {
    const agree = done.filter((d) => settled[d.day].answer.callPays === (payoutPerMWh(d.cents / 100, r.strike, limit) > 0)).length;
    const pays = done.filter((d) => settled[d.day].answer.callPays).length;
    $('settleNote').textContent = `${done.length} of ${r.days.length} days settled by circuit ${CFG.circuitId}: ${pays} paid back. The circuit agreed with the plain arithmetic on ${agree} of ${done.length}.`;
  } else $('settleNote').textContent = `Prices above ${money(CIRCUIT_MAX)} are settled at the protection limit, so every input fits the circuit's 16 bits.`;
}

function drawProof() {
  const items = [
    ['Circuit', CFG.circuits && CFG.circuitId ? `#${CFG.circuitId} on the ${CFG.processorName} processor, X Layer mainnet` : 'Not taped out yet'],
    ['Circuits contract', CFG.circuits ? `<a class="mono" href="https://www.oklink.com/x-layer/address/${CFG.circuits}" target="_blank" rel="noopener">${CFG.circuits}</a>` : '–'],
    ['What it computes', '16-bit comparator, 126 NAND gates: bit 0 = price above your cap, bit 1 = below'],
    ['Call it yourself', CFG.circuits ? `<span class="mono">eval(${CFG.circuitId ?? 'id'}, price|cap as two uint16, cents above −$50)</span>` : '–'],
    ['Price oracle', `<a class="mono" href="https://www.oklink.com/x-layer-testnet/address/${CFG.oracle}" target="_blank" rel="noopener">${CFG.oracle}</a> (X Layer testnet)`],
    ['Raw data', 'Each day\'s hash is sha256 of its GridStatus files, published with the price'],
  ];
  $('proof').innerHTML = items.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');
  const live = Boolean(CFG.circuits && CFG.circuitId);
  $('statusDot').className = 'dot ' + (live ? 'on' : 'off');
  $('statusText').textContent = live ? `Circuit #${CFG.circuitId} live on X Layer` : 'Circuit pending tape-out';
}

// ---------------------------------------------------------------- actions
async function readOracle() {
  const r = compute();
  const want = r.days.filter((d) => !(d.day in onChain));
  if (!want.length) return;
  try {
    const res = await rpcBatch(CFG.oracleRpc, want.map((d) => ({ to: CFG.oracle, data: GET_READING + METRIC + word(d.key) })));
    want.forEach((d, i) => { onChain[d.day] = res[i] && res[i].result ? decodeReading(res[i].result) : null; });
  } catch (e) {
    onChain.__error = String(e);
  }
  drawRows(compute());
}

async function settleAll() {
  const r = compute();
  const btn = $('settleBtn');
  btn.disabled = true; btn.textContent = 'Asking the circuit…';
  try {
    const res = await rpcBatch(CFG.mainnetRpc, r.days.map((d) => ({ to: CFG.circuits, data: evalData(CFG.circuitId, circuitInput(d.cents / 100, r.strike, limit)) })));
    r.days.forEach((d, i) => {
      const a = res[i] && res[i].result ? decodeEval(res[i].result) : null;
      settled[d.day] = a ? { answer: a } : { error: (res[i] && res[i].error && res[i].error.message) ? 'Call failed' : 'No answer' };
    });
  } catch (e) {
    r.days.forEach((d) => { settled[d.day] = { error: 'Network error' }; });
  }
  btn.disabled = false; btn.textContent = `Settle all ${r.days.length} days`;
  render();
}

let PERIODS = [];
async function start() {
  DAYS = await (await fetch('days.json')).json();
  PERIODS = periods();
  $('period').innerHTML = PERIODS.map((p) => `<option value="${p.key}">${p.label}</option>`).join('');
  $('period').value = PERIODS.some((p) => p.key === '2026-01') ? '2026-01' : PERIODS.at(-1).key;
  const reset = () => { settled = {}; render(); readOracle(); };
  ['mw', 'cover', 'strike'].forEach((id) => $(id).addEventListener('input', () => { settled = {}; render(); }));
  $('period').addEventListener('change', reset);
  document.querySelectorAll('#limits .chip').forEach((b) => b.addEventListener('click', () => {
    limit = Number(b.dataset.v);
    document.querySelectorAll('#limits .chip').forEach((c) => c.setAttribute('aria-pressed', String(c === b)));
    settled = {}; render();
  }));
  $('settleBtn').addEventListener('click', settleAll);
  window.addEventListener('resize', () => drawChart(compute()));
  drawProof();
  render();
  readOracle();
}
start();
