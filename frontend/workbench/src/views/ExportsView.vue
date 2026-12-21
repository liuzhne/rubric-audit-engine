<script setup>
import { computed, onMounted, ref, watch } from "vue";

import { api, ApiError, StaleContextError, saveBlob } from "@/api/client.js";
import ExportPreviewDialog from "@/components/ExportPreviewDialog.vue";
import { formatServerTime as formatTime } from "@/lib/time.js";
import { useBatchesStore } from "@/stores/batches.js";
import { useSessionStore } from "@/stores/session.js";

/**
 * 输出中心（前端 v2 计划 §5-F）。
 *
 * 三条口径直接体现在界面上：
 * - **正式成绩与审计导出的门槛不同。** 未完成复核只挡住成绩单，报告与结构化
 *   数据仍可导出，只是会标注「未完成」——新界面不该收紧旧服务已有的能力，
 *   也不该放宽它。
 * - **「已生成」不是「已下载」。** 历史里的状态就写「已生成」。
 * - **点了就要拿到文件。** 文件类通道一次请求完成生成、记录、交付；此前的「生成」
 *   只记一条审计，历史写着「已生成」，用户却什么也拿不到。预览与下载同一份数据，
 *   预览不记导出记录。
 */
const batches = useBatchesStore();
const session = useSessionStore();
const selected = ref(null);
const precheck = ref(null);
const history = ref([]);
const error = ref(null);
const notice = ref(null);
const busy = ref(false);
/** 正在下载的通道 key；同一时间只下一份。 */
const downloading = ref(null);
/** 预览弹窗：{ channel, payload, loading, error, note }；关闭时为 null。 */
const preview = ref(null);

/** 从预览里下载时内容已经变了、按最新结果重新生成预览后，弹窗顶部的说明。 */
const CHANGED_NOTE = "评分结果在预览之后有变化，已按最新结果重新生成预览；请核对后再下载。";

const candidates = computed(() =>
  batches.batches.filter((b) =>
    ["scored", "scored_with_errors", "reviewed", "archived"].includes(b.status),
  ),
);

const CHANNELS = [
  {
    key: "html_report",
    title: "HTML 评审报告",
    format: "html",
    desc: "全部材料的评分明细、证据引用与复核记录合成一份网页，可在浏览器查看或打印。",
    final: false,
    file: true,
  },
  {
    key: "xlsx",
    title: "成绩单",
    format: "xlsx",
    desc: "按批次汇总各评分项与总分，含复核后的最终分数。",
    final: true,
    file: true,
  },
  {
    key: "json",
    title: "结构化数据",
    format: "paper-grading/batch-export@1",
    desc: "每份材料的完整评分过程数据，含每项给分、证据位置与所用标准版本，供归档或二次分析。",
    final: false,
    file: true,
  },
  {
    key: "sheets",
    title: "写入 Google Sheets",
    format: "sheets",
    desc: "将成绩写入配置好的在线表格。",
    final: true,
    file: false,
  },
];

/** 历史里的通道名。旧记录可能带 mock_sheet，原值仍以等宽字体附在后面供对账。 */
const CHANNEL_LABEL = {
  html_report: "HTML 评审报告",
  xlsx: "成绩单",
  json: "结构化数据",
  sheets: "Google Sheets",
  mock_sheet: "模拟表格",
};

const SCOPE_LABEL = { batch: "整批", run: "单份" };

function channelAvailable(channel) {
  if (!precheck.value) return false;
  if (precheck.value.channels[channel.key] === false) return false;
  // 成绩类通道要求复核清零；审计类导出允许中间状态。
  return channel.final ? precheck.value.can_export_final : precheck.value.can_export_audit;
}

function channelReason(channel) {
  if (!precheck.value) return "";
  if (precheck.value.channels[channel.key] === false) {
    return "当前部署未启用该通道。";
  }
  if (channel.final && !precheck.value.can_export_final) {
    return precheck.value.blocking.map((b) => b.message).join(" ");
  }
  return "";
}

// generating 也要有标签：没有它，一条「生成中」的记录会退化成裸的英文状态码。
const STATUS_LABEL = {
  generating: "生成中",
  generated: "已生成",
  succeeded: "成功",
  failed: "失败",
};

