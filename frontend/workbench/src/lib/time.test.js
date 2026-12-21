import fs from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

import { formatServerTime, parseServerTime, serverTimeMs } from "./time.js";

describe("parseServerTime", () => {
  it("不带时区的时间按 UTC（后端 utcnow() 的写法）", () => {
    expect(parseServerTime("2026-12-21T03:22:21.475250")?.toISOString()).toBe("2026-12-21T03:22:21.475Z");
    expect(parseServerTime("2026-12-21T03:22:21")?.toISOString()).toBe("2026-12-21T03:22:21.000Z");
  });

  it("已带 Z 或偏移量的按原样", () => {
    expect(parseServerTime("2026-12-21T03:22:21Z")?.toISOString()).toBe("2026-12-21T03:22:21.000Z");
    expect(parseServerTime("2026-12-21T03:22:21.5+00:00")?.toISOString()).toBe("2026-12-21T03:22:21.500Z");
    expect(parseServerTime("2026-12-21T11:22:21+08:00")?.toISOString()).toBe("2026-12-21T03:22:21.000Z");
  });

  it("str(datetime) 的空格写法同样按 UTC", () => {
    expect(parseServerTime("2026-12-21 03:22:21.475250")?.toISOString()).toBe("2026-12-21T03:22:21.475Z");
  });

  it("只有日期时按本地的那一天，不换算", () => {
    const date = parseServerTime("2026-12-21");
    expect([date?.getFullYear(), date?.getMonth(), date?.getDate(), date?.getHours()]).toEqual([2026, 11, 21, 0]);
  });

  it("空值与解析不出来的值为 null", () => {
    for (const value of [null, undefined, "", "   ", "不是时间"]) {
      expect(parseServerTime(value)).toBeNull();
    }
  });
});

describe("formatServerTime", () => {
  it("测试时区固定为北京时间（vite.config.js 的 test.env）", () => {
    // 不固定时区，CI 跑在 UTC 下，「按本地解析」与「按 UTC 解析」结果相同，下面的断言都会假通过。
    expect(new Date(2026, 0, 1).getTimezoneOffset()).toBe(-480);
  });

  it("按北京时间显示", () => {
    expect(formatServerTime("2026-12-21T03:22:21.475250")).toBe("2026/12/21 11:22:21");
    expect(formatServerTime("2026-12-21T03:22:21Z")).toBe("2026/12/21 11:22:21");
  });

  it("缺值显示占位，占位可以指定", () => {
    expect(formatServerTime(null)).toBe("—");
    expect(formatServerTime("不是时间", "不是时间")).toBe("不是时间");
  });
});

describe("serverTimeMs", () => {
  it("不同写法比较先后时口径一致", () => {
    expect(serverTimeMs("2026-12-21T03:22:21")).toBe(serverTimeMs("2026-12-21T11:22:21+08:00"));
    expect(serverTimeMs("2026-12-21T03:22:21")).toBeLessThan(serverTimeMs("2026-12-21T03:22:22Z") ?? 0);
    expect(serverTimeMs("不是时间")).toBeNull();
  });
});

/**
 * 源码契约：服务端时间只经 `lib/time.js` 解析。
 *
 * 这次修的缺陷散在 7 个页面，每处都是同一行 `new Date(value)`；另有 3 处把原始字符串
 * 直接印在页面上。逐页写组件测试挡不住下一个新页面，所以按源码扫。
 */
const SRC = path.resolve(import.meta.dirname, "..");

function sources() {
  return fs
    .readdirSync(SRC, { recursive: true })
    .map(String)
    .filter((name) => /\.(vue|js)$/.test(name) && !name.endsWith(".test.js"))
    .filter((name) => name !== path.join("lib", "time.js"))
    .map((name) => [name, fs.readFileSync(path.join(SRC, name), "utf8")]);
}

describe("源码契约：服务端时间只经 lib/time.js 解析", () => {
  it("存在待检查的源码", () => {
    expect(sources().length).toBeGreaterThan(50);
  });

  it("不直接用 new Date(值) 或 Date.parse 解析字符串", () => {
    const offenders = [];
    for (const [name, source] of sources()) {
      source.split("\n").forEach((line, index) => {
        if (!/\bnew Date\((?!\))/.test(line) && !/\bDate\.parse\(/.test(line)) return;
        // 用年、月、日拼本地日期，不是在解析服务端给的字符串。
        if (/getFullYear\(\)/.test(line)) return;
        offenders.push(`${name}:${index + 1}  ${line.trim()}`);
      });
    }

    expect(offenders).toEqual([]);
  });

  it("模板里不原样显示时间字段", () => {
    const offenders = [];
    for (const [name, source] of sources()) {
      if (!name.endsWith(".vue")) continue;
      source.split("\n").forEach((line, index) => {
        if (/\{\{\s*[\w.?]+_at\s*\}\}/.test(line)) offenders.push(`${name}:${index + 1}  ${line.trim()}`);
      });
    }

    expect(offenders).toEqual([]);
  });
});
