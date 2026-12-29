// @ts-check
/**
 * 服务端时间的解析与显示。
 *
 * 后端用 `utcnow()` 存**不带时区的 UTC 时间**，接口原样序列化、不带 `Z`
 * （如 `2026-12-21T03:22:21.475250`）。浏览器把不带时区的「日期 + 时间」当本地时间，
 * `new Date(value)` 在国内就早了 8 小时——任务列表、心跳、复核时间线、重置链接的
 * 有效期都曾这样显示错。服务端给的时间一律经这里解析，不要直接 `new Date(value)`。
 *
 * - 不带时区：按 UTC。
 * - 已带 `Z` 或偏移量（如 `+00:00`，少数接口这样给）：按原样。
 * - 只有日期（如 `2026-12-21`）：按本地的那一天，不换算——日期没有「几点」可换。
 */

const HAS_ZONE = /(?:[zZ]|[+-]\d\d:?\d\d)$/;
const DATE_ONLY = /^(\d{4})-(\d{2})-(\d{2})$/;

/**
 * @param {string | null | undefined} value
 * @returns {Date | null} 解析不出来时为 null
 */
export function parseServerTime(value) {
  const raw = String(value ?? "")
    .trim()
    // `str(datetime)` 用空格分隔日期与时间；部分浏览器不认，统一成 ISO 的 `T`。
    .replace(/^(\d{4}-\d{2}-\d{2}) (?=\d)/, "$1T")
    // Python 给到微秒；ECMAScript 只规定三位小数，多出的截掉，免得个别浏览器解析失败。
    .replace(/(\.\d{3})\d+/, "$1");
  if (!raw) return null;
  const day = DATE_ONLY.exec(raw);
  const date = day
    ? new Date(Number(day[1]), Number(day[2]) - 1, Number(day[3]))
    : new Date(HAS_ZONE.test(raw) ? raw : `${raw}Z`);
  return Number.isNaN(date.getTime()) ? null : date;
}

/**
 * 按浏览器本地时区显示完整时间，如「2026/12/21 11:22:21」。
 * @param {string | null | undefined} value
 * @param {string} [fallback] 没有值或解析不出来时显示的内容
 */
export function formatServerTime(value, fallback = "—") {
  const date = parseServerTime(value);
  return date ? date.toLocaleString("zh-CN") : fallback;
}

/**
 * 毫秒时间戳，用来比较先后；解析不出来为 null。
 * @param {string | null | undefined} value
 */
export function serverTimeMs(value) {
  return parseServerTime(value)?.getTime() ?? null;
}
