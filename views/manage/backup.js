// 备份与维护模块（单群/轻量导出、服务端备份、分步导入、完整性、媒体瘦身、重复巡检、诊断）与审计模块。

import { $, bridge, busy, confirmAction, el, formatBytes, formatTime, hydrate, toast } from "./core.js";

const STEPS = ["上传", "预检", "确认影响", "写入"];
const SOURCES = {
  command: "群聊指令",
  undo: "快捷撤回",
  page: "管理页",
  page_node: "管理页 · 节点",
  recycle_purge: "回收站清理",
  service: "外部服务",
};
const history = [];
const importState = { file: null, inspection: null, step: 0 };
const AUDIT_PAGE_SIZE = 50;
const auditState = { items: [], total: 0, counts: {}, page: 1, loaded: false, error: "" };
let auditTimer = 0;
let refreshAll = async () => {};
let getGroups = () => [];

function log(message, ok = true) {
  history.unshift({ message, ok, at: new Date().toISOString() });
  history.splice(10);
  const list = $("#backup-log");
  list.replaceChildren(...(history.length
    ? history.map((item) => el("li", { class: item.ok ? "ok" : "bad" },
      el("span", { text: item.message }), el("small", { text: formatTime(item.at, true) })))
    : [el("li", {}, el("span.muted", { text: "本次打开页面后的操作会记录在这里。" }))]));
}

export function syncBackupGroups() {
  const groups = getGroups();
  const exp = $("#export-group");
  const curExp = exp.value;
  exp.replaceChildren(
    el("option", { value: "", text: "全部群聊" }),
    ...groups.map((id) => el("option", { value: id, text: `仅群 ${id}` })),
  );
  if (curExp && groups.includes(curExp)) exp.value = curExp;

  const dup = $("#dup-group");
  const curDup = dup.value;
  dup.replaceChildren(...(groups.length
    ? groups.map((id) => el("option", { value: id, text: `群 ${id}` }))
    : [el("option", { value: "", text: "暂无群聊" })]));
  if (curDup && groups.includes(curDup)) dup.value = curDup;
  dup.disabled = !groups.length;
  $("#dup-scan").disabled = !groups.length;
}

// ── 导出 ─────────────────────────────────────

async function exportBackup(button) {
  const groupId = $("#export-group").value;
  const includeMedia = $("#export-media").getAttribute("aria-checked") === "true";
  const params = { include_media: includeMedia ? "1" : "0" };
  if (groupId) params.group_id = groupId;
  const suffix = `${groupId ? `-${groupId}` : ""}${includeMedia ? "" : "-lite"}`;
  await busy(button, "正在打包", async () => {
    try {
      await bridge.download("backup/export", params, `iconic-quotes-backup${suffix}.zip`);
      log(`已导出备份（${groupId ? `群 ${groupId}` : "全部群"}${includeMedia ? "，含媒体" : "，纯库"}）`);
      toast("备份已生成并开始下载");
      await loadBackupFiles();
    } catch (error) {
      log(`导出失败：${error.message}`, false);
      toast(`导出失败：${error.message}`, "bad");
    }
  });
}

// ── 服务端备份文件列表 ───────────────────────

