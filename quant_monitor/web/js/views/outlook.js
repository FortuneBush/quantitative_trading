// 次日展望：大盘综合判断、因子明细、关键价位、自选股展望、隔夜要闻与历史战绩。

import { api } from "../api.js";
import {
  card, confidenceText, directionChip, divergeBar, empty, factorRows, gotoStock, levelLadder,
  newsList, outcomeMark, pctSpan, stockCell,
} from "../components.js";
import { add, h } from "../dom.js";
import { DIRECTION, dayLabel, isNum, pct, price, ratio, shortDay, stamp, tone } from "../format.js";

export async function render(root, params, app) {
  let doc;
  try {
    doc = await api.outlook(params[0]);
  } catch (error) {
    if (error.status !== 404) throw error;
    add(root, h("div", { class: "hero-empty" },
      h("h2", null, "还没有展望数据"),
      h("p", null, "展望在每日采集完成后自动生成：基于当日收盘数据，给出下一交易日的判断。"),
      h("button", { class: "btn primary", type: "button", onclick: () => app.startSync() }, "开始采集")));
    return;
  }
  const record = await api.trackRecord().catch(() => null);

  add(root, h("header", { class: "page-head" },
    h("div", null,
      h("h1", null, `次日展望 · ${dayLabel(doc.target_day)}`),
      h("p", { class: "lede" }, `基于 ${doc.made_on} 收盘数据 · 生成于 ${stamp(doc.created_at)} · 规则打分，仅供研究参考`))));

  if (!doc.is_current) {
    add(root, h("div", { class: "notice" },
      h("span", null, `这份展望基于 ${doc.made_on} 的数据，最近一个已收盘交易日是 ${doc.latest_closed_day}。采集后会生成新的展望。`),
      h("button", { class: "btn small", type: "button", onclick: () => app.startSync() }, "立即采集")));
  }

  if (doc.market) {
    add(root, verdictCard(doc.market, doc),
      h("div", { class: "grid cols-7-5" },
        card("判断依据", "每个因子 −2（偏空）到 +2（偏多），按权重合成综合分", factorRows(doc.market.factors)),
        card("关键价位", `${doc.market.name} · 均线与 20 日高低点`, levelLadder(doc.market.levels),
          doc.market.levels.expected_range
            ? h("p", { class: "muted", style: { marginTop: "10px", fontSize: "12.5px" } },
              `按 14 日平均波幅估算的正常波动区间：${price(doc.market.levels.expected_range[0])} – ${price(doc.market.levels.expected_range[1])}`)
            : null)),
      h("div", { class: "grid cols-2" },
        card("情景推演", null, h("ul", { class: "bullets" }, ...doc.market.summary.scenarios.map((text) => h("li", null, text)))),
        card("明日关注", null, doc.market.summary.watch.length
          ? h("ul", { class: "bullets" }, ...doc.market.summary.watch.map((text) => h("li", null, text)))
          : empty("暂无特别提示"))));
  } else {
    add(root, h("div", { class: "notice" }, "基准指数当日行情缺失，未能生成大盘展望。"));
  }

  if (doc.indices.length) add(root, indicesCard(doc.indices));
  add(root, stocksCard(doc.stocks));
  add(root, h("div", { class: "grid cols-7-5" },
    card("收盘后要闻", `${shortDay(doc.made_on)} 15:00 之后 · 自选相关与重要度优先`,
      doc.overnight_news.length ? newsList(doc.overnight_news, { compact: true }) : empty("收盘后暂无入库的要闻")),
    recordCard(record, doc.rules)));
  add(root, h("p", { class: "disclaimer" },
    "展望由固定规则对趋势、动量、量能、广度、情绪和历史相似情形打分得出，属于统计意义上的参考，不是对涨跌的保证，也不是买卖建议。请结合自己的判断并控制风险。"));
}

function verdictCard(market, doc) {
  const info = DIRECTION[market.direction];
  const analog = market.analog;
  return h("section", { class: "card" }, h("div", { class: "verdict" },
    h("div", { class: "call" },
      h("div", { class: "dir " + info.tone }, info.label),
      h("div", { class: "score" }, "综合分 ", h("b", { class: tone(market.score) }, (market.score > 0 ? "+" : "") + market.score.toFixed(0)),
        ` · 信心${confidenceText(market.confidence)}`),
      divergeBar(market.score, 100, true),
      h("div", { class: "scale" }, h("span", null, "−100 偏空"), h("span", null, "0"), h("span", null, "偏多 +100"))),
    h("div", null,
      h("h2", null, market.summary.headline),
      h("p", { class: "sub", style: { marginTop: "8px" } },
        `${market.name} ${doc.made_on} 收于 ${price(market.base_close)}。`,
        analog && analog.enough
          ? `历史上处于“${analog.state}”状态共 ${analog.samples} 次，次日上涨概率 ${ratio(analog.up_probability)}，平均涨跌 ${pct(analog.mean_pct)}。`
          : ""),
      market.outcome !== "pending"
        ? h("p", { style: { marginTop: "10px" } }, outcomeMark(market.outcome), " 实际：", pctSpan(market.actual_pct),
          market.outcome === "hit" ? "，判断命中" : "，判断未命中")
        : h("p", { class: "muted", style: { marginTop: "10px", fontSize: "12.5px" } },
          `${dayLabel(doc.target_day)}收盘并采集后，会自动对照实际涨跌验证这次判断。`))));
}

