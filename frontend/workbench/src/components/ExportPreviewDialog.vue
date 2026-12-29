<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";

/**
 * 输出中心的文件预览。
 *
 * 内容由服务端按下载同一份数据给出：报告是 HTML，成绩单是两张表，结构化数据是 JSON。
 * 报告放进**不带任何权限的沙箱 iframe**（`sandbox=""`）：它是服务端转义过的静态页，
 * 但里面是学生原文的引文——就算哪天转义漏了一处，脚本也跑不起来、碰不到本页。
 */
const props = defineProps({
  /** 通道标题，如「HTML 评审报告」。 */
  title: { type: String, required: true },
  /** 预览载荷（`GET /batches/{id}/exports/{channel}/preview`）；加载中为 null。 */
  preview: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  error: { type: String, default: null },
  downloading: { type: Boolean, default: false },
  /** 弹窗顶部的说明，例如内容在预览之后变了、已重新生成。 */
  note: { type: String, default: null },
});

const emit = defineEmits(["close", "download"]);

/** 结构化数据预览只铺前这么多字符：几十 MB 的 JSON 塞进 <pre> 会让页面卡住。 */
const JSON_PREVIEW_CHARS = 200_000;

/**
 * srcdoc 文档的基准地址继承自本页：报告总览里的 `#paper-2` 会被解析成
 * `/workbench/exports#paper-2`，一点 iframe 就被导航到工作台地址，沙箱里脚本
 * 不跑，整块变白。补一个指向 srcdoc 自己的 `<base>`，锚点只在报告内部跳转。
 * 下载的文件不需要它：直接打开时基准地址就是文件本身。
 */
const SRCDOC_BASE = '<base href="about:srcdoc">';

/** @param {string} html */
function withSrcdocBase(html) {
  const head = /<head[^>]*>/i;
  return head.test(html) ? html.replace(head, (tag) => tag + SRCDOC_BASE) : SRCDOC_BASE + html;
}

const activeSheet = ref(0);
const closeButton = ref(null);
const dialogEl = ref(null);

/** 打开预览之前焦点所在的控件（通常是「预览」按钮）；关闭时把焦点还给它。 */
const opener = typeof document === "undefined" ? null : document.activeElement;

const FOCUSABLE = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "iframe",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

function focusables() {
  return dialogEl.value ? [...dialogEl.value.querySelectorAll(FOCUSABLE)] : [];
}

const sheet = computed(() => props.preview?.sheets?.[activeSheet.value] ?? null);

const reportDoc = computed(() =>
  props.preview?.kind === "html" ? withSrcdocBase(props.preview.html ?? "") : "",
);

const jsonText = computed(() => {
  if (props.preview?.kind !== "json") return "";
  return JSON.stringify(props.preview.document, null, 2);
});

const jsonTruncated = computed(() => jsonText.value.length > JSON_PREVIEW_CHARS);

const jsonShown = computed(() =>
  jsonTruncated.value ? jsonText.value.slice(0, JSON_PREVIEW_CHARS) : jsonText.value,
);

function cellText(value) {
  if (value === null || value === undefined) return "";
  return String(value);
}

/**
 * `aria-modal` 只告诉读屏软件这是弹窗，不会把焦点关在里面：Tab 自己在弹窗内循环。
 * 否则加载期间「下载」置灰、焦点在「关闭」上，Shift+Tab 一下就走到遮罩后面的导出
 * 按钮，还能按下去。
 */
function onKeydown(event) {
  if (event.key === "Escape") {
    emit("close");
    return;
  }
  if (event.key !== "Tab") return;
  const items = focusables();
  if (!items.length) {
    event.preventDefault();
    return;
  }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  const inside = Boolean(dialogEl.value?.contains(active));
  if (event.shiftKey && (!inside || active === first)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (!inside || active === last)) {
    event.preventDefault();
    first.focus();
  }
}

/**
 * 焦点落到弹窗外面时拉回来。报告在 iframe 里，那里面的按键传不到本页：从报告最后
 * 一个链接再按 Tab，浏览器会把焦点交给 iframe 后面的页面元素，只能在这里接住。
 */
function onFocusIn(event) {
  if (!dialogEl.value || dialogEl.value.contains(event.target)) return;
  (focusables()[0] ?? dialogEl.value).focus();
}

watch(
  () => props.preview,
  () => {
    activeSheet.value = 0;
  },
);

onMounted(async () => {
  document.addEventListener("keydown", onKeydown);
  document.addEventListener("focusin", onFocusIn);
  await nextTick();
  closeButton.value?.focus();
});

onBeforeUnmount(() => {
  document.removeEventListener("keydown", onKeydown);
  // 先摘掉 focusin，再还焦点：否则把焦点交给弹窗外的控件会被它拉回来。
  document.removeEventListener("focusin", onFocusIn);
  if (opener instanceof HTMLElement && opener !== document.body && opener.isConnected) {
    opener.focus();
  }
});
</script>