export async function loadBackupFiles() {
  const box = $("#backup-files-list");
  try {
    const res = await bridge.apiGet("backup/files");
    const items = res.items || [];
    if (!items.length) {
      box.replaceChildren(el("p.muted", { text: "服务端 backups/ 目录暂无备份文件。" }));
      return;
    }
    box.replaceChildren(el("div.file-list", {}, items.map((item) => el("div.file-row", {},
      el("div.file-info", {},
        el("strong.mono", { text: item.name }),
        el("small", { text: `${item.auto ? "自动" : "手动"} · ${formatBytes(item.size)} · ${formatTime(item.modified_at, true)}` })),
      el("div.file-actions", {},
        el("button.btn.btn-ghost.btn-sm", {
          type: "button",
          text: "下载",
          onclick: () => bridge.download("backup/files/download", { name: item.name }, item.name)
            .catch((err) => toast(`下载失败：${err.message}`, "bad")),
        }),
        el("button.btn.btn-danger.btn-sm", {
          type: "button",
          text: "删除",
          onclick: async () => {
            if (!await confirmAction({ title: "删除服务端备份", message: `确定删除服务端备份文件 ${item.name}？`, confirm: "删除文件" })) return;
            try {
              await bridge.apiPost("backup/files/delete", { name: item.name });
              log(`已删除备份文件 ${item.name}`);
              toast("已删除服务端备份文件");
              await loadBackupFiles();
            } catch (err) {
              toast(`删除失败：${err.message}`, "bad");
            }
          },
        }))))));
  } catch (error) {
    box.replaceChildren(el("p.muted", { text: `加载失败：${error.message}` }));
  }
}

// ── 存量媒体瘦身 ─────────────────────────────

async function compressMedia(button, dryRun) {
  if (!dryRun) {
    const ok = await confirmAction({
      title: "执行存量媒体瘦身",
      message: "将压缩超过阈值的静态大图并原子更新关联记录的内容哈希。建议先导出完整备份，确认执行吗？",
      confirm: "开始瘦身",
      danger: false,
    });
    if (!ok) return;
  }
  await busy(button, dryRun ? "预估中" : "压缩中", async () => {
    try {
      const res = await bridge.apiPost("maintenance/compress-media", { dry_run: dryRun });
      $("#compress-result").replaceChildren(el("dl.kv", {},
        el("dt", { text: "扫描大图" }), el("dd", { text: `${res.scanned} 张` }),
        el("dt", { text: dryRun ? "可瘦身" : "已瘦身" }), el("dd", { text: `${res.compressible} 张` }),
        el("dt", { text: dryRun ? "预计释放" : "已释放空间" }), el("dd", {}, el("span.chip.ok", { text: formatBytes(res.saved_bytes) })),
        ...(dryRun ? [] : [el("dt", { text: "更新记录" }), el("dd", { text: `${res.updated_records} 条` })])));
      if (!dryRun) {
        log(`存量媒体瘦身：处理 ${res.compressible} 张，释放 ${formatBytes(res.saved_bytes)}`);
        toast(`瘦身完成：释放 ${formatBytes(res.saved_bytes)}`);
        await refreshAll();
      }
    } catch (error) {
      toast(`瘦身失败：${error.message}`, "bad");
    }
  });
}

// ── 疑似重复巡检 ─────────────────────────────

async function scanDuplicates(button) {
  const groupId = $("#dup-group").value;
  if (!groupId) return;
  await busy(button, "扫描中", async () => {
    try {
      const res = await bridge.apiGet("maintenance/duplicates", { group_id: groupId });
      const pairs = res.items || [];
      const box = $("#dup-result");
      if (!pairs.length) {
        box.replaceChildren(el("p.muted", { text: `群 ${groupId} 未发现高相似度重复群典。` }));
        return;
      }
      box.replaceChildren(el("div.dup-list", {}, pairs.slice(0, 12).map((pair) => el("div.dup-item", {},
        el("div.dup-head", {},
          el("span.chip.warn", { text: `相似度 ${Math.round(pair.similarity * 100)}%` }),
          el("button.btn.btn-danger.btn-sm", {
            type: "button",
            text: `删后一条 #${pair.second.short_id}`,
            onclick: async (ev) => {
              const btn = ev.currentTarget;
              await busy(btn, "删除中", async () => {
                await bridge.apiPost("records/delete", { group_id: groupId, record_ids: [pair.second.id] });
                btn.closest(".dup-item").remove();
                log(`重复巡检移除 #${pair.second.short_id}`);
                toast(`已将 #${pair.second.short_id} 移入回收站`);
                await refreshAll();
              });
            },
          })),
        el("div.dup-line", {}, el("span.mono", { text: `#${pair.first.short_id}` }), el("span", { text: pair.first.excerpt })),
        el("div.dup-line", {}, el("span.mono", { text: `#${pair.second.short_id}` }), el("span", { text: pair.second.excerpt }))))));
      log(`群 ${groupId} 重复巡检：发现 ${pairs.length} 组`);
    } catch (error) {
      toast(`扫描失败：${error.message}`, "bad");
    }
  });
}

