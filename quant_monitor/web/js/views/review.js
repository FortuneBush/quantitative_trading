// 每日复盘：把后端生成的复盘文档（/api/reviews/{day}）渲染成一页。
// 每个 xxxCard(review) 负责一块内容，想调整版面或增减模块，改 render() 末尾的布局即可。

import { api } from "../api.js";
import { barOption, gauge, klineOption, lineOption, mountChart, sparkline } from "../charts.js";
import { card, empty, gotoStock, newsList, pctSpan, segmented, stockCell, withTools } from "../components.js";
import { add, clear, debounce, h, icon, toast } from "../dom.js";
import { amount, clock, dayLabel, int, isNum, pct, price, ratio, signed, stamp, tone } from "../format.js";

export async function render(root, params, app) {
  let review;
  try {
    review = await api.review(params[0]);
  } catch (error) {
    if (error.status !== 404) throw error;
    return renderEmpty(root, app, params[0]);
  }
  const isLatest = review.navigation.latest === review.day;

  add(root, 
    header(review, app, isLatest),
    coverageNotice(review, app, isLatest),
    summaryCard(review),
    h("div", { class: "grid index-grid", style: { "--cols": Math.min(review.indices.length, 6) } }, ...review.indices.map((item) => indexCard(item, (symbol) => chart.show(symbol)))),
  );
  const chart = indexChartCard(review, app);
  add(root, 
    h("div", { class: "grid cols-7-5" }, chart.el, breadthCard(review)),
    h("div", { class: "grid cols-7-5" }, ladderCard(review), hotCard(review)),
    h("div", { class: "grid cols-2" }, sectorsCard(review), trendCard(review, app)),
    h("div", { class: "grid cols-7-5" }, rankCard(review), watchCard(review)),
    h("div", { class: "grid cols-7-5" }, newsCard(review), journalCard(review)),
    h("p", { class: "disclaimer" },
      "数据来自公开接口，可能存在延迟、缺失或错误；涨跌停、情绪温度等为规则化统计。本页内容仅供个人研究复盘，不构成投资建议。"),
  );
}

/* ---- 空状态 ------------------------------------------------------------- */

function renderEmpty(root, app, day) {
  const running = app.status && app.status.sync.running;
  add(root, h("div", { class: "hero-empty" },
    h("h2", null, day ? `${day} 没有复盘数据` : "还没有复盘数据"),
    h("p", null, running
      ? "正在采集数据：指数、全市场快照、涨停池、板块、资讯……首次采集通常需要 2–3 分钟，完成后页面会自动刷新。"
      : "点击下面的按钮采集最近一个交易日的数据。首次采集通常需要 2–3 分钟。"),
    running ? h("button", { class: "btn", type: "button", disabled: true }, "采集中…")
      : h("button", { class: "btn primary", type: "button", onclick: () => app.startSync() }, "开始采集"),
    day ? h("p", { style: { marginTop: "14px" } }, h("a", { href: "#/review", class: "sub" }, "查看最新复盘")) : null));
}

/* ---- 页头 --------------------------------------------------------------- */

function header(review, app, isLatest) {
  const go = (day) => () => (location.hash = "#/review/" + day);
  const nav = review.navigation;
  return h("header", { class: "page-head" },
    h("div", null,
      h("h1", null, "每日复盘"),
      h("p", { class: "lede" }, `数据截至 ${review.day} 收盘 · 生成于 ${stamp(review.generated_at)}`)),
    h("div", { class: "spacer" }),
    h("div", { class: "page-actions" },
      h("div", { class: "date-nav" },
        h("button", { class: "btn ghost", type: "button", disabled: !nav.previous, onclick: nav.previous && go(nav.previous), title: "上一个交易日", "aria-label": "上一个交易日" }, icon("left")),
        h("span", { class: "label" }, dayLabel(review.day)),
        h("button", { class: "btn ghost", type: "button", disabled: !nav.next, onclick: nav.next && go(nav.next), title: "下一个交易日", "aria-label": "下一个交易日" }, icon("right"))),
      isLatest ? h("button", { class: "btn", type: "button", onclick: () => app.startSync(true), title: "重新采集当日全部数据并重新生成复盘" }, icon("refresh"), "重新采集") : null));
}

