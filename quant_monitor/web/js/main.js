// 应用外壳：导航、路由、主题、采集状态轮询。
// 新增页面：在 views/ 下新建模块并导出 render(root, params, app)，然后在 ROUTES 里登记。

import { api } from "./api.js";
import { disposeCharts, refreshCharts } from "./charts.js";
import { clear, h, icon, installTooltip, toast } from "./dom.js";
import { shortDay } from "./format.js";
import * as dataView from "./views/data.js";
import * as newsView from "./views/news.js";
import * as outlookView from "./views/outlook.js";
import * as reviewView from "./views/review.js";
import * as stockView from "./views/stock.js";
import * as watchlistView from "./views/watchlist.js";

const ROUTES = {
  review: { view: reviewView, label: "每日复盘", icon: "review" },
  news: { view: newsView, label: "消息", icon: "news" },
  outlook: { view: outlookView, label: "次日展望", icon: "outlook" },
  watchlist: { view: watchlistView, label: "自选", icon: "watchlist" },
  data: { view: dataView, label: "数据", icon: "data" },
  stock: { view: stockView, parent: "watchlist" },
};

const root = document.getElementById("view");
const nav = document.getElementById("nav");
const syncCard = document.getElementById("sync-card");

let cleanup = null;
let renderToken = 0;
let wasRunning = false;
let pollTimer = null;
let mountQueue = [];

/** 传给每个页面的共享上下文。 */
const app = {
  status: null,
  async refreshStatus() {
    try {
      app.status = await api.status();
    } catch (error) {
      app.status = null;
    }
    renderSyncCard();
    return app.status;
  },
  async startSync(force = false) {
    try {
      await api.startSync(force);
      toast("已开始采集，完成后页面会自动刷新");
    } catch (error) {
      toast(error.message, "error");
    }
    await poll();
  },
  rerender: () => route(),
  /** 页面内容挂到文档之后才执行（图表需要知道容器尺寸）。 */
  onMount(fn) {
    mountQueue.push(fn);
  },
};

/* ---- 路由 --------------------------------------------------------------- */

function parseHash() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const name = ROUTES[parts[0]] ? parts[0] : "review";
  return { name, params: parts.slice(1).map(decodeURIComponent) };
}

async function route() {
  const { name, params } = parseHash();
  const token = ++renderToken;
  if (cleanup) {
    try { cleanup(); } catch (error) { /* 页面清理失败不影响切换 */ }
    cleanup = null;
  }
  disposeCharts();
  const active = ROUTES[name].parent || name;
  nav.querySelectorAll("a").forEach((a) => a.classList.toggle("active", a.dataset.route === active));
  clear(root);
  root.append(h("div", { class: "skeleton", style: { height: "120px" } }), h("div", { class: "skeleton", style: { height: "320px", marginTop: "16px" } }));
  window.scrollTo(0, 0);
  mountQueue = [];
  try {
    const stage = h("div");
    const result = await ROUTES[name].view.render(stage, params, app);
    if (token !== renderToken) {  // 渲染期间用户已切换到别的页面
      if (typeof result === "function") result();
      return;
    }
    clear(root).append(stage);
    for (const fn of mountQueue.splice(0)) fn();
    cleanup = typeof result === "function" ? result : null;
  } catch (error) {
    if (token !== renderToken) return;
    clear(root).append(h("div", { class: "hero-empty" }, h("h2", null, "页面加载失败"), h("p", null, error.message),
      h("button", { class: "btn", type: "button", onclick: () => route() }, "重试")));
  }
}

function buildNav() {
  for (const [name, def] of Object.entries(ROUTES)) {
    if (!def.label) continue;
    nav.append(h("a", { href: "#/" + name, "data-route": name }, icon(def.icon), h("span", null, def.label)));
  }
}

/* ---- 采集状态 ----------------------------------------------------------- */

function renderSyncCard() {
  clear(syncCard);
  const status = app.status;
  if (!status) {
    syncCard.append(h("strong", null, h("span", { class: "dot warn" }), "服务未连接"), h("small", null, "请确认程序仍在运行"));
    return;
  }
  const sync = status.sync, data = status.data;
  if (sync.running) {
    const steps = sync.steps || [];
    const done = steps.filter((s) => !["pending", "running"].includes(s.status)).length;
    const current = steps.find((s) => s.status === "running");
    syncCard.append(
      h("strong", null, h("span", { class: "dot busy" }), "正在采集"),
      h("div", { class: "progress" }, h("i", { style: { width: (steps.length ? (done / steps.length) * 100 : 5) + "%" } })),
      h("small", null, current ? current.name + "…" : "准备中…"));
    return;
  }
  if (!data.latest_review_day) {
    syncCard.append(h("strong", null, h("span", { class: "dot warn" }), "还没有数据"),
      h("button", { class: "btn primary small block", type: "button", onclick: () => app.startSync() }, "开始采集"));
    return;
  }
  if (data.review_is_current && !data.needs_sync) {
    syncCard.append(h("strong", null, h("span", { class: "dot ok" }), "数据已是最新"),
      h("small", null, `截至 ${shortDay(data.latest_review_day)} 收盘 · ${status.market.phase.label}`));
    return;
  }
  const inSession = ["trading", "auction", "lunch"].includes(status.market.phase.code);
  syncCard.append(
    h("strong", null, h("span", { class: "dot warn" }), data.review_is_current ? "数据不完整" : `数据截至 ${shortDay(data.latest_review_day)}`),
    h("small", null, inSession && data.review_is_current ? "盘中，收盘后自动采集" : "部分数据未采集到"),
    h("button", { class: "btn small block", type: "button", onclick: () => app.startSync() }, "立即采集"));
}

async function poll() {
  clearTimeout(pollTimer);
  const status = await app.refreshStatus();
  const running = Boolean(status && status.sync.running);
  if (wasRunning && !running) {
    toast(status && status.sync.status === "ok" ? "采集完成" : "采集结束，部分步骤未成功（见“数据”页）");
    route();
  }
  if (running !== wasRunning) window.dispatchEvent(new CustomEvent("qd:sync", { detail: { running } }));
  wasRunning = running;
  pollTimer = setTimeout(poll, running ? 1500 : 20000);
}

/* ---- 主题与时钟 --------------------------------------------------------- */

function currentTheme() {
  return document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
}

function setupTheme() {
  const button = document.getElementById("theme-toggle");
  const label = () => (button.textContent = currentTheme() === "dark" ? "浅色" : "深色");
  label();
  button.addEventListener("click", () => {
    const next = currentTheme() === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("qd-theme", next); } catch (error) { /* 隐私模式 */ }
    label();
    refreshCharts();
  });
}

function setupClock() {
  const el = document.getElementById("clock");
  const tick = () => {
    const now = new Date();
    el.textContent = now.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
  };
  tick();
  setInterval(tick, 20000);
}

buildNav();
setupTheme();
setupClock();
installTooltip();
window.addEventListener("hashchange", route);
poll().then(route);
