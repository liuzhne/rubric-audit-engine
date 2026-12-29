import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it } from "vitest";

import ExportPreviewDialog from "./ExportPreviewDialog.vue";

/**
 * 预览弹窗的键盘可达性：`aria-modal` 只是告诉读屏软件这是弹窗，焦点要自己关在里面，
 * 关闭后还给打开它的控件。
 */

const TABLE = {
  kind: "table",
  file_name: "成绩单.xlsx",
  complete: true,
  missing_count: 0,
  sheets: [
    { title: "总分表", headers: ["学号"], rows: [["1"]], total_rows: 1, truncated: false },
    { title: "评分明细表", headers: ["评分项"], rows: [["研究方法"]], total_rows: 1, truncated: false },
  ],
};

function tab(shiftKey = false) {
  const event = new KeyboardEvent("keydown", { key: "Tab", shiftKey, bubbles: true, cancelable: true });
  document.dispatchEvent(event);
  return event;
}

function openerButton() {
  const button = document.createElement("button");
  button.textContent = "预览";
  document.body.appendChild(button);
  button.focus();
  return button;
}

async function mountDialog(props = {}) {
  const wrapper = mount(ExportPreviewDialog, {
    attachTo: document.body,
    props: { title: "成绩单", preview: TABLE, ...props },
  });
  await flushPromises();
  return wrapper;
}

afterEach(() => {
  document.body.innerHTML = "";
});

describe("焦点", () => {
  it("打开时焦点在「关闭」；Tab 在弹窗内循环，走不到遮罩后面", async () => {
    const wrapper = await mountDialog();
    const buttons = wrapper.findAll("button").map((b) => b.element);
    const [download, close] = buttons;
    const last = buttons[buttons.length - 1];

    expect(document.activeElement).toBe(close);
    last.focus();
    expect(tab().defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(download);
    expect(tab(true).defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(last);
    // 中间的元素不拦，交给浏览器正常移动。
    close.focus();
    expect(tab().defaultPrevented).toBe(false);
    wrapper.unmount();
  });

  it("加载中只有「关闭」可用：Shift+Tab 停在原地，不会走到页面上的导出按钮", async () => {
    const page = document.createElement("button");
    page.textContent = "下载";
    document.body.appendChild(page);
    const wrapper = await mountDialog({ preview: null, loading: true });
    const close = wrapper.findAll("button").find((b) => b.text() === "关闭").element;

    expect(document.activeElement).toBe(close);
    expect(tab(true).defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(close);
    wrapper.unmount();
  });

  it("焦点落到弹窗外面（例如从报告 iframe 里 Tab 出来）时拉回弹窗", async () => {
    const page = document.createElement("button");
    page.textContent = "页面上的按钮";
    document.body.appendChild(page);
    const wrapper = await mountDialog();

    page.focus();
    page.dispatchEvent(new FocusEvent("focusin", { bubbles: true }));

    expect(wrapper.element.contains(document.activeElement)).toBe(true);
    wrapper.unmount();
  });

  it("关闭后把焦点还给打开预览的控件", async () => {
    const opener = openerButton();
    const wrapper = await mountDialog();
    expect(document.activeElement).not.toBe(opener);

    wrapper.unmount();

    expect(document.activeElement).toBe(opener);
  });
});

describe("说明", () => {
  it("内容在预览之后变了时，顶部写明已重新生成", async () => {
    const wrapper = await mountDialog({ note: "评分结果在预览之后有变化，已按最新结果重新生成预览；请核对后再下载。" });

    expect(wrapper.get('[data-test="preview-note"]').text()).toContain("请核对后再下载");
    wrapper.unmount();
  });
});