function coverageNotice(review, app, isLatest) {
  const names = { indices: "指数行情", snapshot: "全市场快照", limit_pool: "涨停池", sectors: "板块" };
  const missing = Object.entries(names).filter(([key]) => !review.coverage[key]).map(([, name]) => name);
  if (!missing.length) return null;
  return h("div", { class: "notice" },
    h("span", null, `这一天缺少：${missing.join("、")}。相关模块会显示为空。` + (isLatest ? "" : "全市场快照和板块只能在当日收盘后采集，过后无法补采。")),
    isLatest ? h("button", { class: "btn small", type: "button", onclick: () => app.startSync() }, "补采") : null);
}

/* ---- 摘要 --------------------------------------------------------------- */

function summaryCard(review) {
  const summary = review.summary;
  const main = h("div", null,
    h("h2", null, summary.headline),
    h("div", { class: "chips" }, ...summary.tags.map((tag) => h("span", { class: "chip accent" }, tag))),
    h("ul", null, ...summary.paragraphs.map((text) => h("li", null, text))));
  const sentiment = review.sentiment;
  const side = h("div", { class: "side" }, h("h3", null, "市场情绪温度"));
  if (sentiment) {
    side.append(gauge(sentiment.score, sentiment.label),
      h("div", { class: "gauge-scale" }, h("span", null, "冰点"), h("span", null, "中性"), h("span", null, "亢奋")));
  } else {
    side.append(empty("暂无", "缺少全市场快照，无法计算"));
  }
  return h("section", { class: "card" }, h("div", { class: "summary" }, main, side));
}

/* ---- 指数 --------------------------------------------------------------- */

function indexCard(item, onPick) {
  const cardEl = h("button", { class: "card index-card", type: "button", style: { textAlign: "left" }, onclick: () => onPick(item.symbol),
    title: "点击查看 K 线" });
  cardEl.append(h("div", { class: "name" }, h("span", null, item.name),
    item.above_ma20 == null ? null : h("span", { class: "chip", tip: "收盘价相对 20 日均线的位置" }, item.above_ma20 ? "20日线上" : "20日线下")));
  if (!isNum(item.close)) {
    cardEl.append(h("div", { class: "close muted" }, "—"), h("div", { class: "delta muted" }, "未采集到"));
    return cardEl;
  }
  cardEl.append(
    h("div", { class: "close " + tone(item.pct_change) }, price(item.close)),
    h("div", { class: "delta " + tone(item.pct_change) }, h("span", null, signed(item.change)), h("span", null, pct(item.pct_change))),
    sparkline(item.spark, { tone: "flat" }));
  return cardEl;
}

function indexChartCard(review, app) {
  const holder = h("div", { class: "chart", style: { height: "340px" } });
  const title = h("h2", null, "指数走势");
  const hint = h("span", { class: "hint" });
  const legend = h("div", { class: "legend tools" },
    ...["MA5", "MA20", "MA60"].map((name, i) => h("span", null, h("i", { style: { background: `var(--series-${[1, 2, 4][i]})` } }), name)));
  const el = h("section", { class: "card" }, h("div", { class: "card-head" }, title, hint, legend), holder);
  let chart = null;

  async function show(symbol) {
    try {
      const data = await api.indexBars(symbol, 250);
      const bars = data.bars.filter((bar) => bar.day <= review.day);
      title.textContent = data.name;
      hint.textContent = `日 K · 截至 ${review.day}`;
      if (chart) chart.dispose();
      const lines = { MA5: data.indicators.ma5, MA20: data.indicators.ma20, MA60: data.indicators.ma60 };
      for (const key of Object.keys(lines)) lines[key] = lines[key].slice(0, bars.length);
      chart = mountChart(holder, (p) => {
        const option = klineOption(bars, lines, { ...p, series: [p.series[0], p.series[1], p.series[3]] }, { window: 90 });
        return option;
      });
    } catch (error) {
      clear(holder).append(empty("指数走势加载失败", error.message));
    }
  }
  const first = review.indices.find((item) => isNum(item.close)) || review.indices[0];
  app.onMount(() => show(first.symbol));
  return { el, show };
}

/* ---- 涨跌分布 ----------------------------------------------------------- */