// ── 服务与投票诊断 ───────────────────────────

export async function loadDiagnostics() {
  const box = $("#diag-box");
  try {
    const d = await bridge.apiGet("maintenance/diagnostics");
    const services = (d.registered_services || []).join("、") || "未注册（宿主低于 4.30.4）";
    const rStats = d.reaction_stats || {};
    const events = d.reaction_events || [];
    box.replaceChildren(
      el("dl.kv", {},
        el("dt", { text: "插件服务" }), el("dd", { text: services }),
        el("dt", { text: "事件订阅" }), el("dd", { text: `${d.event_subscribers || 0} 个外部回调` }),
        el("dt", { text: "LLM 工具" }), el("dd", { text: d.llm_tool_enabled ? "已开启" : "已关闭" }),
        el("dt", { text: "外部写入" }), el("dd", { text: d.service_ingest_enabled ? "已开启" : "已关闭" }),
        el("dt", { text: "表情投票" }), el("dd", { text: `待定消息 ${rStats.messages || 0} 条 · 票数 ${rStats.votes || 0} · 已触发 ${rStats.triggered || 0}` })),
      events.length
        ? el("div.diag-events", {},
          el("div.field-label", { text: `近期表情回应事件（最近 ${events.length} 条）` }),
          el("ul.diag-list", {}, events.slice(0, 5).map((ev) => el("li", {},
            el("span.mono", { text: `${ev.time} · 群${ev.group_id} · #${ev.message_id}` }),
            el("span", { text: `${ev.added ? "+" : "-"}${ev.emojis} → ${ev.outcome}` })))))
        : el("p.muted", { text: "本次运行尚未收到 group_msg_emoji_like 通知。" }),
    );
  } catch (error) {
    box.replaceChildren(el("p.muted", { text: `诊断加载失败：${error.message}` }));
  }
}

// ── 导入：上传 → 预检 → 确认影响 → 写入 ─────

function renderSteps() {
  $("#import-steps").replaceChildren(...STEPS.map((label, index) => el("div", {
    class: index < importState.step ? "done" : index === importState.step ? "now" : "",
  }, el("i"), label)));
}

function renderInspection() {
  const box = $("#import-inspection");
  const result = importState.inspection;
  const commit = $("#import-commit");
  if (!result) {
    box.hidden = true;
    commit.hidden = true;
    return;
  }
  box.hidden = false;
  box.replaceChildren(el("dl.kv", {},
    el("dt", { text: "新增" }), el("dd", { text: `${result.added} 条` }),
    el("dt", { text: "重复跳过" }), el("dd", { text: `${result.duplicates} 条` }),
    el("dt", { text: "ID 冲突" }), el("dd", { text: `${result.conflicts} 条` }),
    el("dt", { text: "新增图片" }), el("dd", { text: formatBytes(result.image_bytes) }),
    el("dt", { text: "缺失图片" }), el("dd", {}, el(`span.chip.${result.missing_images ? "bad" : "ok"}`, { text: result.missing_images ? `${result.missing_images} 张` : "无" })),
    el("dt", { text: "可迁移配置" }), el("dd", { text: Object.keys(result.settings || {}).length ? `包含，别名 ${result.alias_count || 0} 个` : "无" })));
  commit.hidden = Boolean(result.missing_images) || !result.token;
  commit.textContent = result.added ? `确认导入 ${result.added} 条` : "确认导入（无新增记录）";
}

function resetImport() {
  importState.file = null;
  importState.inspection = null;
  importState.step = 0;
  $("#import-file").value = "";
  $("#file-name").textContent = "最大 1 GB，仅支持本插件导出的 ZIP（含 2.x 与 1.x 旧版）";
  $("#import-inspect").disabled = true;
  renderSteps();
  renderInspection();
}

