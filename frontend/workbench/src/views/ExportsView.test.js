import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ExportsView from "./ExportsView.vue";
import { api, ApiError, saveBlob } from "@/api/client.js";

vi.mock("@/api/client.js", () => ({
  api: { get: vi.fn(), post: vi.fn(), download: vi.fn() },
  saveBlob: vi.fn(),
  ApiError: class extends Error {
    constructor(status, detail) { super(detail); this.status = status; this.detail = detail; }
  },
  StaleContextError: class extends Error {},
  resetContext: vi.fn(),
}));

/**
 * 输出中心：点了就要拿到文件（修复「生成」只记审计、不出文件）。
 *
 * 文件类通道是「预览 + 下载」；下载带上预检里的结果版本，成功后交给浏览器存盘并刷新
 * 历史；409 的原因原样显示。
 */

const REVISION = "r".repeat(64);
const NEWER = "n".repeat(64);
const FINGERPRINT = "f".repeat(64);

function precheck(overrides = {}) {
  return {
    batch_id: "b1",
    result_revision: REVISION,
    can_export_final: true,
    can_export_audit: true,
    blocking: [],
    warnings: [],
    channels: { html_report: true, xlsx: true, json: true, sheets: false },
    ...overrides,
  };
}

let history;
let check;

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  history = [];
  check = precheck();
  api.get.mockImplementation(async (path) => {
    if (path === "/batches") return [{ id: "b1", name: "2026 届论文", status: "reviewed" }];
    if (path === "/batches/b1/export-precheck") return check;
    if (path === "/batches/b1/export-history") return { entries: history };
    if (path === "/batches/b1/exports/html_report/preview") {
      return {
        channel: "html_report", kind: "html", file_name: "2026 届论文_评审报告.html",
        html: '<!doctype html><html><head><meta charset="utf-8"></head><body>'
          + '<h1>2026 届论文 · 评审报告</h1><a href="#paper-1">1</a></body></html>',
        complete: true, missing_count: 0,
        result_revision: REVISION, content_fingerprint: FINGERPRINT, run_count: 2,
      };
    }
    if (path === "/batches/b1/exports/xlsx/preview") {
      return {
        channel: "xlsx", kind: "table", file_name: "2026 届论文_成绩单.xlsx", complete: true,
        missing_count: 1, result_revision: REVISION, content_fingerprint: FINGERPRINT, run_count: 2,
        sheets: [
          { title: "总分表", headers: ["学号", "最终总分"], rows: [["2020001", 84], ["2020002", null]], total_rows: 2, truncated: false },
          { title: "评分明细表", headers: ["评分项"], rows: [["研究方法"]], total_rows: 900, truncated: true },
        ],
      };
    }
    if (path === "/batches/b1/exports/json/preview") {
      return {
        channel: "json", kind: "json", file_name: "data.json", complete: false, missing_count: 0,
        result_revision: REVISION, run_count: 1, document: { schema: "paper-grading/batch-export@1", runs: [] },
      };
    }
    throw new Error("unexpected GET " + path);
  });
});

afterEach(() => {
  document.body.innerHTML = "";
});