function breadthCard(review) {
  const breadth = review.breadth;
  if (!breadth) return card("涨跌分布", null, empty("暂无全市场数据", "全市场快照在收盘后采集"));
  const total = breadth.up + breadth.flat + breadth.down || 1;
  const peak = Math.max(...breadth.distribution.map((b) => b.count), 1);
  const turnover = review.turnover || {};
  const el = card("涨跌分布", `共 ${int(breadth.total)} 只`,
    h("div", { class: "split-bar", role: "img", "aria-label": `上涨 ${breadth.up}，平盘 ${breadth.flat}，下跌 ${breadth.down}` },
      h("i", { class: "u", style: { width: (breadth.up / total) * 100 + "%" } }),
      h("i", { class: "f", style: { width: (breadth.flat / total) * 100 + "%" } }),
      h("i", { class: "d", style: { width: (breadth.down / total) * 100 + "%" } })),
    h("div", { class: "split-legend" },
      h("span", { class: "up" }, h("b", null, int(breadth.up)), "上涨"),
      h("span", { class: "flat" }, int(breadth.flat) + " 平"),
      h("span", { class: "down" }, "下跌", h("b", { style: { marginLeft: "4px", marginRight: 0 } }, int(breadth.down)))),
    h("div", { class: "histo" }, ...breadth.distribution.map((bucket, i) =>
      h("div", { class: "col " + (i < 5 ? "d" : i > 5 ? "u" : ""), tip: `${bucket.label}：${bucket.count} 只（${((bucket.count / breadth.total) * 100).toFixed(1)}%）` },
        h("span", { class: "val" }, bucket.count),
        h("div", { class: "bar", style: { height: Math.max(2, (bucket.count / peak) * 100) + "%" } })))),
    h("div", { class: "histo-axis" }, ...breadth.distribution.map((bucket) => h("span", null, bucket.label.replace("%", "")))),
    h("dl", { class: "kv", style: { marginTop: "18px" } },
      kv("涨停 / 跌停", h("span", null, h("span", { class: "up" }, int(breadth.limit_up)), " / ", h("span", { class: "down" }, int(breadth.limit_down)))),
      kv("涨跌中位数", pctSpan(breadth.median_pct)),
      kv("涨超 5% / 跌超 5%", `${int(breadth.up5)} / ${int(breadth.down5)}`),
      kv(`${turnover.label || "全市场"}成交`, h("span", null, amount(turnover.amount),
        isNum(turnover.change_pct) ? h("small", { class: tone(turnover.change_pct) }, pct(turnover.change_pct, 1)) : null))));
  return el;
}

function kv(label, value) {
  return h("div", null, h("dt", null, label), h("dd", null, value));
}

/* ---- 连板梯队与热点 ----------------------------------------------------- */

function ladderCard(review) {
  const limit = review.limit;
  if (!limit) return card("连板梯队", null, empty("涨停池未采集到", "数据源暂时不可用时会出现，可稍后点“补采”"));
  const rows = limit.ladder.map((level) => {
    const stocks = h("div", { class: "stocks" });
    const first = level.boards === 1;
    const visible = first ? 14 : 99;
    level.stocks.forEach((stock, i) => {
      const chip = h("span", { class: "ladder-stock", onclick: () => gotoStock(stock.symbol), hidden: i >= visible,
        tip: [`${stock.name} ${stock.symbol}`, stock.industry ? "行业：" + stock.industry : null,
          stock.first_time ? "首次封板 " + stock.first_time : null,
          isNum(stock.seal_amount) ? "封单 " + amount(stock.seal_amount) : null,
          isNum(stock.open_count) && stock.open_count > 0 ? "炸板 " + stock.open_count + " 次" : null,
          stock.stat ? "涨停统计 " + stock.stat : null].filter(Boolean).join("\n") },
        stock.name, stock.industry ? h("small", null, stock.industry) : null);
      stocks.append(chip);
    });
    if (level.stocks.length > visible) {
      const more = h("button", { class: "more-toggle", type: "button" }, `展开全部 ${level.stocks.length} 只`);
      more.addEventListener("click", () => {
        stocks.querySelectorAll("[hidden]").forEach((el) => (el.hidden = false));
        more.remove();
      });
      stocks.append(more);
    }
    return h("div", { class: "ladder-row" },
      h("div", { class: "level" + (first ? " first" : "") }, first ? "首板" : level.boards + " 板"), stocks);
  });
  const hint = `涨停 ${limit.up_count} · 跌停 ${limit.down_count} · 炸板 ${limit.broken_count}` +
    (isNum(limit.seal_rate) ? ` · 封板率 ${ratio(limit.seal_rate)}` : "");
  return card("连板梯队", hint, rows.length ? h("div", { class: "ladder" }, ...rows) : empty("当日没有涨停股"));
}

