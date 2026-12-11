// 自选：搜索添加、列表（行情 + 走势 + 展望 + 备注）、移除。

import { api } from "../api.js";
import { sparkline } from "../charts.js";
import { directionChip, empty, gotoStock, pctSpan, stockCell } from "../components.js";
import { add, clear, debounce, h, icon, toast } from "../dom.js";
import { amount, isNum, price, shortDay, tone } from "../format.js";

export async function render(root, params, app) {
  const data = await api.watchlist();
  const tableCard = h("section", { class: "card flush" });

  add(root, 
    h("header", { class: "page-head" },
      h("div", null, h("h1", null, "自选"),
        h("p", { class: "lede" }, `${data.items.length} 只 · 行情截至 ${shortDay(data.day)} 收盘（前复权）` +
          (data.outlook_made_on ? ` · 展望基于 ${shortDay(data.outlook_made_on)}` : ""))),
      h("div", { class: "spacer" }),
      h("div", { class: "page-actions" }, searchBox(app))),
    tableCard,
    h("p", { class: "disclaimer" }, "新添加的股票会立即拉取日线；它的展望在下一次采集时生成。搜索名录来自最近一次全市场快照，名录为空时可直接输入 6 位代码。"),
  );
  drawTable(tableCard, data, app);
}

function drawTable(cardEl, data, app) {
  clear(cardEl);
  if (!data.items.length) {
    cardEl.append(empty("还没有自选股", "在右上角搜索股票名称或代码来添加"));
    return;
  }
  cardEl.append(h("div", { class: "table-wrap" }, h("table", { class: "table" },
    h("thead", null, h("tr", null, h("th", null, "股票"), h("th", { class: "right" }, "收盘"), h("th", { class: "right" }, "涨跌幅"),
      h("th", null, "近 30 日"), h("th", { class: "right" }, "成交额"), h("th", null, "展望"), h("th", null, "备注"), h("th"))),
    h("tbody", null, ...data.items.map((item) => row(item, app))))));
}

function row(item, app) {
  const note = h("input", { class: "note-input", value: item.note || "", placeholder: "添加备注…", maxLength: 200, "aria-label": "备注" });
  note.addEventListener("click", (event) => event.stopPropagation());
  note.addEventListener("change", async () => {
    try {
      await api.noteWatch(item.symbol, note.value.trim());
    } catch (error) {
      toast(error.message, "error");
    }
  });
  const remove = h("button", { class: "btn ghost icon small", type: "button", title: "移出自选", "aria-label": `移出自选 ${item.name}` }, icon("close"));
  remove.addEventListener("click", async (event) => {
    event.stopPropagation();
    if (!confirm(`把 ${item.name} 移出自选？`)) return;
    try {
      await api.removeWatch(item.symbol);
      toast(`已移出 ${item.name}`);
      app.rerender();
    } catch (error) {
      toast(error.message, "error");
    }
  });
  const outlook = item.outlook
    ? h("span", { tip: item.outlook.summary || "" }, directionChip(item.outlook.direction),
      h("span", { class: "num " + tone(item.outlook.score), style: { marginLeft: "8px", fontSize: "12.5px" } },
        (item.outlook.score > 0 ? "+" : "") + item.outlook.score.toFixed(0)))
    : h("span", { class: "muted" }, "下次采集后生成");
  return h("tr", { class: "clickable", onclick: () => gotoStock(item.symbol) },
    h("td", null, stockCell(item.symbol, item.name)),
    h("td", { class: "right num" }, isNum(item.close) ? price(item.close) : h("span", { class: "muted" }, "未取到")),
    h("td", { class: "right" }, pctSpan(item.pct_change)),
    h("td", { class: "spark-cell" }, sparkline(item.spark, { height: 30 })),
    h("td", { class: "right num sub" }, amount(item.amount)),
    h("td", null, outlook),
    h("td", null, note),
    h("td", { class: "right" }, remove));
}

/** 搜索并添加自选。 */
function searchBox(app) {
  const input = h("input", { class: "input", type: "search", placeholder: "搜索名称或代码，添加自选…", "aria-label": "搜索股票", autocomplete: "off" });
  const pop = h("div", { class: "search-pop", hidden: true });
  const wrap = h("div", { class: "search-add" }, input, pop);

  async function add(item) {
    pop.hidden = true;
    input.value = "";
    toast(`正在添加 ${item.name}…`);
    try {
      await api.addWatch(item.symbol);
      toast(`已添加 ${item.name}`);
      app.rerender();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  const search = debounce(async () => {
    const text = input.value.trim();
    if (!text) {
      pop.hidden = true;
      return;
    }
    try {
      const data = await api.searchStocks(text);
      clear(pop);
      if (!data.items.length) {
        pop.append(h("div", { class: "empty", style: { padding: "14px" } },
          data.catalogue_size ? "没有找到匹配的股票" : "名录尚未采集，请输入完整的 6 位代码"));
      }
      for (const item of data.items) {
        const button = h("button", { type: "button", disabled: item.in_watchlist },
          h("b", null, item.name), h("small", null, item.symbol),
          h("span", { class: "tail" }, item.in_watchlist ? "已在自选" : "添加"));
        button.addEventListener("click", () => add(item));
        pop.append(button);
      }
      pop.hidden = false;
    } catch (error) {
      toast(error.message, "error");
    }
  }, 220);

  input.addEventListener("input", search);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape") pop.hidden = true;
    if (event.key === "Enter") {
      const first = pop.querySelector("button:not(:disabled)");
      if (first && !pop.hidden) first.click();
    }
  });
  document.addEventListener("click", (event) => {
    if (!wrap.contains(event.target)) pop.hidden = true;
  });
  return wrap;
}
