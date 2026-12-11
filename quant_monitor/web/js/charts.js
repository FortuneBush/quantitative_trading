// 图表：小图（走势线、温度计）手写 SVG；带坐标轴的图用内置的 ECharts。
// 颜色全部取自 CSS 变量，切换主题时调用 refreshCharts() 重绘。

import { s } from "./dom.js";
import { amount, isNum, pct, price } from "./format.js";

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

export function palette() {
  return {
    text: cssVar("--text"), text2: cssVar("--text-2"), text3: cssVar("--text-3"),
    border: cssVar("--border"), surface: cssVar("--surface"), surface3: cssVar("--surface-3"),
    up: cssVar("--up-mark"), down: cssVar("--down-mark"), accent: cssVar("--accent"),
    series: [cssVar("--series-1"), cssVar("--series-2"), cssVar("--series-3"), cssVar("--series-4")],
  };
}

/* ---- 手写 SVG ---------------------------------------------------------- */

/** 迷你走势线。values 为升序收盘价；tone 缺省按区间涨跌着色，传 "flat" 则用中性色只表达形态。 */
export function sparkline(values, { height = 36, tone = null } = {}) {
  const points = (values || []).filter(isNum);
  const svg = s("svg", { class: "spark", viewBox: `0 0 100 ${height}`, preserveAspectRatio: "none", "aria-hidden": "true" });
  svg.style.height = height + "px";
  if (points.length < 2) return svg;
  const min = Math.min(...points), max = Math.max(...points);
  const span = max - min || 1;
  const coords = points.map((v, i) => [(i / (points.length - 1)) * 100, 2 + (1 - (v - min) / span) * (height - 4)]);
  const line = coords.map(([x, y], i) => (i ? "L" : "M") + x.toFixed(2) + " " + y.toFixed(2)).join(" ");
  svg.classList.add(tone || (points[points.length - 1] >= points[0] ? "up" : "down"));
  svg.append(
    s("path", { class: "area", d: `${line} L100 ${height} L0 ${height} Z` }),
    s("path", { class: "line", d: line }),
  );
  return svg;
}

/** 半圆温度计：score 0–100。 */
export function gauge(score, label) {
  const radius = 86, length = Math.PI * radius;
  const arc = `M14 100 A${radius} ${radius} 0 0 1 186 100`;
  const value = Math.max(0, Math.min(100, score));
  const color = value >= 60 ? "var(--up-mark)" : value < 40 ? "var(--down-mark)" : "var(--accent)";
  const wrap = document.createElement("div");
  wrap.className = "gauge";
  wrap.append(
    s("svg", { viewBox: "0 0 200 108", role: "img", "aria-label": `情绪温度 ${value.toFixed(0)}，${label}` },
      s("path", { class: "track", d: arc }),
      s("path", { class: "value", d: arc, stroke: color, "stroke-dasharray": length.toFixed(1),
        "stroke-dashoffset": (length * (1 - value / 100)).toFixed(1) }),
    ),
  );
  const center = document.createElement("div");
  center.className = "center";
  const big = document.createElement("b");
  big.textContent = value.toFixed(0);
  const small = document.createElement("span");
  small.textContent = label;
  center.append(big, small);
  wrap.append(center);
  return wrap;
}

/* ---- ECharts ----------------------------------------------------------- */

const live = new Set();

/** 在 el 上创建图表；build(palette) 返回 ECharts option。 */
export function mountChart(el, build) {
  if (!window.echarts) {
    el.textContent = "图表库未加载";
    return null;
  }
  const chart = window.echarts.init(el, null, { renderer: "canvas" });
  const entry = { chart, build };
  chart.setOption(build(palette()));
  entry.observer = new ResizeObserver(() => chart.resize());
  entry.observer.observe(el);
  live.add(entry);
  return chart;
}

export function disposeCharts() {
  for (const entry of live) {
    entry.observer.disconnect();
    entry.chart.dispose();
  }
  live.clear();
}

export function refreshCharts() {
  for (const entry of live) entry.chart.setOption(entry.build(palette()), true);
}

function baseAxis(p) {
  return {
    axisLine: { lineStyle: { color: p.border } },
    axisTick: { show: false },
    axisLabel: { color: p.text3, fontSize: 11 },
    splitLine: { lineStyle: { color: p.border, type: "dashed" } },
  };
}

function tooltipStyle(p) {
  return {
    backgroundColor: p.surface, borderColor: p.border, borderWidth: 1, padding: [8, 10],
    textStyle: { color: p.text, fontSize: 12 }, extraCssText: "box-shadow:0 8px 24px rgba(0,0,0,.14);border-radius:8px;",
  };
}

const row = (label, value, color) =>
  `<div style="display:flex;justify-content:space-between;gap:18px"><span>${color ? `<i style="display:inline-block;width:8px;height:2px;background:${color};margin-right:5px;vertical-align:middle"></i>` : ""}${label}</span><b style="font-weight:600">${value}</b></div>`;

/**
 * K 线 + 均线 + 成交量。bars 为升序日线；lines 为 {名称: 等长序列}。
 * 价格与成交量放在上下两个独立坐标区，不共用纵轴。
 */