function chooseFile(file) {
  if (!file) return;
  if (!/\.zip$/i.test(file.name)) {
    toast("请选择 ZIP 备份文件", "bad");
    return;
  }
  importState.file = file;
  importState.inspection = null;
  importState.step = 0;
  $("#file-name").textContent = `${file.name} · ${formatBytes(file.size)}`;
  $("#import-inspect").disabled = false;
  renderSteps();
  renderInspection();
}

async function inspect(button) {
  if (!importState.file) return;
  await busy(button, "预检中", async () => {
    try {
      importState.step = 1;
      renderSteps();
      const result = await bridge.upload("backup/import", importState.file);
      importState.inspection = result;
      importState.step = result.missing_images ? 1 : 2;
      renderSteps();
      renderInspection();
      log(result.missing_images ? `预检失败：缺少 ${result.missing_images} 张图片` : `预检通过：可新增 ${result.added} 条`, !result.missing_images);
    } catch (error) {
      importState.step = 0;
      renderSteps();
      log(`预检失败：${error.message}`, false);
      toast(`预检失败：${error.message}`, "bad");
    }
  });
}

async function commitImport(button) {
  const result = importState.inspection;
  if (!result?.token) return;
  const restore = $("#restore-settings").getAttribute("aria-checked") === "true";
  const ok = await confirmAction({
    title: "确认导入",
    message: `将新增 ${result.added} 条记录，跳过 ${result.duplicates} 条重复记录${restore ? "，并用备份中的可迁移配置覆盖当前配置" : ""}。现有记录不会被修改。`,
    confirm: `确认导入 ${result.added} 条`,
    danger: false,
  });
  if (!ok) return;
  await busy(button, "写入中", async () => {
    try {
      importState.step = 3;
      renderSteps();
      const done = await bridge.apiPost("backup/import/commit", { token: result.token, restore_settings: restore });
      const skipped = done.aliases_skipped ? `，未恢复 ${done.aliases_skipped} 个作者别名` : "";
      if (done.settings_restore_failed) {
        log("记录已导入，配置恢复失败", false);
        toast(done.settings_warning, "bad");
      } else {
        log(`导入完成：新增 ${done.added} 条`);
        toast(`导入完成：新增 ${done.added} 条，跳过重复 ${done.duplicates} 条${skipped}`);
      }
      resetImport();
      await refreshAll();
    } catch (error) {
      importState.step = 2;
      renderSteps();
      log(`导入失败：${error.message}`, false);
      toast(`导入失败：${error.message}。当前数据未被修改，请重新上传。`, "bad");
      resetImport();
    }
  });
}

// ── 完整性检查与头像 ─────────────────────────

async function integrity(button) {
  await busy(button, "检查中", async () => {
    try {
      const result = await bridge.apiPost("integrity/check", {});
      $("#integrity-result").replaceChildren(el("dl.kv", {},
        el("dt", { text: "已检查" }), el("dd", { text: `${result.checked} 个文件` }),
        el("dt", { text: "缺失或损坏" }), el("dd", {}, el(`span.chip.${result.missing ? "bad" : "ok"}`, { text: result.missing ? `${result.missing} 个` : "无" })),
        el("dt", { text: "已恢复" }), el("dd", { text: `${result.restored} 个` }),
        el("dt", { text: "受影响记录" }), el("dd", { text: `${result.broken_records} 条` })));
      log(`完整性检查：${result.checked} 个文件，异常 ${result.missing} 个`, !result.missing);
      toast(result.missing ? `发现 ${result.missing} 个缺失或损坏的媒体文件` : "全部媒体文件完好", result.missing ? "bad" : "ok");
      await refreshAll();
    } catch (error) {
      toast(`检查失败：${error.message}`, "bad");
    }
  });
}

