"use strict";
const el = id => document.getElementById(id);
const glyphs = {BTC: "₿", ETH: "Ξ", BNB: "B", SOL: "◎", TRX: "T", USDC: "$", USDT: "₮"};
const states = {
  awaiting: "Waiting for a finalized deposit.",
  verified: "Deposit verified. Preparing your QBIT payment.",
  confirming: "QBIT sent. Waiting for a block confirmation.",
  paid: "Your QBIT payment is confirmed.",
  expired: "The payment window has closed.",
  review: "Your deposit needs review. Keep your order ID and sending transaction ID for the swap operator.",
  refunded: "Your refund is confirmed."
};
let catalog, chain, asset, quote, tracking, poll;
let reverse = false;
const deployment = location.pathname.startsWith("/aden/") ? "/aden" : "";
let previewTimer, pendingPreview, overCapacity = false;

function show(view) {
  for (const id of ["entry", "quote", "order"]) el(id).hidden = id !== view;
}
function notice(id, text = "") {
  el(id).textContent = text;
  el(id).hidden = !text;
}
async function api(path, data, key, signal) {
  const options = {headers: {}, cache: "no-store", signal};
  if (key) options.headers.Authorization = "Bearer " + key;
  if (data) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  const response = await fetch(deployment + "/api/v1/" + path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed.");
  return result;
}
function fields() {
  return {chain: chain.id, asset: asset.symbol, direction: reverse ? "from_qbit" : "to_qbit", amount: el("amount").value.trim()};
}
function showEstimate(value) {
  const output = el("receive");
  output.value = value;
  output.classList.toggle("long", value.length > 10);
  output.classList.toggle("muted", value === "0" || value === "…");
}
function actionState() {
  const button = el("quote-button");
  const amount = el("amount").value.trim();
  const recipient = el("recipient").value.trim();
  const routeOpen = reverse ? asset?.from_qbit_available : chain?.available;
  button.disabled = !catalog?.trading_open || !routeOpen || !amount || !recipient || overCapacity;
  if (!catalog?.trading_open) button.textContent = "Trading closed";
  else if (!routeOpen) button.textContent = "Route unavailable";
  else if (!amount) button.textContent = "Enter an amount";
  else if (overCapacity) button.textContent = "Enter a smaller amount";
  else if (!recipient) button.textContent = "Enter a receiving address";
  else button.textContent = "Review swap";
}
function scheduleEstimate() {
  clearTimeout(previewTimer);
  pendingPreview?.abort();
  overCapacity = false;
  notice("estimate-error");
  actionState();
  const input = fields();
  if (!catalog.trading_open || !input.amount) {
    showEstimate("0");
    return;
  }
  showEstimate("…");
  const controller = new AbortController();
  pendingPreview = controller;
  previewTimer = setTimeout(async () => {
    try {
      const result = await api("quotes?preview=1", input, null, controller.signal);
      if (controller.signal.aborted) return;
      showEstimate(result.net_amount);
      overCapacity = Boolean(result.limit_message);
      notice("estimate-error", result.limit_message || "");
      actionState();
      if (input.asset !== "BTC") {
        const validFor = (result.price_time + 121) * 1000 - Date.now();
        previewTimer = setTimeout(() => {
          showEstimate("—");
          overCapacity = false;
          actionState();
          notice("estimate-error", "Estimate expired. Review the swap for a fresh quote.");
        }, Math.max(0, validFor));
      }
    } catch (err) {
      if (!controller.signal.aborted) {
        showEstimate("—");
        notice("estimate-error", err.message);
      }
    }
  }, 350);
}
function choose(network, token) {
  chain = network;
  asset = token;
  el("pay-symbol").textContent = token.symbol;
  el("pay-network").textContent = network.name;
  el("pay-icon").textContent = glyphs[token.symbol] || token.symbol[0];
  el("pay-icon").dataset.token = token.symbol;
  const selector = el("choose-asset"), fixed = el("qbit-pill");
  el(reverse ? "receive" : "amount").parentElement.append(selector);
  el(reverse ? "amount" : "receive").parentElement.append(fixed);
  selector.setAttribute("aria-label", reverse ? "Choose receiving token and network" : "Choose paying token and network");
  el("pay-network").textContent = reverse ? "Qbitcoin" : network.name;
  el("receive-network").textContent = reverse ? network.name : "Qbitcoin";
  el("recipient-label").textContent = (reverse ? token.symbol : "QBIT") + " receiving address";
  el("recipient").placeholder = reverse ? network.name + " address" : {main:"qbc1z…",aden:"aden1z…",regtest:"qbcrt1z…"}[catalog.network];
  scheduleEstimate();
}
el("direction").onclick = () => {
  reverse = !reverse;
  el("amount").value = "";
  el("recipient").value = "";
  notice("message");
  choose(chain, asset);
  el("amount").focus();
};
function listAssets() {
  const query = el("asset-search").value.trim().toLowerCase();
  const buttons = [];
  for (const network of catalog.networks) {
    for (const token of network.assets) {
      if (!(token.symbol + " " + network.name).toLowerCase().includes(query)) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "asset-option";
      button.disabled = catalog.trading_open && !(reverse ? token.from_qbit_available : network.available);
      button.setAttribute("aria-pressed", String(network.id === chain.id && token.symbol === asset.symbol));
      const icon = document.createElement("span");
      icon.className = "coin";
      icon.dataset.token = token.symbol;
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = glyphs[token.symbol] || token.symbol[0];
      const symbol = document.createElement("strong");
      symbol.textContent = token.symbol;
      const label = document.createElement("span");
      label.className = "asset-chain";
      label.textContent = network.name;
      button.append(icon, symbol, label);
      button.onclick = () => {
        if (reverse && network.id !== chain.id) el("recipient").value = "";
        choose(network, token); el("asset-dialog").close();
      };
      buttons.push(button);
    }
  }
  el("asset-list").replaceChildren(...buttons);
  if (!buttons.length) el("asset-list").textContent = "No matching tokens.";
}
el("choose-asset").onclick = () => {
  el("asset-search").value = "";
  listAssets();
  el("asset-dialog").showModal();
  el("asset-search").focus();
};
el("close-dialog").onclick = () => el("asset-dialog").close();
el("asset-search").oninput = listAssets;
el("amount").oninput = () => { if (chain) scheduleEstimate(); };
el("recipient").oninput = actionState;

function quoteRows(q) {
  const name = catalog.networks.find(n => n.id === q.chain)?.name || q.chain;
  return [
    ["You pay", q.amount + " " + q.pay_asset],
    ["Sending network", q.direction === "from_qbit" ? "Qbitcoin" : name],
    ["Gross " + q.receive_asset, q.gross_amount],
    ["Swap fee (0.1%)", q.fee_amount + " " + q.receive_asset],
    ["You receive", q.net_amount + " " + q.receive_asset],
    ["Receiving network", q.direction === "from_qbit" ? name : "Qbitcoin"],
    ["Receiving address", q.recipient],
    ["Include payment in a block by", new Date(q.deadline * 1000).toLocaleString()]
  ];
}
function rows(id, entries) {
  el(id).replaceChildren(...entries.map(([label, value]) => {
    const row = document.createElement("div");
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = label;
    dd.textContent = value;
    if (label === "You receive") row.className = "total";
    row.append(dt, dd);
    return row;
  }));
}
function renderOrder(order) {
  show("order");
  el("order-status").textContent = (states[order.state] || order.state).replace("QBIT", order.receive_asset);
  el("instructions").hidden = order.state !== "awaiting" || Date.now() >= order.deadline * 1000;
  el("deposit").value = order.deposit_address;
  el("qr").src = order.qr;
  const details = quoteRows(order);
  if (order.state === "review") details.push(["Order ID", order.id]);
  rows("order-details", details);
  const entries = [];
  for (const deposit of order.deposits) {
    const p = document.createElement("p");
    p.textContent = "Deposit · " + deposit.amount + " " + deposit.symbol + " · " + deposit.state.replaceAll("_", " ");
    entries.push(p);
  }
  for (const tx of order.payments.filter(p => p.txid)) {
    const p = document.createElement("p");
    p.append(tx.kind === "payout" ? order.receive_asset + " transaction · " : "Refund transaction · ");
    const node = document.createElement(tx.explorer ? "a" : "span");
    if (tx.explorer) { node.href = tx.explorer; node.rel = "noreferrer"; }
    node.textContent = tx.txid;
    p.append(node);
    entries.push(p);
  }
  el("transactions").replaceChildren(...entries);
}
async function refresh() {
  const current = tracking;
  try {
    const order = await api("orders/" + current.id, null, current.key);
    if (current !== tracking) return;
    notice("message");
    renderOrder(order);
  } catch (err) {
    if (current === tracking) notice("message", err.message);
  }
  if (current === tracking) poll = setTimeout(refresh, 10000);
}
el("entry").onsubmit = async event => {
  event.preventDefault();
  notice("message");
  const input = {...fields(), recipient: el("recipient").value.trim()};
  el("quote-button").disabled = true;
  try {
    quote = await api("quotes", input);
    clearTimeout(previewTimer);
    pendingPreview?.abort();
    rows("quote-details", quoteRows(quote));
    show("quote");
  } catch (err) { notice("message", err.message); }
  finally { actionState(); }
};
el("edit").onclick = () => { notice("message"); show("entry"); scheduleEstimate(); };
el("accept").onclick = async () => {
  notice("message");
  el("accept").disabled = true;
  try {
    const order = await api("orders", {quote_id: quote.id}, quote.tracking_key);
    tracking = {id: order.id, key: quote.tracking_key};
    history.replaceState(null, "", "#order=" + tracking.id + "." + tracking.key);
    renderOrder(order);
    poll = setTimeout(refresh, 10000);
  } catch (err) { notice("message", err.message); }
  finally { el("accept").disabled = false; }
};
async function copy(value) {
  try { await navigator.clipboard.writeText(value); notice("message", "Copied."); }
  catch { notice("message", "Copy the value from this page or your address bar."); }
}
el("copy").onclick = () => copy(el("deposit").value);
el("save").onclick = () => copy(location.href);
el("new").onclick = () => {
  clearTimeout(poll);
  tracking = null;
  history.replaceState(null, "", location.pathname);
  notice("message");
  show("entry");
  scheduleEstimate();
};
(async () => {
  try {
    catalog = await api("assets");
    const network = catalog.networks.find(n => n.available) || catalog.networks[0];
    choose(network, network.assets[0]);
    el("choose-asset").disabled = false;
    const direction = el("direction");
    direction.disabled = !catalog.networks.some(n => n.assets.some(a => a.from_qbit_available));
    if (direction.disabled) direction.title = "Swaps from QBIT are currently unavailable";
    if (catalog.network !== "regtest") {
      const link = el("other-network");
      link.hidden = false;
      link.textContent = catalog.network === "aden" ? "Mainnet" : "Aden testnet";
      link.href = catalog.network === "aden" ? "/" : "/aden/";
    }
    const badge = el("availability");
    const label = {main: "Mainnet", aden: "Aden testnet", regtest: "Regtest"}[catalog.network];
    badge.querySelector("span").textContent = label + (catalog.trading_open ? " · Open" : " · Closed");
    badge.classList.add(catalog.trading_open ? "online" : "offline");
    el("recipient").placeholder = {main: "qbc1z…", aden: "aden1z…", regtest: "qbcrt1z…"}[catalog.network];
    const match = /^#order=([a-f0-9-]{36})\.([A-Za-z0-9_-]{43})$/.exec(location.hash);
    if (match) { tracking = {id: match[1], key: match[2]}; show("order"); await refresh(); }
  } catch (err) { notice("message", err.message); }
})();
