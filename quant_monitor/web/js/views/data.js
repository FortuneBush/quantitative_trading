// 数据：采集进度、历史采集记录、数据概况与运行配置。

import { api } from "../api.js";
import { card, empty } from "../components.js";
import { add, clear, h, icon } from "../dom.js";
import { int, shortDay, stamp } from "../format.js";

const MARK = { ok: "✓", failed: "✗", skipped: "–", running: "…", pending: "" };
const STATUS = { ok: ["全部成功", "down"], partial: ["部分成功", "warn"], failed: ["失败", "up"], running: ["进行中", "accent"],
  interrupted: ["被中断", "warn"], idle: ["空闲", ""] };

function stepList(steps) {
  if (!steps || !steps.length) return empty("还没有采集记录");
  return h("div", { class: "steps" }, ...steps.map((step) =>
    h("div", { class: "step " + step.status },
      h("span", { class: "mark" }, MARK[step.status] ?? ""),
      h("span", { class: "name" }, step.name),
      h("span", { class: "detail" }, step.detail || (step.status === "pending" ? "等待中" : step.status === "running" ? "进行中…" : "")),
      h("span", { class: "secs" }, step.seconds != null ? step.seconds + "s" : ""))));
}

function statusChip(status) {
  const [label, tone] = STATUS[status] || [status, ""];
  return h("span", { class: "chip " + tone }, label);
}

export async function render(root, params, app) {
  const [status, sync] = await Promise.all([api.status(), api.syncState()]);
  const current = h("div");
  const currentHint = h("span", { class: "hint" });
  const startButton = h("button", { class: "btn primary", type: "button", onclick: () => app.startSync(false) }, icon("refresh"), "立即采集");
  const forceButton = h("button", { class: "btn", type: "button", title: "忽略已有数据，全部重新采集", onclick: () => app.startSync(true) }, "强制重新采集");

  function drawCurrent(state) {
    clear(current).append(stepList(state.steps));
    currentHint.textContent = state.trade_day
      ? `交易日 ${state.trade_day} · ${state.running ? "进行中" : "结束于 " + stamp(state.finished_at)}`
      : "本次启动后尚未采集";
    startButton.disabled = forceButton.disabled = state.running;
  }
  const lastRun = sync.history[0];
  drawCurrent(sync.current.steps.length ? sync.current : lastRun ? { ...lastRun, running: false, trade_day: lastRun.trade_day } : sync.current);

  // 采集进行中时每秒刷新一次进度。
  let timer = null;
  const tick = async () => {
    try {
      const fresh = await api.syncState();
      if (fresh.current.steps.length) drawCurrent(fresh.current);
      if (fresh.current.running) timer = setTimeout(tick, 1200);
    } catch (error) {
      /* 下次再试 */
    }
  };
  const onSync = (event) => {
    if (event.detail.running) tick();
  };
  window.addEventListener("qd:sync", onSync);
  if (sync.current.running) tick();

  const data = status.data, market = status.market, config = status.config;
  const info = (label, value) => h("div", null, h("dt", null, label), h("dd", { style: { fontSize: "15px" } }, value));

  add(root, 
    h("header", { class: "page-head" },
      h("div", null, h("h1", null, "数据"),
        h("p", { class: "lede" }, "每个交易日收盘后自动采集一次；也可以随时手动触发。各步骤互相独立，失败的步骤可以重试补采。")),
      h("div", { class: "spacer" }),
      h("div", { class: "page-actions" }, forceButton, startButton)),
    h("div", { class: "grid cols-7-5" },
      h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "采集进度"), currentHint), current),
      h("div", null,
        card("数据概况", null, h("dl", { class: "kv" },
          info("最新复盘", data.latest_review_day ? shortDay(data.latest_review_day) : "—"),
          info("已有复盘", int(data.review_days) + " 天"),
          info("全市场快照", int(data.snapshot_days) + " 天"),
          info("证券名录", int(data.instruments) + " 只"),
          info("资讯", int(data.news_count) + " 条"),
          info("自选", int(data.watchlist) + " 只"))),
        card("运行状态", null, h("dl", { class: "kv" },
          info("数据源", config.data_provider === "mock" ? "模拟数据" : "AKShare"),
          info("市场状态", market.phase.label),
          info("交易日历", market.calendar_source === "exchange" ? "交易所日历" : "工作日近似"),
          info("自动采集", config.auto_sync ? "每日 " + config.daily_sync_time : "已关闭"),
          info("资讯间隔", config.news_poll_minutes + " 分钟"),
          info("下一交易日", shortDay(market.next_trading_day))),
          h("p", { class: "muted", style: { marginTop: "12px", fontSize: "12px", overflowWrap: "anywhere" } }, "数据库：" + data.database),
          config.data_provider === "mock"
            ? h("p", { class: "notice info", style: { marginTop: "12px", marginBottom: 0 } }, "当前是离线模拟数据（随机生成，没有真实含义）。用默认配置启动即可切换到真实数据。")
            : null))),
    card("采集记录", "最近 12 次", sync.history.length
      ? h("div", { class: "table-wrap" }, h("table", { class: "table compact" },
        h("thead", null, h("tr", null, h("th", null, "开始时间"), h("th", null, "交易日"), h("th", null, "结果"), h("th", null, "未成功的步骤"))),
        h("tbody", null, ...sync.history.map((run) => h("tr", null,
          h("td", { class: "num" }, stamp(run.started_at)),
          h("td", { class: "num" }, run.trade_day || "—"),
          h("td", null, statusChip(run.status)),
          h("td", { class: "sub" }, run.steps.filter((s) => s.status === "failed").map((s) => `${s.name}：${s.detail}`).join("；") || "—"))))))
      : empty("还没有采集记录")),
    h("p", { class: "disclaimer" },
      "数据通过 AKShare 取自东方财富、新浪、同花顺、财联社等公开页面，仅供个人研究使用；公开接口偶尔不稳定，程序会自动换源或在下次采集时补齐。",
      "全市场快照和板块数据只能在收盘后到次日开盘前采集，错过当天则无法补采。本平台只做研究分析，不连接券商、不会下单。"),
  );
  return () => {
    clearTimeout(timer);
    window.removeEventListener("qd:sync", onSync);
  };
}