export async function loadAvatarStats() {
  const stats = await bridge.apiGet("avatars/stats");
  $("#avatar-stats").textContent = `${stats.count} 个 · ${formatBytes(stats.bytes)}`;
}

async function cleanupAvatars(button, onCleared) {
  await busy(button, "清理中", async () => {
    try {
      const result = await bridge.apiPost("avatars/cleanup", {});
      onCleared();
      log(`清理无引用头像 ${result.deleted} 个`);
      toast(`已清理 ${result.deleted} 个无引用头像，释放 ${formatBytes(result.freed_bytes)}`);
      await loadAvatarStats();
    } catch (error) {
      toast(`清理失败：${error.message}`, "bad");
    }
  });
}

async function clearAvatars(button, onCleared) {
  const ok = await confirmAction({
    title: "清空头像缓存",
    message: "将删除全部本地头像文件。群典记录和图片不受影响，头像会在之后使用时重新下载。",
    confirm: "清空头像缓存",
  });
  if (!ok) return;
  await busy(button, "清空中", async () => {
    try {
      const result = await bridge.apiPost("avatars/clear", {});
      onCleared();
      log(`清空头像缓存 ${result.deleted} 个`);
      toast(`已清空 ${result.deleted} 个头像，释放 ${formatBytes(result.freed_bytes)}`);
      await loadAvatarStats();
    } catch (error) {
      toast(`清空失败：${error.message}`, "bad");
    }
  });
}