function scoreCell(score) {
  return h("div", { style: { display: "grid", gridTemplateColumns: "92px 38px", gap: "8px", alignItems: "center" } },
    divergeBar(score, 100), h("span", { class: "num right " + tone(score) }, (score > 0 ? "+" : "") + score.toFixed(0)));
}

function indicesCard(indices) {
  return card("其他指数", "只看趋势、动量、量能与历史相似，不含市场广度",
    h("div", { class: "table-wrap" }, h("table", { class: "table" },
      h("thead", null, h("tr", null, h("th", null, "指数"), h("th", { class: "right" }, "收盘"), h("th", null, "判断"),
        h("th", null, "综合分"), h("th", null, "主要依据"), h("th", null, "验证"))),
      h("tbody", null, ...indices.map((item) => h("tr", null,
        h("td", null, h("b", null, item.name)),
        h("td", { class: "right num" }, price(item.base_close)),
        h("td", null, directionChip(item.direction)),
        h("td", null, scoreCell(item.score)),
        h("td", { class: "sub" }, item.factors.slice().sort((a, b) => Math.abs(b.score * b.weight) - Math.abs(a.score * a.weight))
          .slice(0, 2).map((f) => f.detail).join("；")),
        h("td", null, outcomeMark(item.outcome), isNum(item.actual_pct) ? h("span", { style: { marginLeft: "6px" } }, pctSpan(item.actual_pct)) : null)))))));
}

function stocksCard(stocks) {
  if (!stocks.length) {
    return card("自选股展望", null, empty("没有可用的自选股展望", "添加自选并采集后，这里会列出每只股票的判断",
      h("a", { class: "btn small", href: "#/watchlist" }, "管理自选")));
  }
  return card("自选股展望", `${stocks.length} 只 · 按综合分排序 · 点击查看详情`,
    h("div", { class: "table-wrap" }, h("table", { class: "table" },
      h("thead", null, h("tr", null, h("th", null, "股票"), h("th", { class: "right" }, "收盘"), h("th", null, "判断"),
        h("th", null, "综合分"), h("th", null, "主要依据"), h("th", null, "风险提示"), h("th", null, "验证"))),
      h("tbody", null, ...stocks.map((item) => h("tr", { class: "clickable", onclick: () => gotoStock(item.symbol) },
        h("td", null, stockCell(item.symbol, item.name)),
        h("td", { class: "right num" }, price(item.base_close)),
        h("td", null, directionChip(item.direction)),
        h("td", null, scoreCell(item.score)),
        h("td", { class: "sub" }, item.factors.slice().sort((a, b) => Math.abs(b.score * b.weight) - Math.abs(a.score * a.weight))
          .slice(0, 2).map((f) => f.detail).join("；")),
        h("td", { class: "sub" }, item.risks.length ? item.risks[0] : h("span", { class: "muted" }, "—")),
        h("td", { class: "nowrap" }, outcomeMark(item.outcome), isNum(item.actual_pct) ? h("span", { style: { marginLeft: "6px" } }, pctSpan(item.actual_pct)) : null)))))));
}

function recordCard(record, rules) {
  const names = { market: "大盘", index: "其他指数", stock: "自选股" };
  const tiles = h("dl", { class: "stat-tiles" });
  let any = false;
  for (const [key, label] of Object.entries(names)) {
    const group = record && record.stats[key];
    if (group) any = true;
    tiles.append(h("div", { class: "stat-tile" },
      h("dt", null, label + "命中率"),
      h("dd", null, group ? ratio(group.rate) : "—", h("small", null, group ? `${group.hits} / ${group.total} 次` : "尚无已验证的预测"))));
  }
  const history = record ? record.market_history.filter((item) => item.outcome !== "pending").slice(0, 12) : [];
  const body = [tiles];
  if (history.length) {
    body.push(h("div", { class: "table-wrap", style: { marginTop: "14px" } }, h("table", { class: "table compact" },
      h("thead", null, h("tr", null, h("th", null, "目标日"), h("th", null, "判断"), h("th", { class: "right" }, "综合分"),
        h("th", { class: "right" }, "实际涨跌"), h("th", null, "结果"))),
      h("tbody", null, ...history.map((item) => h("tr", null,
        h("td", { class: "num" }, item.target_day),
        h("td", null, directionChip(item.direction)),
        h("td", { class: "right num" }, (item.score > 0 ? "+" : "") + item.score.toFixed(0)),
        h("td", { class: "right" }, pctSpan(item.actual_pct)),
        h("td", null, outcomeMark(item.outcome))))))));
  } else if (!any) {
    body.push(h("p", { class: "muted", style: { marginTop: "12px", fontSize: "12.5px" } },
      "每次展望都会留痕，下一交易日收盘采集后自动验证。连续使用几天后，这里会显示真实的命中率。"));
  }
  body.push(h("p", { class: "muted", style: { marginTop: "12px", fontSize: "12px" } },
    `命中规则：偏多＝次日收涨；偏空＝次日收跌；震荡＝指数涨跌幅在 ±${rules.index_neutral_band}% 内（个股 ±${rules.stock_neutral_band}%）。`));
  return card("历史战绩", "预测留痕 · 事后验证", ...body);
}