async function mountView() {
  const wrapper = mount(ExportsView, { attachTo: document.body });
  await flushPromises();
  return wrapper;
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function card(wrapper, key) {
  return wrapper.get(`[data-channel="${key}"]`);
}

function button(element, label) {
  const found = element.findAll("button").find((b) => b.text().trim() === label);
  if (!found) throw new Error(`没有「${label}」按钮`);
  return found;
}

describe("下载", () => {
  it("带上预检的结果版本请求文件，交给浏览器存盘，并刷新历史", async () => {
    const blob = new Blob(["<html></html>"], { type: "text/html" });
    api.download.mockResolvedValue({ blob, fileName: "2026 届论文_评审报告_20261221-1106.html" });
    const wrapper = await mountView();

    history = [{ id: "e1", channel: "html_report", scope: "batch", status: "generated", actor_id: "u1", actor_display: "张老师", created_at: "2026-12-21T03:06:39" }];
    await button(card(wrapper, "html_report"), "下载").trigger("click");
    await flushPromises();

    expect(api.download).toHaveBeenCalledWith(
      "/batches/b1/exports/html_report",
      { result_revision: REVISION },
      expect.objectContaining({ organizationId: null }),
    );
    expect(saveBlob).toHaveBeenCalledWith(blob, "2026 届论文_评审报告_20261221-1106.html");
    expect(wrapper.get('[role="status"]').text()).toContain("2026 届论文_评审报告_20261221-1106.html");
    // 历史显示中文通道名、整批范围与操作人姓名。
    const row = wrapper.get("tbody tr");
    expect(row.text()).toContain("HTML 评审报告");
    expect(row.text()).toContain("整批");
    expect(row.text()).toContain("张老师");
    expect(row.text()).toContain("已生成");
    expect(api.post).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("409 的原因原样显示，不存任何文件", async () => {
    api.download.mockRejectedValue(new ApiError(409, "批次结果已更新，请刷新后重试。"));
    const wrapper = await mountView();

    await button(card(wrapper, "json"), "下载").trigger("click");
    await flushPromises();

    expect(saveBlob).not.toHaveBeenCalled();
    expect(wrapper.get('[role="alert"]').text()).toBe("批次结果已更新，请刷新后重试。");
    wrapper.unmount();
  });

  it("历史时间按 UTC 解析，与文件名里的北京时间一致", async () => {
    history = [{ id: "e3", channel: "json", scope: "batch", status: "generated", actor_id: "u1", actor_display: "张老师", created_at: "2026-12-21T03:22:30" }];
    const wrapper = await mountView();

    // 测试时区固定为北京时间（vite.config.js 的 test.env）。
    expect(wrapper.get("tbody tr td").text()).toBe("2026/12/21 11:22:30");
    wrapper.unmount();
  });

  it("失败的导出在历史里带出原因", async () => {
    history = [{ id: "e2", channel: "xlsx", scope: "batch", status: "failed", actor_id: "u1", actor_display: "张老师", error_message: "生成失败（服务端错误，排查编号 0123456789ab）", created_at: "2026-12-21T03:06:39" }];
    const wrapper = await mountView();

    const row = wrapper.get("tbody tr");
    expect(row.text()).toContain("失败");
    expect(row.text()).toContain("排查编号 0123456789ab");
    wrapper.unmount();
  });

  it("复核未清零时成绩单只有一个置灰的「不可用」，报告照常可下载", async () => {
    check = precheck({
      can_export_final: false,
      blocking: [{ code: "pending_review", message: "仍有 3 项给分未经人工确认。" }],
    });
    const wrapper = await mountView();

    const transcript = card(wrapper, "xlsx");
    expect(transcript.findAll("button")).toHaveLength(1);
    expect(transcript.get("button").text()).toBe("不可用");
    expect(transcript.get("button").attributes("disabled")).toBeDefined();
    expect(transcript.text()).toContain("仍有 3 项给分未经人工确认。");
    expect(button(card(wrapper, "html_report"), "下载").attributes("disabled")).toBeUndefined();
    wrapper.unmount();
  });
});

describe("预览", () => {
  it("报告放进不带任何权限的沙箱 iframe", async () => {
    const wrapper = await mountView();

    await button(card(wrapper, "html_report"), "预览").trigger("click");
    await flushPromises();

    const frame = wrapper.get("iframe");
    expect(frame.attributes("sandbox")).toBe("");
    expect(frame.attributes("srcdoc")).toContain("2026 届论文 · 评审报告");
    // 总览里的 #paper-n 要在报告内部跳转：srcdoc 的基准地址默认继承本页，
    // 不补这一行，点锚点会把 iframe 导航到工作台地址、整块变白。
    expect(frame.attributes("srcdoc")).toContain('<head><base href="about:srcdoc"><meta charset="utf-8">');
    expect(wrapper.get('[role="dialog"]').text()).toContain("2026 届论文_评审报告.html");
    // 预览不是导出：不发下载请求，也不写导出记录。
    expect(api.download).not.toHaveBeenCalled();
    expect(api.post).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("成绩单按工作表分页签显示，截断时写明", async () => {
    const wrapper = await mountView();

    await button(card(wrapper, "xlsx"), "预览").trigger("click");
    await flushPromises();

    const dialog = wrapper.get('[role="dialog"]');
    expect(dialog.findAll('[role="tab"]').map((tab) => tab.text())).toEqual(["总分表 2", "评分明细表 900"]);
    expect(dialog.findAll("tbody tr")).toHaveLength(2);
    expect(dialog.text()).toContain("另有 1 份材料没有有效评分结果，未收入。");

    await dialog.findAll('[role="tab"]')[1].trigger("click");
    expect(dialog.text()).toContain("只显示前 1 行，共 900 行");
    wrapper.unmount();
  });

  it("结构化数据显示格式化后的 JSON，复核未完成时提醒", async () => {
    const wrapper = await mountView();

    await button(card(wrapper, "json"), "预览").trigger("click");
    await flushPromises();

    const dialog = wrapper.get('[role="dialog"]');
    expect(dialog.get("pre").text()).toContain('"schema": "paper-grading/batch-export@1"');
    expect(dialog.text()).toContain("复核尚未完成");
    wrapper.unmount();
  });

  it("从预览里下载：带上预览的结果版本与内容指纹，下载后关闭弹窗", async () => {
    api.download.mockResolvedValue({ blob: new Blob(["x"]), fileName: "成绩单.xlsx" });
    const wrapper = await mountView();

    await button(card(wrapper, "xlsx"), "预览").trigger("click");
    await flushPromises();
    await wrapper.get('[data-test="preview-download"]').trigger("click");
    await flushPromises();

    // 绑定到用户看过的那一版：之后有人改分，服务端据指纹返回 409。
    expect(api.download).toHaveBeenCalledWith(
      "/batches/b1/exports/xlsx",
      { result_revision: REVISION, content_fingerprint: FINGERPRINT },
      expect.anything(),
    );
    expect(saveBlob).toHaveBeenCalledWith(expect.any(Blob), "成绩单.xlsx");
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("列表里直接下载不带指纹，按预检的结果版本", async () => {
    api.download.mockResolvedValue({ blob: new Blob(["x"]), fileName: "报告.html" });
    const wrapper = await mountView();

    await button(card(wrapper, "html_report"), "下载").trigger("click");
    await flushPromises();

    const [, body] = api.download.mock.calls[0];
    expect(body).toStrictEqual({ result_revision: REVISION });
    wrapper.unmount();
  });

  it("预览拿到的结果版本比页面上的新：刷新预检，列表下载随之用新版本", async () => {
    const preview = api.get.getMockImplementation();
    api.get.mockImplementation(async (path) => {
      const value = await preview(path);
      if (path === "/batches/b1/exports/html_report/preview") {
        // 页面打开之后有人重评：预览按新的一版生成，预检随后也会给出新版本。
        check = precheck({ result_revision: NEWER });
        return { ...value, result_revision: NEWER };
      }
      return value;
    });
    api.download.mockResolvedValue({ blob: new Blob(["x"]), fileName: "数据.json" });
    const wrapper = await mountView();

    await button(card(wrapper, "html_report"), "预览").trigger("click");
    await flushPromises();
    const prechecks = api.get.mock.calls.filter(([path]) => path === "/batches/b1/export-precheck");
    expect(prechecks).toHaveLength(2);

    await wrapper.get('[role="dialog"]').findAll("button").find((b) => b.text() === "关闭").trigger("click");
    await button(card(wrapper, "json"), "下载").trigger("click");
    await flushPromises();
    expect(api.download.mock.calls[0][1]).toStrictEqual({ result_revision: NEWER });
    wrapper.unmount();
  });

  it("重新预览还没回来时又发起了新的下载：旧流程收尾不清掉新下载的进行中状态", async () => {
    const base = api.get.getMockImplementation();
    const regenerated = deferred();
    let previews = 0;
    api.get.mockImplementation(async (path) => {
      if (path === "/batches/b1/exports/html_report/preview" && ++previews === 2) return regenerated.promise;
      return base(path);
    });
    api.download
      .mockRejectedValueOnce(new ApiError(409, "预览之后评分结果有变化，请重新预览后再下载。"))
      .mockReturnValueOnce(deferred().promise);
    const wrapper = await mountView();

    await button(card(wrapper, "html_report"), "预览").trigger("click");
    await flushPromises();
    await wrapper.get('[data-test="preview-download"]').trigger("click");
    await flushPromises();
    // 重新生成的预览还在路上：用户关掉弹窗，在列表里下载结构化数据。
    await button(wrapper.get('[role="dialog"]'), "关闭").trigger("click");
    await button(card(wrapper, "json"), "下载").trigger("click");
    await flushPromises();
    expect(button(card(wrapper, "json"), "正在生成…").attributes("disabled")).toBeDefined();

    regenerated.resolve(await base("/batches/b1/exports/html_report/preview"));
    await flushPromises();

    // 旧的那次走完了，新的下载仍在进行，按钮不能放开（否则能同时发起两份）。
    expect(button(card(wrapper, "json"), "正在生成…").attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });

  it("慢的刷新回来时已经换了任务：不覆盖新任务的预检与历史", async () => {
    const base = api.get.getMockImplementation();
    const slow = deferred();
    let b1Prechecks = 0;
    api.get.mockImplementation(async (path) => {
      if (path === "/batches") {
        return [
          { id: "b1", name: "2026 届论文", status: "reviewed" },
          { id: "b2", name: "另一批", status: "reviewed" },
        ];
      }
      if (path === "/batches/b1/export-precheck" && ++b1Prechecks === 2) return slow.promise;
      if (path === "/batches/b2/export-precheck") return precheck({ batch_id: "b2" });
      if (path === "/batches/b2/export-history") return { entries: [] };
      return base(path);
    });
    api.download.mockResolvedValue({ blob: new Blob(["x"]), fileName: "报告.html" });
    const wrapper = await mountView();

    // 下载完成后刷新 b1，这次刷新很慢；还没回来，用户换到 b2。
    await button(card(wrapper, "html_report"), "下载").trigger("click");
    await flushPromises();
    await wrapper.get("select").setValue("b2");
    await flushPromises();
    slow.resolve(precheck({
      can_export_final: false,
      blocking: [{ code: "pending_review", message: "b1 仍有 3 项给分未经人工确认。" }],
    }));
    await flushPromises();

    expect(wrapper.text()).not.toContain("b1 仍有 3 项给分未经人工确认。");
    expect(button(card(wrapper, "xlsx"), "下载").attributes("disabled")).toBeUndefined();
    wrapper.unmount();
  });

  it("预览之后内容变了：下载被拒时按最新结果重新生成预览并说明，不存文件", async () => {
    api.download.mockRejectedValueOnce(new ApiError(409, "预览之后评分结果有变化，请重新预览后再下载。"));
    const wrapper = await mountView();

    await button(card(wrapper, "html_report"), "预览").trigger("click");
    await flushPromises();
    await wrapper.get('[data-test="preview-download"]').trigger("click");
    await flushPromises();

    expect(saveBlob).not.toHaveBeenCalled();
    const previews = api.get.mock.calls.filter(([path]) => path === "/batches/b1/exports/html_report/preview");
    expect(previews).toHaveLength(2);
    const dialog = wrapper.get('[role="dialog"]');
    expect(dialog.get('[data-test="preview-note"]').text()).toContain("已按最新结果重新生成预览");
    // 新内容照常显示，用户核对后可以再点下载。
    expect(dialog.find("iframe").exists()).toBe(true);
    expect(wrapper.get('[data-test="preview-download"]').attributes("disabled")).toBeUndefined();
    wrapper.unmount();
  });

  it("Esc 关闭预览", async () => {
    const wrapper = await mountView();

    await button(card(wrapper, "json"), "预览").trigger("click");
    await flushPromises();
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();

    expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
    wrapper.unmount();
  });
});