export function initBackup({ refresh, groups, onAvatarsCleared }) {
  refreshAll = refresh;
  getGroups = groups || (() => []);
  $("#export").addEventListener("click", (event) => exportBackup(event.currentTarget));
  $("#export-media").addEventListener("click", (event) => {
    const button = event.currentTarget;
    const on = button.getAttribute("aria-checked") !== "true";
    button.setAttribute("aria-checked", String(on));
    button.classList.toggle("on", on);
  });
  $("#backup-files-refresh").addEventListener("click", (event) => busy(event.currentTarget, "刷新中", loadBackupFiles));
  $("#compress-dry").addEventListener("click", (event) => compressMedia(event.currentTarget, true));
  $("#compress-run").addEventListener("click", (event) => compressMedia(event.currentTarget, false));
  $("#dup-scan").addEventListener("click", (event) => scanDuplicates(event.currentTarget));
  $("#diag-refresh").addEventListener("click", (event) => busy(event.currentTarget, "刷新中", loadDiagnostics));
  $("#import-file").addEventListener("change", () => chooseFile($("#import-file").files[0]));
  const drop = $("#drop");
  drop.addEventListener("dragover", (event) => { event.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (event) => {
    event.preventDefault();
    drop.classList.remove("over");
    chooseFile(event.dataTransfer.files[0]);
  });
  $("#restore-settings").addEventListener("click", (event) => {
    const button = event.currentTarget;
    const on = button.getAttribute("aria-checked") !== "true";
    button.setAttribute("aria-checked", String(on));
    button.classList.toggle("on", on);
  });
  $("#import-inspect").addEventListener("click", (event) => inspect(event.currentTarget));
  $("#import-commit").addEventListener("click", (event) => commitImport(event.currentTarget));
  $("#integrity").addEventListener("click", (event) => integrity(event.currentTarget));
  $("#avatars-cleanup").addEventListener("click", (event) => cleanupAvatars(event.currentTarget, onAvatarsCleared));
  $("#avatars-clear").addEventListener("click", (event) => clearAvatars(event.currentTarget, onAvatarsCleared));
  resetImport();
  log("页面已打开");
  hydrate($("#view-backup"));
}

export const runIntegrity = () => $("#integrity").click();
export const runExport = () => $("#export").click();

// ── 审计 ─────────────────────────────────────

function renderAuditSide() {
  const counts = auditState.counts;
  $("#audit-side").replaceChildren(el("div.side-body", {}, el("h3", { text: "删除来源" }),
    el("dl.kv", {}, Object.entries(SOURCES).flatMap(([key, label]) => [el("dt", { text: label }), el("dd", { text: `${counts[key] || 0} 条` })])),
    el("p.muted", { text: "审计只保存记录 ID 与内容哈希，不保存被删正文；保留条数由“删除审计保留条数”控制。" })));
}

function renderAudit() {
  renderAuditSide();
  const rows = auditState.items;
  const body = $("#audit-rows");
  const cards = $("#audit-cards");
  const filtered = Boolean($("#audit-group").value.trim() || $("#audit-operator").value.trim() || $("#audit-source").value);
  let empty = null;
  if (auditState.error) empty = `加载失败：${auditState.error}`;
  else if (!rows.length) empty = filtered ? "没有符合筛选条件的审计记录。" : "还没有删除记录。";
  $("#audit-total").textContent = `${auditState.total} 条`;
  $("#audit-page").textContent = `第 ${auditState.page} 页`;
  $("#audit-prev").disabled = auditState.page <= 1;
  $("#audit-next").disabled = auditState.page * AUDIT_PAGE_SIZE >= auditState.total;
  if (empty) {
    body.replaceChildren(el("tr.empty-row", {}, el("td", { colspan: "6" }, el("div.empty", { text: empty }))));
    cards.replaceChildren(el("div.card.empty", { text: empty }));
    return;
  }
  const scope = (item) => (item.node_path
    ? `${item.removed_nodes} 个节点${item.record_deleted ? "（记录已删空）" : ""}`
    : "整条记录");
  body.replaceChildren(...rows.map((item) => el("tr.static", {},
    el("td.mono", { text: formatTime(item.deleted_at, true) }),
    el("td.mono", { text: item.group_id }),
    el("td.mono", { text: item.record_id.slice(0, 8) }),
    el("td", { text: item.deleted_by }),
    el("td", {}, el("span.chip.plain", { text: SOURCES[item.source] || item.source })),
    el("td", { text: scope(item) }))));
  cards.replaceChildren(...rows.map((item) => el("article.card.m-card", {},
    el("div.top", {}, el("span.mono", { text: formatTime(item.deleted_at, true) }), el("span.chip.plain", { text: SOURCES[item.source] || item.source })),
    el("p", { text: `群 ${item.group_id} · 记录 ${item.record_id.slice(0, 8)} · ${scope(item)}` }),
    el("div.meta", {}, el("span", { text: item.deleted_by })))));
}

export async function loadAudit() {
  if (!auditState.loaded) {
    $("#audit-rows").replaceChildren(...Array.from({ length: 6 }, () => el("tr.sk-row", { "aria-hidden": "true" },
      ...Array.from({ length: 6 }, () => el("td", {}, el("span.sk"))))));
  }
  try {
    const data = await bridge.apiGet("audit", {
      group_id: $("#audit-group").value.trim(),
      operator: $("#audit-operator").value.trim(),
      source: $("#audit-source").value,
      page: auditState.page,
      page_size: AUDIT_PAGE_SIZE,
    });
    auditState.items = data.items || [];
    auditState.total = data.total || 0;
    auditState.counts = data.counts || {};
    auditState.error = "";
  } catch (error) {
    auditState.items = [];
    auditState.total = 0;
    auditState.error = error.message;
  }
  auditState.loaded = true;
  renderAudit();
}

export function initAudit() {
  const trigger = () => {
    clearTimeout(auditTimer);
    auditTimer = setTimeout(() => { auditState.page = 1; loadAudit(); }, 220);
  };
  $("#audit-group").addEventListener("input", trigger);
  $("#audit-operator").addEventListener("input", trigger);
  $("#audit-source").addEventListener("change", () => { auditState.page = 1; loadAudit(); });
  $("#audit-refresh").addEventListener("click", (event) => busy(event.currentTarget, "刷新中", loadAudit));
  $("#audit-prev").addEventListener("click", () => { auditState.page -= 1; loadAudit(); });
  $("#audit-next").addEventListener("click", () => { auditState.page += 1; loadAudit(); });
  hydrate($("#view-audit"));
}
