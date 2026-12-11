// 各页面共用的界面组件。

import { h, icon } from "./dom.js";
import { CONFIDENCE, DIRECTION, clock, dayLabel, isNum, pct, tone } from "./format.js";

export function card(title, hint, ...body) {
  const head = h("div", { class: "card-head" }, h("h2", null, title), hint ? h("span", { class: "hint" }, hint) : null);
  return h("section", { class: "card" }, head, ...body);
}

/** 给卡片标题右侧追加工具区。 */
export function withTools(cardEl, ...tools) {
  cardEl.querySelector(".card-head").append(h("div", { class: "tools" }, ...tools));
  return cardEl;
}

export function pctSpan(value, digits = 2) {
  return h("span", { class: "num " + tone(value) }, pct(value, digits));
}

export function stockCell(symbol, name) {
  return h("div", { class: "stock-cell" }, h("b", null, name || symbol), h("small", null, symbol));
}

export function gotoStock(symbol) {
  location.hash = "#/stock/" + symbol;
}

export function empty(title, text, action) {
  return h("div", { class: "empty" }, h("strong", null, title), text, action || null);
}

export function directionChip(direction) {
  const info = DIRECTION[direction] || DIRECTION.neutral;
  return h("span", { class: "chip " + (info.tone === "flat" ? "" : info.tone) }, info.label);
}

/** 以 0 为中心的双向条。value ∈ [-max, max] */
export function divergeBar(value, max, big = false) {
  const width = Math.min(50, (Math.abs(value) / max) * 50);
  return h("div", { class: "diverge" + (big ? " big" : "") },
    h("i", { class: value >= 0 ? "pos" : "neg", style: { width: width + "%" } }));
}

export function segmented(options, current, onChange) {
  const wrap = h("div", { class: "seg", role: "tablist" });
  for (const [value, label] of options) {
    const button = h("button", { type: "button", class: value === current ? "active" : "", role: "tab" }, label);
    button.addEventListener("click", () => {
      wrap.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === button));
      onChange(value);
    });
    wrap.append(button);
  }
  return wrap;
}

/** 一条资讯。compact 用于卡片内的精简列表。 */
export function newsItem(item, { compact = false, showDay = false } = {}) {
  const title = item.url && /^https?:\/\//i.test(item.url)
    ? h("a", { href: item.url, target: "_blank", rel: "noopener noreferrer" }, item.title)
    : item.title;
  const flags = [];
  if (item.watchlist) flags.push(h("span", { class: "flag watch" }, "自选"));
  if (item.importance >= 3) flags.push(h("span", { class: "flag" }, "重要"));
  const meta = h("div", { class: "meta" }, h("span", { class: "source" }, item.source));
  if (item.sentiment > 0) meta.append(h("span", { class: "chip up", tip: "按关键词判断的文字倾向，不代表对股价的实际影响" }, "偏利好"));
  if (item.sentiment < 0) meta.append(h("span", { class: "chip down", tip: "按关键词判断的文字倾向，不代表对股价的实际影响" }, "偏利空"));
  for (const tag of (item.tags || []).slice(0, compact ? 2 : 4)) meta.append(h("span", { class: "chip" }, tag));
  for (const link of (item.symbols || []).slice(0, compact ? 2 : 5)) {
    meta.append(h("a", { class: "chip accent link", href: "#/stock/" + link.symbol }, link.name));
  }
  let body = null;
  if (item.content && !compact) {
    body = h("p", { class: "clamp" }, item.content);
    if (item.content.length > 90) {
      body.style.cursor = "pointer";
      body.title = "点击展开 / 收起";
      body.addEventListener("click", () => body.classList.toggle("clamp"));
    }
  }
  return h("article", { class: "news-item" + (item.importance >= 3 ? " important" : "") },
    h("div", { class: "time" }, showDay ? item.published_at.slice(5, 10) : clock(item.published_at)),
    h("div", null, h("h3", null, ...flags, title), body, meta));
}

/** 按日期分组的资讯列表。 */
export function newsList(items, { compact = false, showDay = false } = {}) {
  const list = h("div", { class: "news-list" + (compact ? " news-compact" : "") });
  let lastDay = null;
  for (const item of items) {
    const day = item.published_at.slice(0, 10);
    if (!compact && day !== lastDay) {
      list.append(h("div", { class: "news-day" }, dayLabel(day, true)));
      lastDay = day;
    }
    list.append(newsItem(item, { compact, showDay }));
  }
  return list;
}

/** 展望的因子明细。 */
export function factorRows(factors) {
  const total = factors.reduce((sum, f) => sum + f.weight, 0) || 1;
  return h("div", null, ...factors.map((f) =>
    h("div", { class: "factor" },
      h("div", { class: "name" }, f.name, h("small", null, "权重 " + Math.round((f.weight / total) * 100) + "%")),
      divergeBar(f.score, 2),
      h("div", { class: "score num " + tone(f.score) }, (f.score > 0 ? "+" : f.score < 0 ? "−" : "") + Math.abs(f.score).toFixed(1)),
      h("div", { class: "detail" }, f.detail))));
}

/** 关键价位阶梯（含现价）。 */
export function levelLadder(levels) {
  const wrap = h("div", { class: "levels" });
  let placed = false;
  const now = () => h("div", { class: "level-row now" }, h("span", null, "现价"), h("span", { class: "num" }, levels.last.toFixed(2)), h("span"));
  for (const level of levels.levels) {
    if (!placed && level.value < levels.last) {
      wrap.append(now());
      placed = true;
    }
    wrap.append(h("div", { class: "level-row" },
      h("span", null, level.name, h("span", { class: "role" }, level.role === "support" ? "支撑" : "压力")),
      h("span", { class: "num" }, level.value.toFixed(2)),
      h("span", { class: "dist num" }, pct(level.distance_pct))));
  }
  if (!placed) wrap.append(now());
  return wrap;
}

export function confidenceText(value) {
  return CONFIDENCE[value] || "—";
}

export function outcomeMark(outcome) {
  if (outcome === "hit") return h("span", { class: "outcome hit", tip: "命中" }, "✓");
  if (outcome === "miss") return h("span", { class: "outcome miss", tip: "未命中" }, "✗");
  if (outcome === "expired") return h("span", { class: "outcome miss", tip: "目标日没有行情，无法验证" }, "–");
  return h("span", { class: "outcome pending", tip: "待验证" }, "");
}

export function refreshButton(label, onClick) {
  const button = h("button", { class: "btn", type: "button" }, icon("refresh"), label);
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await onClick();
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

export { isNum };