/**
 * 每次加载加一。加载可能来自预览、下载之后的刷新，慢的那次回来时用户也许已经换了
 * 任务或又刷新了一次：序号或任务对不上就丢掉，迟到的旧数据不能盖住当前任务的。
 */
let loadSeq = 0;

async function load(id) {
  const seq = ++loadSeq;
  if (!id) {
    precheck.value = null;
    history.value = [];
    return;
  }
  const current = () => seq === loadSeq && selected.value === id;
  try {
    const nextPrecheck = await api.get(`/batches/${id}/export-precheck`);
    const nextHistory = (await api.get(`/batches/${id}/export-history`)).entries;
    if (!current()) return;
    precheck.value = nextPrecheck;
    history.value = nextHistory;
  } catch (err) {
    if (!current()) return;
    if (!(err instanceof StaleContextError)) error.value = err?.message || "加载失败";
  }
}

/** 409 的说明直接来自服务端（结果已更新 / 复核未清零 / 生成期间有变化）。 */
function failureText(err, fallback) {
  if (err instanceof ApiError && err.detail) return err.detail;
  return err?.message || fallback;
}

/**
 * 每次打开或关闭预览加一。加载期间用户可能关了弹窗、换了通道或任务：迟到的结果
 * 序号对不上就丢掉。不拿通道对象比较——放进 ref 之后取出来的是响应式代理，与原
 * 对象永远不相等。
 */
let previewSeq = 0;

/**
 * @param {object} channel
 * @param {string|null} [note] 弹窗顶部的说明（内容变了、重新生成预览时给）。
 */
async function onPreview(channel, note = null) {
  const batchId = selected.value;
  const seq = ++previewSeq;
  preview.value = { channel, payload: null, loading: true, error: null, note };
  try {
    const payload = await api.get(`/batches/${batchId}/exports/${channel.key}/preview`);
    if (seq !== previewSeq) return;
    preview.value = { channel, payload, loading: false, error: null, note };
    // 页面打开之后结果换过一版（例如有人重评）：预检跟着刷新，页面上的门槛说明和
    // 列表里直接下载用的结果版本才与预览一致。
    if (payload.result_revision !== precheck.value?.result_revision) await load(batchId);
  } catch (err) {
    if (err instanceof StaleContextError || seq !== previewSeq) return;
    preview.value = {
      channel,
      payload: null,
      loading: false,
      error: failureText(err, "预览失败"),
      note: null,
    };
    if (err instanceof ApiError && err.status === 409) await load(batchId);
  }
}

function closePreview() {
  previewSeq += 1;
  preview.value = null;
}

/** 每次下载加一：收尾之后还有等待（重新预览、刷新），旧的这次不能再改新下载的状态。 */
let downloadSeq = 0;

/**
 * @param {object} channel
 * @param {boolean} [fromPreview] 是不是在预览弹窗里点的下载。
 */
async function onDownload(channel, fromPreview = false) {
  const batchId = selected.value;
  if (!batchId || !precheck.value) return;
  // 从预览里下载：交回预览的结果版本与内容指纹，绑定到用户看过的那一版内容。之后
  // 有人改分或处理复核任务，服务端返回 409，而不是交出一份与预览不一样的文件。
  // 列表里直接下载按预检的结果版本，生成当前内容。
  const shown = fromPreview ? (preview.value?.payload ?? null) : null;
  const body = shown
    ? { result_revision: shown.result_revision, content_fingerprint: shown.content_fingerprint }
    : { result_revision: precheck.value.result_revision };
  const seq = ++downloadSeq;
  downloading.value = channel.key;
  error.value = null;
  notice.value = null;
  let changed = false;
  try {
    const { blob, fileName } = await api.download(
      `/batches/${batchId}/exports/${channel.key}`,
      body,
      { organizationId: session.organizationId },
    );
    const name = fileName || `${channel.title}.${channel.format === "html" ? "html" : channel.key}`;
    saveBlob(blob, name);
    notice.value = `已生成「${name}」，浏览器开始下载。`;
    closePreview();
  } catch (err) {
    if (seq === downloadSeq) downloading.value = null;
    // 切换了组织：旧任务的结果不能再往新组织的界面里刷。
    if (err instanceof StaleContextError) return;
    // 内容在预览之后变了：稍后按最新结果重新生成预览，让用户看过新内容再下载。
    if (shown && preview.value && err instanceof ApiError && err.status === 409) changed = true;
    else {
      error.value = failureText(err, "导出失败");
      if (preview.value) preview.value = { ...preview.value, error: error.value };
    }
  }
  // 先收尾、再等待：重新预览和刷新期间用户可能已经发起了新的下载。
  if (seq === downloadSeq) downloading.value = null;
  if (changed) await onPreview(channel, CHANGED_NOTE);
  // 成功、失败、结果已更新都要刷新：历史要出现这一条，预检要拿到新的结果版本。
  if (selected.value === batchId) await load(batchId);
}