function hotCard(review) {
  const limit = review.limit;
  if (!limit) return card("涨停热点", null, empty("暂无数据"));
  const previous = limit.prev_performance;
  const body = [
    limit.industries.length
      ? h("div", { class: "hot-list" }, ...limit.industries.map((item) =>
        h("div", { class: "hot-row", tip: item.stocks.join("、") },
          h("span", null, item.name), h("span", { class: "count" }, item.count), h("span", { class: "names" }, item.stocks.join("、")))))
      : empty("当日没有涨停股"),
  ];
  if (previous) {
    body.push(h("dl", { class: "kv", style: { marginTop: "18px", paddingTop: "14px", borderTop: "1px solid var(--border)" } },
      kv("昨日涨停今日平均", pctSpan(previous.avg_pct)),
      kv("其中上涨占比", ratio(previous.up_ratio)),
      kv("晋级连板", h("span", null, previous.continued, h("small", null, `/ ${previous.count} 只`)))));
  }
  if (limit.down.length) {
    body.push(h("p", { class: "sub", style: { marginTop: "14px", fontSize: "12.5px" } },
      h("span", { class: "down", style: { fontWeight: 600 } }, `跌停 ${limit.down_count} 只：`),
      limit.down.slice(0, 12).map((stock) => stock.name).join("、") + (limit.down_count > 12 ? " 等" : "")));
  }
  return card("涨停热点", "按所属行业统计涨停家数", ...body);
}

/* ---- 板块 --------------------------------------------------------------- */

function sectorsCard(review) {
  const sectors = review.sectors || {};
  if (!sectors.industry && !sectors.concept) return card("板块表现", null, empty("板块数据未采集到", "板块数据在收盘后采集"));
  let kind = sectors.industry ? "industry" : "concept";
  let side = "top";
  const body = h("div", { class: "bars" });
  const hint = h("span", { class: "hint" });

  function draw() {
    const group = sectors[kind];
    clear(body);
    if (!group) {
      body.append(empty("暂无数据"));
      return;
    }
    hint.textContent = `${group.count} 个板块 · ${group.up} 涨 ${group.down} 跌`;
    const peak = Math.max(...group.top.concat(group.bottom).map((item) => Math.abs(item.pct_change)), 0.01);
    for (const item of group[side]) {
      const extra = [item.leader_name ? `领涨 ${item.leader_name} ${pct(item.leader_pct)}` : null,
        isNum(item.amount) ? "成交 " + amount(item.amount) : null,
        isNum(item.net_inflow) ? "净流入 " + signedAmount(item.net_inflow) : null].filter(Boolean).join(" · ");
      body.append(h("div", { class: "bar-row " + (item.pct_change >= 0 ? "u" : "d"), tip: `${item.name} ${pct(item.pct_change)}\n${extra.replaceAll(" · ", "\n")}` },
        h("span", { class: "name" }, item.name),
        h("div", { class: "track" }, h("i", { style: { width: (Math.abs(item.pct_change) / peak) * 100 + "%" } })),
        h("span", { class: "num right " + tone(item.pct_change) }, pct(item.pct_change)),
        extra ? h("span", { class: "extra" }, extra) : null));
    }
  }
  const el = h("section", { class: "card" },
    h("div", { class: "card-head" }, h("h2", null, "板块表现"), hint,
      h("div", { class: "tools" },
        segmented([["industry", "行业"], ["concept", "概念"]], kind, (value) => { kind = value; draw(); }),
        segmented([["top", "领涨"], ["bottom", "领跌"]], side, (value) => { side = value; draw(); }))),
    body);
  draw();
  return el;
}

function signedAmount(value) {
  return (value > 0 ? "+" : value < 0 ? "−" : "") + amount(Math.abs(value));
}

/* ---- 趋势 --------------------------------------------------------------- */

