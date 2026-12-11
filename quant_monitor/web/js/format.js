// 数字与日期的展示格式。缺失值统一显示为 “—”，不显示 0。

const DASH = "—";
const WEEKDAYS = "日一二三四五六";

export const isNum = (value) => typeof value === "number" && Number.isFinite(value);

/** 带正负号的百分比：+1.23% / −0.65% */
export function pct(value, digits = 2) {
  if (!isNum(value)) return DASH;
  const text = Math.abs(value).toFixed(digits) + "%";
  return value > 0 ? "+" + text : value < 0 ? "−" + text : text;
}

/** 带正负号的数值 */
export function signed(value, digits = 2) {
  if (!isNum(value)) return DASH;
  const text = Math.abs(value).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  return value > 0 ? "+" + text : value < 0 ? "−" + text : text;
}

/** 涨跌对应的样式类 */
export function tone(value) {
  if (!isNum(value) || value === 0) return "flat";
  return value > 0 ? "up" : "down";
}

export function price(value, digits = 2) {
  if (!isNum(value)) return DASH;
  return value.toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

export function int(value) {
  return isNum(value) ? Math.round(value).toLocaleString("zh-CN") : DASH;
}

/** 金额（元）→ 1.71 万亿 / 8520 亿 / 3.2 亿 / 4500 万 */
export function amount(value) {
  if (!isNum(value)) return DASH;
  const abs = Math.abs(value);
  if (abs >= 1e12) return (value / 1e12).toFixed(2) + " 万亿";
  if (abs >= 1e10) return (value / 1e8).toFixed(0) + " 亿";
  if (abs >= 1e8) return (value / 1e8).toFixed(1) + " 亿";
  if (abs >= 1e4) return (value / 1e4).toFixed(0) + " 万";
  return value.toFixed(0);
}

export function ratio(value, digits = 0) {
  return isNum(value) ? (value * 100).toFixed(digits) + "%" : DASH;
}

/** "2026-12-11" → Date（本地零点） */
export function parseDay(day) {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(y, m - 1, d);
}

/** "2026-12-11" → "12月11日 周五" */
export function dayLabel(day, withYear = false) {
  if (!day) return DASH;
  const date = parseDay(day);
  const head = withYear ? date.getFullYear() + "年" : "";
  return `${head}${date.getMonth() + 1}月${date.getDate()}日 周${WEEKDAYS[date.getDay()]}`;
}

export function shortDay(day) {
  return day ? day.slice(5) : DASH;
}

/** ISO 时间 → "HH:MM" */
export function clock(iso) {
  return iso ? iso.slice(11, 16) : DASH;
}

/** ISO 时间 → "12-11 17:30" */
export function stamp(iso) {
  return iso ? iso.slice(5, 10) + " " + iso.slice(11, 16) : DASH;
}

export const DIRECTION = {
  bullish: { label: "偏多", tone: "up" },
  neutral: { label: "震荡", tone: "flat" },
  bearish: { label: "偏空", tone: "down" },
};

export const CONFIDENCE = { high: "较高", medium: "中等", low: "较低" };