/**
 * Sheets 写入是外部写入，不产出文件，仍走原来的事件端点。生产未启用该通道
 * （`sheets_available()` 为假），按钮置灰。
 */
async function onExport(channel) {
  busy.value = true;
  error.value = null;
  try {
    await api.post(`/batches/${selected.value}/export-events`, {
      channel: channel.key,
      scope: "batch",
      result_revision: precheck.value.result_revision,
    });
    await load(selected.value);
  } catch (err) {
    error.value =
      err instanceof ApiError && err.status === 409
        ? err.detail || "批次结果已更新，请刷新后重试。"
        : err?.message || "导出失败";
  } finally {
    busy.value = false;
  }
}

watch(selected, (id) => {
  error.value = null;
  notice.value = null;
  closePreview();
  load(id);
});
onMounted(async () => {
  await batches.load();
  selected.value = candidates.value[0]?.id ?? null;
});
</script>

<template>
  <div>
    <header class="page-head">
      <p class="page-eyebrow">标准与输出</p>
      <h1 class="page-title">输出中心</h1>
      <p class="page-sub">选择范围，再选择交付方式。</p>
    </header>

    <p v-if="error" class="notice notice-danger" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice" role="status">{{ notice }}</p>

    <label class="field picker">
      <span class="field-label">评分任务</span>
      <select v-model="selected" class="select">
        <option v-for="batch in candidates" :key="batch.id" :value="batch.id">
          {{ batch.name }}
        </option>
      </select>
    </label>

    <p v-if="!candidates.length && !batches.loading" class="notice">
      还没有可导出的批次。
    </p>

    <div v-else class="layout">
      <div class="main">
        <div class="channels">
          <div
            v-for="channel in CHANNELS"
            :key="channel.key"
            class="card card-pad channel"
            :class="{ off: !channelAvailable(channel) }"
            :data-channel="channel.key"
          >
            <div class="channel-head">
              <span class="channel-title">{{ channel.title }}</span>
              <span class="faint mono channel-fmt">{{ channel.format }}</span>
            </div>
            <p class="faint channel-desc">{{ channel.desc }}</p>
            <p v-if="channelReason(channel)" class="channel-reason">
              {{ channelReason(channel) }}
            </p>
            <button
              v-if="!channelAvailable(channel)"
              class="btn"
              type="button"
              disabled
            >
              不可用
            </button>
            <div v-else-if="channel.file" class="btn-row channel-actions">
              <button
                class="btn"
                type="button"
                :disabled="downloading !== null"
                @click="onPreview(channel)"
              >
                预览
              </button>
              <button
                class="btn btn-primary"
                type="button"
                :disabled="downloading !== null"
                @click="onDownload(channel)"
              >
                {{ downloading === channel.key ? "正在生成…" : "下载" }}
              </button>
            </div>
            <button
              v-else
              class="btn btn-primary"
              type="button"
              :disabled="busy"
              @click="onExport(channel)"
            >
              生成
            </button>
          </div>
        </div>

        <section class="card">
          <div class="card-head">
            <h2 class="card-title">导出历史</h2>
            <p class="card-note">
              「已生成」表示文件已产出并交给浏览器；是否存到了本机不在服务端记录范围内。
            </p>
          </div>
          <div class="table-wrap">
            <table class="table">
              <thead>
                <tr><th>时间</th><th>通道</th><th>范围</th><th>操作人</th><th>状态</th></tr>
              </thead>
              <tbody>
                <tr v-for="entry in history" :key="entry.id">
                  <td class="num muted">{{ formatTime(entry.created_at) }}</td>
                  <td>
                    <span>{{ CHANNEL_LABEL[entry.channel] || entry.channel }}</span>
                    <span v-if="entry.legacy_target_type" class="faint mono legacy">
                      （旧记录 {{ entry.legacy_target_type }}）
                    </span>
                  </td>
                  <td class="muted">{{ SCOPE_LABEL[entry.scope] || entry.scope }}</td>
                  <td :class="{ faint: !entry.actor_id }">{{ entry.actor_display }}</td>
                  <td>
                    <span
                      class="chip"
                      :class="{
                        'chip-danger': entry.status === 'failed',
                        'chip-warn': entry.status === 'generating',
                        'chip-ok': entry.status !== 'failed' && entry.status !== 'generating',
                      }"
                    >
                      {{ STATUS_LABEL[entry.status] || entry.status }}
                    </span>
                    <span
                      v-if="entry.status === 'failed' && entry.error_message"
                      class="faint failure"
                    >
                      {{ entry.error_message }}
                    </span>
                  </td>
                </tr>
                <tr v-if="!history.length">
                  <td class="table-empty" colspan="5">该批次还没有导出记录。</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>

      <aside class="card card-pad side">
        <h2 class="card-title">导出前检查</h2>
        <p class="card-note">未通过的项不阻止审计导出，但会阻止正式成绩。</p>

        <ul v-if="precheck" class="checks">
          <li v-for="item in precheck.blocking" :key="item.code">
            <span class="dot dot-danger"></span>
            <span>{{ item.message }}</span>
          </li>
          <li v-for="item in precheck.warnings" :key="item.code">
            <span class="dot dot-warn"></span>
            <span>{{ item.message }}</span>
          </li>
          <li v-if="!precheck.blocking.length && !precheck.warnings.length">
            <span class="dot dot-ok"></span>
            <span>全部检查通过。</span>
          </li>
        </ul>

        <p v-if="precheck && !precheck.channels.sheets" class="faint field-hint">
          当前部署未启用在线表格写入。
        </p>
      </aside>
    </div>

    <ExportPreviewDialog
      v-if="preview"
      :title="preview.channel.title"
      :preview="preview.payload"
      :loading="preview.loading"
      :error="preview.error"
      :downloading="downloading === preview.channel.key"
      :note="preview.note"
      @close="closePreview"
      @download="onDownload(preview.channel, true)"
    />
  </div>