function trendCard(review, app) {
  const holder = h("div", { class: "chart", style: { height: "250px" } });
  const trend = review.trend || [];
  let chart = null;
  const metrics = {
    sentiment: () => lineSeries("情绪温度", (x) => x.sentiment, { min: 0, max: 100 }),
    amount: () => (p) => barOption(points((x) => x.amount), p, { name: "成交额" }),
    limit_up: () => (p) => barOption(points((x) => x.limit_up), p, { name: "涨停家数", format: (v) => (isNum(v) ? String(Math.round(v)) : "—") }),
  };
  const points = (pick) => trend.map((x) => ({ day: x.day, value: isNum(pick(x)) ? pick(x) : null }));
  const lineSeries = (name, pick, range) => (p) => lineOption(points(pick), p, { name, ...range });

  function draw(metric) {
    if (chart) chart.dispose();
    chart = mountChart(holder, metrics[metric]());
  }
  const components = review.sentiment
    ? h("div", { class: "chips", style: { marginTop: "12px" } }, ...review.sentiment.components.map((part) =>
      h("span", { class: "chip", tip: `情绪分项（权重 ${part.weight}）：折算分 ${(part.value * 100).toFixed(0)} / 100` }, `${part.name} ${part.display}`)))
    : null;
  const el = h("section", { class: "card" },
    h("div", { class: "card-head" }, h("h2", null, "近期趋势"),
      h("span", { class: "hint" }, trend.length < 5 ? `已累积 ${trend.length} 个交易日，随每日采集增加` : `近 ${trend.length} 个交易日`),
      h("div", { class: "tools" }, segmented([["sentiment", "情绪"], ["amount", "成交额"], ["limit_up", "涨停"]], "sentiment", draw))),
    holder, components);
  app.onMount(() => draw("sentiment"));
  return el;
}

/* ---- 排行与自选 --------------------------------------------------------- */

function stockTable(rows, { rank = true } = {}) {
  return h("div", { class: "table-wrap" }, h("table", { class: "table compact" },
    h("thead", null, h("tr", null, rank ? h("th") : null, h("th", null, "股票"), h("th", { class: "right" }, "收盘"),
      h("th", { class: "right" }, "涨跌幅"), h("th", { class: "right" }, "成交额"))),
    h("tbody", null, ...rows.map((row, i) =>
      h("tr", { class: "clickable", onclick: () => gotoStock(row.symbol) },
        rank ? h("td", { class: "rank" }, i + 1) : null,
        h("td", null, stockCell(row.symbol, row.name)),
        h("td", { class: "right num" }, price(row.close)),
        h("td", { class: "right" }, pctSpan(row.pct_change)),
        h("td", { class: "right num sub" }, amount(row.amount)))))));
}

function rankCard(review) {
  const rankings = review.rankings;
  if (!rankings) return card("个股排行", null, empty("暂无全市场数据"));
  const body = h("div");
  const draw = (key) => clear(body).append(stockTable(rankings[key]));
  const el = h("section", { class: "card" },
    h("div", { class: "card-head" }, h("h2", null, "个股排行"),
      h("div", { class: "tools" }, segmented([["gainers", "涨幅榜"], ["losers", "跌幅榜"], ["amount", "成交额榜"]], "gainers", draw))),
    body);
  draw("gainers");
  return el;
}

function watchCard(review) {
  const rows = [...review.watchlist].sort((a, b) => (b.pct_change ?? -99) - (a.pct_change ?? -99));
  const el = card("自选表现", rows.length ? `${rows.length} 只` : null,
    rows.length ? stockTable(rows, { rank: false }) : empty("还没有自选股", "到“自选”页添加关注的股票",
      h("a", { class: "btn small", href: "#/watchlist" }, "去添加")));
  return withTools(el, h("a", { class: "btn ghost small", href: "#/watchlist" }, "管理"));
}

/* ---- 要闻与笔记 --------------------------------------------------------- */

function newsCard(review) {
  const el = card("当日要闻", "自选相关与重要度优先",
    review.news.length ? newsList(review.news, { compact: true }) : empty("当日没有入库的资讯", "资讯从首次启动后开始累积"));
  return withTools(el, h("a", { class: "btn ghost small", href: "#/news" }, "全部消息"));
}

function journalCard(review) {
  const state = h("span", { class: "hint" }, "自动保存");
  const area = h("textarea", { class: "input", rows: 11, placeholder:
    "写下今天的复盘：\n· 今天市场的主线是什么？\n· 我的持仓 / 自选表现如何，为什么？\n· 哪些判断对了，哪些错了？\n· 明天的计划与应对" });
  area.disabled = true;
  api.journal(review.day).then((note) => {
    area.value = note.content;
    area.disabled = false;
    if (note.updated_at) state.textContent = "上次保存 " + stamp(note.updated_at);
  }).catch(() => (state.textContent = "笔记读取失败"));
  const save = debounce(async () => {
    try {
      const note = await api.saveJournal(review.day, area.value);
      state.textContent = note.updated_at ? "已保存 " + clock(note.updated_at) : "已清空";
    } catch (error) {
      state.textContent = "保存失败";
      toast("笔记保存失败：" + error.message, "error");
    }
  }, 700);
  area.addEventListener("input", () => {
    state.textContent = "正在输入…";
    save();
  });
  return h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "复盘笔记"), state), area);
}
