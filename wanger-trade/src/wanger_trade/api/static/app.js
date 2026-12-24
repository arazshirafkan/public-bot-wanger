// Wanger Trade News read-only dashboard. Data is always inserted as text (never as HTML).
"use strict";
const KEY = "wanger-trade-token";
const $ = (id) => document.getElementById(id);

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

function safeLink(url, label) {
  try {
    const u = new URL(url);
    if (u.protocol !== "https:" && u.protocol !== "http:") return el("span", label);
    const a = el("a", label);
    a.href = u.href;
    a.rel = "noopener noreferrer";
    a.target = "_blank";
    return a;
  } catch (_) {
    return el("span", label);
  }
}

// Tehran time, like the posts
function time(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("fa-IR", { timeZone: "Asia/Tehran", dateStyle: "short", timeStyle: "short" });
}

async function api(path) {
  const token = sessionStorage.getItem(KEY);
  const res = await fetch(path, { headers: { Authorization: "Bearer " + token } });
  if (res.status === 401) { logout("توکن نادرست است."); throw new Error("unauthorized"); }
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.json();
}

function table(columns, rows) {
  const t = el("table");
  const head = el("tr");
  columns.forEach(([label]) => head.appendChild(el("th", label)));
  t.appendChild(head);
  rows.forEach((row) => {
    const tr = el("tr");
    columns.forEach(([, render, cls]) => {
      const td = el("td", null, cls);
      const value = render(row);
      if (value instanceof Node) td.appendChild(value); else td.textContent = value ?? "—";
      tr.appendChild(td);
    });
    t.appendChild(tr);
  });
  return t;
}

const views = {
  async overview(view) {
    const o = await api("/api/overview");
    $("state").textContent = `Phase ${o.phase} · ${o.paused ? "⏸ متوقف" : "▶️ فعال"} · ` +
      (o.server_seconds_ago === null ? "بدون سرور (Actions)" : `سرور: ${o.server_seconds_ago} ثانیه پیش`);
    const cards = el("div", null, "cards");
    const add = (label, value) => { const c = el("div", null, "card"); c.appendChild(el("b", value)); c.appendChild(el("span", label)); cards.appendChild(c); };
    add("پست خبری ۲۴ ساعت", o.posts_24h.news);
    add("پست دیگر ۲۴ ساعت", o.posts_24h.other);
    add("منتظر بررسی", o.statuses_24h.pending_review || 0);
    add("خبر تازه ۲۴ ساعت", Object.values(o.statuses_24h).reduce((a, b) => a + b, 0));
    add("AI امروز", `${o.ai_today} / ${o.ai_quota}`);
    view.appendChild(cards);
    view.appendChild(el("h3", "بازارها (۲۴ ساعت)"));
    view.appendChild(table([["بازار", (r) => r[0]], ["تعداد", (r) => r[1], "num"]], Object.entries(o.markets_24h)));
  },
  async articles(view, status) {
    const rows = await api("/api/articles?status=" + encodeURIComponent(status));
    view.appendChild(table([
      ["#", (r) => r.id, "num"],
      ["عنوان", (r) => safeLink(r.url, r.title)],
      ["منبع", (r) => r.source],
      ["بازار", (r) => r.market],
      ["اهمیت", (r) => r.importance, "num"],
      ["اطمینان", (r) => r.confidence, "num"],
      ["دلیل", (r) => r.reason],
    ], rows));
  },
  async stories(view) {
    const rows = await api("/api/stories");
    view.appendChild(table([
      ["#", (r) => r.id, "num"], ["عنوان", (r) => r.title], ["وضعیت", (r) => r.status],
      ["گزارش", (r) => r.reports, "num"],
      ["منبع مستقل", (r) => r.independent_sources, "num"], ["رسمی", (r) => (r.official ? "✅" : "—")],
      ["اختلاف", (r) => r.contradictions, "num"],
    ], rows));
  },
  async sources(view) {
    const rows = await api("/api/sources");
    view.appendChild(table([
      ["شناسه", (r) => r.id], ["نام", (r) => r.name], ["فعال", (r) => (r.active ? "✅" : "⛔")],
      ["اعتبار", (r) => r.reliability, "num"], ["علت خاموشی", (r) => r.why_off],
      ["خطای پیاپی", (r) => r.consecutive_failures, "num"], ["آخرین موفق", (r) => time(r.last_success_at)],
    ], rows));
  },
  async ai(view) {
    const rows = await api("/api/ai?days=7");
    view.appendChild(table([
      ["عملیات", (r) => r.operation], ["درخواست", (r) => r.calls, "num"], ["ناموفق", (r) => r.failed, "num"],
      ["توکن ورودی", (r) => r.input_tokens, "num"], ["توکن خروجی", (r) => r.output_tokens, "num"],
      ["برآورد هزینه $", (r) => r.cost_usd, "num"],
    ], rows));
  },
  async trending(view) {
    const rows = await api("/api/trending");
    view.appendChild(table([
      ["نام", (r) => r.name], ["ماجرا", (r) => r.count, "num"],
      ["برابر عادی", (r) => r.ratio, "num"], ["زمان", (r) => time(r.detected_at)],
    ], rows));
  },
};

async function show(name) {
  document.querySelectorAll("nav button[data-view]").forEach((b) => b.classList.toggle("on", b.dataset.view === name));
  const view = $("view");
  view.replaceChildren();
  try {
    if (name === "pending_review" || name === "published") await views.articles(view, name);
    else await views[name](view);
  } catch (e) {
    view.appendChild(el("p", "خطا: " + e.message, "error"));
  }
}

function logout(message) {
  sessionStorage.removeItem(KEY);
  $("main").hidden = true;
  $("login").hidden = false;
  $("error").textContent = message || "";
}

$("token-form").addEventListener("submit", (event) => {
  event.preventDefault();
  sessionStorage.setItem(KEY, $("token").value.trim());
  $("token").value = "";
  start();
});
$("logout").addEventListener("click", () => logout());
document.querySelectorAll("nav button[data-view]").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));

function start() {
  if (!sessionStorage.getItem(KEY)) return;
  $("login").hidden = true;
  $("main").hidden = false;
  show("overview");
}
start();
