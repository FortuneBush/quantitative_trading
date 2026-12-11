// 消息：快讯与自选股新闻的时间线，支持按范围 / 倾向 / 分类 / 关键词筛选。

import { api } from "../api.js";
import { empty, newsList, refreshButton, segmented } from "../components.js";
import { add, clear, debounce, h, toast } from "../dom.js";
import { stamp } from "../format.js";

export async function render(root) {
  const filters = { scope: "all", sentiment: "", tag: "", q: "" };
  let items = [];
  let hasMore = false;

  const lede = h("p", { class: "lede" }, "财联社、新浪财经、同花顺等公开快讯，按规则自动分类并关联个股");
  const listCard = h("section", { class: "card flush" });
  const moreButton = h("button", { class: "btn block", type: "button", style: { marginTop: "14px" } }, "加载更多");
  const tagBar = h("div", { class: "chips" });

  async function load(append = false) {
    const params = { ...filters, limit: 40 };
    if (append && items.length) params.before = items[items.length - 1].id;
    try {
      const data = await api.news(params);
      items = append ? items.concat(data.items) : data.items;
      hasMore = data.has_more;
      if (data.last_refresh) lede.textContent = `上次拉取 ${stamp(data.last_refresh.at)} · 新增 ${data.last_refresh.inserted} 条 · 每隔几分钟自动更新`;
    } catch (error) {
      toast(error.message, "error");
    }
    draw();
  }

  function draw() {
    clear(listCard);
    if (!items.length) {
      listCard.append(empty("没有符合条件的消息", filters.scope === "watchlist" ? "自选股暂时没有相关资讯" : "换个筛选条件，或点右上角“立即拉取”"));
    } else {
      listCard.append(newsList(items));
    }
    moreButton.hidden = !hasMore;
  }

  async function loadTags() {
    try {
      const data = await api.newsTags();
      clear(tagBar);
      const add = (value, label) => {
        const chip = h("button", { type: "button", class: "chip link" + (filters.tag === value ? " accent" : "") }, label);
        chip.addEventListener("click", () => {
          filters.tag = filters.tag === value ? "" : value;
          tagBar.querySelectorAll(".chip").forEach((el) => el.classList.remove("accent"));
          if (filters.tag) chip.classList.add("accent");
          load();
        });
        tagBar.append(chip);
      };
      for (const tag of data.tags) add(tag.tag, `${tag.tag} ${tag.count}`);
    } catch (error) {
      /* 标签统计失败不影响列表 */
    }
  }

  const search = h("input", { class: "input search", type: "search", placeholder: "搜索标题或正文…", "aria-label": "搜索消息" });
  search.addEventListener("input", debounce(() => {
    filters.q = search.value.trim();
    load();
  }, 300));
  moreButton.addEventListener("click", () => load(true));

  add(root, 
    h("header", { class: "page-head" },
      h("div", null, h("h1", null, "消息"), lede),
      h("div", { class: "spacer" }),
      h("div", { class: "page-actions" }, refreshButton("立即拉取", async () => {
        try {
          const result = await api.refreshNews();
          toast(`获取 ${result.fetched} 条，新增 ${result.inserted} 条` + (result.errors.length ? `；${result.errors.join("；")}` : ""));
          await Promise.all([load(), loadTags()]);
        } catch (error) {
          toast(error.message, "error");
        }
      }))),
    h("div", { class: "filter-bar" },
      segmented([["all", "全部"], ["important", "重要"], ["watchlist", "自选相关"]], "all", (value) => { filters.scope = value; load(); }),
      segmented([["", "不限"], ["positive", "偏利好"], ["negative", "偏利空"]], "", (value) => { filters.sentiment = value; load(); }),
      h("div", { style: { flex: 1 } }),
      search),
    h("div", { style: { marginBottom: "14px" } }, tagBar),
    listCard,
    moreButton,
    h("p", { class: "disclaimer" }, "“偏利好 / 偏利空”和“重要”由关键词规则给出，只反映文字倾向，不代表对股价的实际影响；个股关联按简称匹配，可能有误。"),
  );
  await Promise.all([load(), loadTags()]);
}