<template>
  <div
    ref="dialogEl"
    class="backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="export-preview-title"
    tabindex="-1"
    @click.self="emit('close')"
  >
    <div class="dialog card">
      <header class="dialog-head">
        <div class="dialog-heading">
          <h2 id="export-preview-title" class="card-title">{{ title }} · 预览</h2>
          <p v-if="preview" class="faint mono file-name">{{ preview.file_name }}</p>
        </div>
        <div class="btn-row">
          <button
            class="btn btn-primary"
            type="button"
            data-test="preview-download"
            :disabled="!preview || downloading"
            @click="emit('download')"
          >
            {{ downloading ? "正在生成…" : "下载" }}
          </button>
          <button ref="closeButton" class="btn" type="button" @click="emit('close')">关闭</button>
        </div>
      </header>

      <div
        v-if="note || (preview && (!preview.complete || preview.missing_count))"
        class="dialog-notes"
      >
        <p v-if="note" class="notice notice-warn" role="status" data-test="preview-note">
          {{ note }}
        </p>
        <p v-if="preview && !preview.complete" class="notice notice-warn">
          复核尚未完成：内容可能还会变化，不作为正式成绩。
        </p>
        <p v-if="preview?.missing_count" class="faint">
          另有 {{ preview.missing_count }} 份材料没有有效评分结果，未收入。
        </p>
      </div>

      <div class="dialog-body">
        <p v-if="loading" class="faint state">正在生成预览…</p>
        <p v-else-if="error" class="notice notice-danger" role="alert">{{ error }}</p>

        <iframe
          v-else-if="preview?.kind === 'html'"
          class="frame"
          sandbox=""
          :srcdoc="reportDoc"
          title="评审报告预览"
        ></iframe>

        <div v-else-if="preview?.kind === 'table'" class="sheets">
          <div class="sheet-tabs" role="tablist" aria-label="成绩单工作表">
            <button
              v-for="(item, index) in preview.sheets"
              :key="item.title"
              class="sheet-tab"
              :class="{ on: activeSheet === index }"
              type="button"
              role="tab"
              :aria-selected="activeSheet === index"
              @click="activeSheet = index"
            >
              {{ item.title }}
              <span class="faint mono tab-count">{{ item.total_rows }}</span>
            </button>
          </div>
          <p v-if="sheet?.truncated" class="faint sheet-note">
            只显示前 {{ sheet.rows.length }} 行，共 {{ sheet.total_rows }} 行；完整内容请下载。
          </p>
          <div v-if="sheet" class="table-wrap sheet">
            <table class="table">
              <thead>
                <tr>
                  <th v-for="header in sheet.headers" :key="header">{{ header }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(row, rowIndex) in sheet.rows" :key="rowIndex">
                  <td v-for="(cell, cellIndex) in row" :key="cellIndex">
                    <div class="cell">{{ cellText(cell) }}</div>
                  </td>
                </tr>
                <tr v-if="!sheet.rows.length">
                  <td class="table-empty" :colspan="sheet.headers.length">没有可收入的评分结果。</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <template v-else-if="preview?.kind === 'json'">
          <p v-if="jsonTruncated" class="faint sheet-note">
            内容较长，预览只显示开头一部分；完整内容请下载。
          </p>
          <pre class="json mono">{{ jsonShown }}</pre>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
.backdrop {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: grid;
  place-items: center;
  padding: 16px;
  background: rgba(26, 27, 25, 0.35);
}

.dialog {
  width: min(1120px, 100%);
  height: min(88vh, 960px);
  display: flex;
  flex-direction: column;
  margin-bottom: 0;
  overflow: hidden;
}

.dialog-head {
  flex: none;
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  padding: 16px 20px 12px;
  border-bottom: 1px solid var(--border);
}

.dialog-heading {
  min-width: 0;
}

.file-name {
  margin: 4px 0 0;
  font-size: 11.5px;
  overflow-wrap: anywhere;
}

.dialog-notes {
  flex: none;
  padding: 12px 20px 0;
}

.dialog-notes p {
  margin: 0 0 8px;
}

.dialog-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 12px 20px 20px;
}

.state {
  margin: 0;
}

.frame {
  flex: 1;
  width: 100%;
  min-height: 0;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: #fff;
}

.sheets {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.sheet-tabs {
  flex: none;
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--border);
  margin-bottom: 10px;
}

.sheet-tab {
  border: 0;
  background: transparent;
  padding: 8px 12px 9px;
  font: inherit;
  font-size: 13px;
  color: var(--text-muted);
  cursor: pointer;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
}

.sheet-tab.on {
  color: var(--text);
  font-weight: 600;
  border-bottom-color: var(--accent);
}

.tab-count {
  margin-left: 5px;
  font-size: 11.5px;
}

.sheet-note {
  flex: none;
  margin: 0 0 8px;
  font-size: 12px;
}

.sheet {
  flex: 1;
  min-height: 0;
  overflow: auto;
}

/* 表头吸顶要自己带底色：tr 的底色画不到吸住的单元格上，滚动时正文会透出来。 */
.sheet .table th {
  position: sticky;
  top: 0;
  z-index: 1;
  padding: 8px 12px;
  background: var(--surface-muted);
  white-space: nowrap;
}

/* 列宽按内容撑开、整表横向滚动：挤进弹窗宽度会把学号、姓名压成一字一行。
   单元格的上限放在内层 div 上——表格单元格自己的 max-width 浏览器不认。 */
.sheet .table {
  width: max-content;
  min-width: 100%;
}

.sheet .table td {
  padding: 8px 12px;
  vertical-align: top;
}

.cell {
  max-width: 26em;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.json {
  flex: 1;
  min-height: 0;
  overflow: auto;
  margin: 0;
  padding: 12px 14px;
  font-size: 12px;
  line-height: 1.6;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  white-space: pre;
}
</style>