</template>

<style scoped>
.picker {
  max-width: 380px;
}

.layout {
  display: flex;
  gap: 20px;
  align-items: flex-start;
  flex-wrap: wrap;
}

.main {
  flex: 999 1 440px;
  min-width: 0;
}

.side {
  flex: 1 1 270px;
}

.channels {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 16px;
  margin-bottom: 20px;
}

.channel {
  display: flex;
  flex-direction: column;
  margin-bottom: 0;
}

.channel.off {
  background: var(--surface-muted);
}

.channel-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 9px;
  margin-bottom: 7px;
}

/* 标题不让格式标识挤折行：格式串长（paper-grading/batch-export@1），窄屏时让它换到下一行。 */
.channel-title {
  flex: none;
  font-size: 14.5px;
  font-weight: 650;
}

.channel.off .channel-title {
  color: var(--text-faint);
}

.channel-fmt {
  min-width: 0;
  font-size: 11px;
  overflow-wrap: anywhere;
}

.channel-desc {
  font-size: 12.5px;
  line-height: 1.7;
  margin: 0 0 12px;
  flex: 1;
}

.channel-reason {
  font-size: 12px;
  line-height: 1.7;
  color: var(--warn-ink);
  margin: 0 0 12px;
}

.legacy {
  font-size: 11px;
}

.channel-actions {
  gap: 8px;
}

.channel-actions .btn {
  flex: 1;
}

.failure {
  display: block;
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.6;
  max-width: 360px;
  overflow-wrap: anywhere;
}

.checks {
  list-style: none;
  margin: 16px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.checks li {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  font-size: 12.5px;
  line-height: 1.7;
}

.dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex: none;
  margin-top: 5px;
}

.dot-ok {
  background: var(--ok);
}

.dot-warn {
  background: var(--warn);
}

.dot-danger {
  background: var(--danger);
}
</style>