export function klineOption(bars, lines, p, { window: size = 120 } = {}) {
  const days = bars.map((b) => b.day);
  const candles = bars.map((b) => [b.open ?? b.close, b.close, b.low ?? b.close, b.high ?? b.close]);
  const rising = bars.map((b) => b.close >= (b.open ?? b.close));
  const names = Object.keys(lines || {});
  const start = Math.max(0, 100 - (size / Math.max(bars.length, 1)) * 100);
  return {
    animation: false,
    grid: [
      { left: 58, right: 14, top: 12, height: "63%" },
      { left: 58, right: 14, top: "74%", height: "13%" },
    ],
    axisPointer: { link: [{ xAxisIndex: "all" }], label: { backgroundColor: p.text2 } },
    tooltip: {
      trigger: "axis", axisPointer: { type: "cross", lineStyle: { color: p.text3 } }, ...tooltipStyle(p),
      formatter(params) {
        const i = params[0].dataIndex, b = bars[i];
        const tone = (b.pct_change || 0) >= 0 ? p.up : p.down;
        const out = [`<div style="margin-bottom:4px;color:${p.text2}">${b.day}</div>`];
        out.push(row("收盘", `<span style="color:${tone}">${price(b.close)}　${pct(b.pct_change)}</span>`));
        out.push(row("开 / 高 / 低", `${price(b.open)} / ${price(b.high)} / ${price(b.low)}`));
        if (isNum(b.amount)) out.push(row("成交额", amount(b.amount)));
        else if (isNum(b.volume)) out.push(row("成交量", amount(b.volume) + " 股"));
        if (isNum(b.turnover_rate)) out.push(row("换手率", b.turnover_rate.toFixed(2) + "%"));
        names.forEach((name, k) => {
          if (isNum(lines[name][i])) out.push(row(name, price(lines[name][i]), p.series[k % 4]));
        });
        return out.join("");
      },
    },
    xAxis: [
      { type: "category", data: days, boundaryGap: true, ...baseAxis(p), splitLine: { show: false }, axisLabel: { show: false } },
      { type: "category", data: days, gridIndex: 1, boundaryGap: true, ...baseAxis(p), splitLine: { show: false },
        axisLabel: { color: p.text3, fontSize: 11, formatter: (v) => v.slice(2) } },
    ],
    yAxis: [
      { scale: true, ...baseAxis(p), axisLine: { show: false } },
      { scale: true, gridIndex: 1, ...baseAxis(p), axisLine: { show: false }, splitNumber: 2,
        axisLabel: { color: p.text3, fontSize: 10, formatter: (v) => amount(v).replace(" ", "") } },
    ],
    dataZoom: [
      { type: "inside", xAxisIndex: [0, 1], start, end: 100 },
      { type: "slider", xAxisIndex: [0, 1], start, end: 100, height: 18, bottom: 6, borderColor: p.border,
        fillerColor: "rgba(120,140,200,0.15)", handleSize: "80%", textStyle: { color: p.text3, fontSize: 10 },
        dataBackground: { lineStyle: { color: p.text3 }, areaStyle: { color: p.surface3 } } },
    ],
    series: [
      { name: "K线", type: "candlestick", data: candles, barMaxWidth: 14,
        itemStyle: { color: p.up, color0: p.down, borderColor: p.up, borderColor0: p.down } },
      ...names.map((name, k) => ({
        name, type: "line", data: lines[name], showSymbol: false, smooth: false, connectNulls: false,
        lineStyle: { width: 1.3, color: p.series[k % 4] }, itemStyle: { color: p.series[k % 4] }, z: 3,
      })),
      { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, barMaxWidth: 14,
        data: bars.map((b, i) => ({ value: b.volume, itemStyle: { color: rising[i] ? p.up : p.down, opacity: 0.75 } })) },
    ],
  };
}

/** 单序列折线（如情绪温度走势）。points: [{day, value}] */
export function lineOption(points, p, { name, min, max, unit = "", bands } = {}) {
  return {
    animation: false,
    grid: { left: 34, right: 12, top: 12, bottom: 24 },
    tooltip: { trigger: "axis", ...tooltipStyle(p),
      formatter: (items) => `${items[0].axisValue}<br><b>${name} ${isNum(items[0].value) ? items[0].value.toFixed(0) + unit : "—"}</b>` },
    xAxis: { type: "category", data: points.map((x) => x.day.slice(5)), ...baseAxis(p), splitLine: { show: false }, boundaryGap: false },
    yAxis: { type: "value", min, max, ...baseAxis(p), axisLine: { show: false }, splitNumber: 4 },
    series: [{
      type: "line", name, data: points.map((x) => x.value), showSymbol: points.length <= 12, symbolSize: 6, connectNulls: true,
      lineStyle: { width: 2, color: p.accent }, itemStyle: { color: p.accent },
      markArea: bands ? { silent: true, data: bands.map(([from, to, color]) => [{ yAxis: from, itemStyle: { color } }, { yAxis: to }]) } : undefined,
    }],
  };
}

/** 单序列柱状（如成交额走势）。points: [{day, value}] */
export function barOption(points, p, { name, format = amount } = {}) {
  return {
    animation: false,
    grid: { left: 52, right: 12, top: 12, bottom: 24 },
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" }, ...tooltipStyle(p),
      formatter: (items) => `${items[0].axisValue}<br><b>${name} ${format(items[0].value)}</b>` },
    xAxis: { type: "category", data: points.map((x) => x.day.slice(5)), ...baseAxis(p), splitLine: { show: false } },
    yAxis: { type: "value", ...baseAxis(p), axisLine: { show: false }, splitNumber: 3,
      axisLabel: { color: p.text3, fontSize: 11, formatter: (v) => format(v).replace(" ", "") } },
    series: [{
      type: "bar", name, barMaxWidth: 18,
      data: points.map((x, i) => ({ value: x.value, itemStyle: { color: p.accent, opacity: i === points.length - 1 ? 1 : 0.45, borderRadius: [4, 4, 0, 0] } })),
    }],
  };
}
