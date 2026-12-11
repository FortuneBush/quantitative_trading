// 个股详情：K 线、展望（因子 / 价位 / 风险）、相关资讯、历史预测记录。

import { api } from "../api.js";
import { klineOption, mountChart } from "../charts.js";
import { card, confidenceText, directionChip, divergeBar, empty, factorRows, levelLadder, newsList, outcomeMark, pctSpan } from "../components.js";
import { add, h, icon, toast } from "../dom.js";
import { DIRECTION, amount, isNum, pct, price, signed, tone } from "../format.js";

export async function render(root, params, app) {
  const symbol = params[0];
  if (!symbol) {
    location.hash = "#/watchlist";
    return;
  }
  const data = await api.stock(symbol);
  const last = data.last;

  const watchButton = h("button", { class: "btn" + (data.in_watchlist ? "" : " primary"), type: "button" },
    icon(data.in_watchlist ? "close" : "plus"), data.in_watchlist ? "移出自选" : "加入自选");
  watchButton.addEventListener("click", async () => {
    watchButton.disabled = true;
    try {
      if (data.in_watchlist) await api.removeWatch(data.symbol);
      else await api.addWatch(data.symbol);
      toast(data.in_watchlist ? "已移出自选" : "已加入自选");
      app.rerender();
    } catch (error) {
      toast(error.message, "error");
      watchButton.disabled = false;
    }
  });

  add(root, h("header", { class: "page-head" },
    h("div", null,
      h("a", { href: "#/watchlist", class: "btn ghost small", style: { marginLeft: "-10px", marginBottom: "6px" } }, icon("back"), "自选"),
      h("div", { class: "quote-head" },
        h("h1", null, data.name), h("span", { class: "code" }, data.symbol),
        last ? h("span", { class: "price " + tone(last.pct_change) }, price(last.close)) : null,
        last ? h("span", { class: "chg " + tone(last.pct_change) },
          isNum(last.pre_close) ? signed(last.close - last.pre_close) + "　" : "", pct(last.pct_change)) : null),
      h("p", { class: "lede" }, last ? `${last.day} 收盘 · 前复权` : "暂无日线数据")),
    h("div", { class: "spacer" }),
    h("div", { class: "page-actions" }, watchButton)));

  if (data.error) add(root, h("div", { class: "notice" }, data.error + "。以下为本地已有的数据。"));
  if (!data.bars.length) {
    add(root, h("section", { class: "card" }, empty("没有取到这只股票的日线", "数据源暂时不可用，或代码不存在。稍后重试。")));
    return;
  }

  const holder = h("div", { class: "chart tall" });
  const lineNames = ["MA5", "MA10", "MA20", "MA60"];
  add(root, h("section", { class: "card" },
    h("div", { class: "card-head" }, h("h2", null, "日 K 线"), h("span", { class: "hint" }, `${data.bars.length} 个交易日 · 滚轮缩放，拖动平移`),
      h("div", { class: "legend tools" }, ...lineNames.map((name, i) => h("span", null, h("i", { style: { background: `var(--series-${i + 1})` } }), name)))),
    holder,
    last ? h("dl", { class: "kv", style: { marginTop: "14px" } },
      kv("开盘", price(last.open)), kv("最高", price(last.high)), kv("最低", price(last.low)),
      kv("成交额", amount(last.amount)), kv("换手率", isNum(last.turnover_rate) ? last.turnover_rate.toFixed(2) + "%" : "—")) : null));
  const ind = data.indicators;
  app.onMount(() => mountChart(holder, (p) => klineOption(data.bars, { MA5: ind.ma5, MA10: ind.ma10, MA20: ind.ma20, MA60: ind.ma60 }, p)));

  const outlook = data.outlook;
  if (outlook) {
    const info = DIRECTION[outlook.direction];
    const m = outlook.metrics;
    add(root, 
      h("section", { class: "card" }, h("div", { class: "verdict" },
        h("div", { class: "call" },
          h("div", { class: "dir " + info.tone }, info.label),
          h("div", { class: "score" }, "综合分 ", h("b", { class: tone(outlook.score) }, (outlook.score > 0 ? "+" : "") + outlook.score.toFixed(0)),
            ` · 信心${confidenceText(outlook.confidence)}`),
          divergeBar(outlook.score, 100, true),
          h("div", { class: "scale" }, h("span", null, "−100 偏空"), h("span", null, "0"), h("span", null, "偏多 +100"))),
        h("div", null,
          h("h2", null, "下一交易日展望"),
          h("p", { class: "sub", style: { marginTop: "6px" } }, outlook.summary),
          h("dl", { class: "kv", style: { marginTop: "14px" } },
            kv("5 日涨跌", pctSpan(m.return5)), kv("20 日涨跌", pctSpan(m.return20)),
            kv("RSI(14)", isNum(m.rsi) ? m.rsi.toFixed(0) : "—"),
            kv("年化波动率", isNum(m.volatility) ? m.volatility.toFixed(0) + "%" : "—"),
            kv("60 日最大回撤", isNum(m.drawdown60) ? pct(m.drawdown60, 1) : "—")),
          outlook.risks.length
            ? h("div", { class: "chips", style: { marginTop: "14px" } }, ...outlook.risks.map((text) => h("span", { class: "chip warn" }, text)))
            : null))),
      h("div", { class: "grid cols-7-5" },
        card("判断依据", "每个因子 −2（偏空）到 +2（偏多）", factorRows(outlook.factors)),
        card("关键价位", "均线与 20 日高低点", levelLadder(outlook.levels),
          outlook.levels.expected_range
            ? h("p", { class: "muted", style: { marginTop: "10px", fontSize: "12.5px" } },
              `按 14 日平均波幅估算的正常波动区间：${price(outlook.levels.expected_range[0])} – ${price(outlook.levels.expected_range[1])}`)
            : null)));
  } else {
    add(root, h("div", { class: "notice info" }, "日线不足 30 根，暂时无法给出展望。"));
  }

  const history = data.forecast_history.filter((item) => item.outcome !== "pending");
  add(root, h("div", { class: "grid cols-7-5" },
    card("相关资讯", "按简称 / 代码自动关联", data.news.length
      ? newsList(data.news.map((item) => ({ ...item, symbols: [] })), { compact: true, showDay: true })
      : empty("暂无相关资讯", "加入自选后，每次采集会拉取这只股票的新闻")),
    card("历史预测", "已验证的记录", history.length
      ? h("table", { class: "table compact" },
        h("thead", null, h("tr", null, h("th", null, "目标日"), h("th", null, "判断"), h("th", { class: "right" }, "实际"), h("th", null, "结果"))),
        h("tbody", null, ...history.map((item) => h("tr", null,
          h("td", { class: "num" }, item.target_day), h("td", null, directionChip(item.direction)),
          h("td", { class: "right" }, pctSpan(item.actual_pct)), h("td", null, outcomeMark(item.outcome))))))
      : empty("还没有已验证的预测", "加入自选后，每天的展望会在次日自动验证"))));
  add(root, h("p", { class: "disclaimer" }, "展望为规则化打分，仅供研究参考，不构成投资建议。价格为前复权价，与行情软件的不复权价可能不同。"));
}

function kv(label, value) {
  return h("div", null, h("dt", null, label), h("dd", null, value));
}
