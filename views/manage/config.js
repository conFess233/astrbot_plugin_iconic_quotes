// 配置模块：由后端 /config/schema 动态驱动，支持基础/高级分层、群聊覆盖、旧 CSS 诊断与草稿预览。

import { $, $$, bridge, busy, confirmAction, el, hydrate, icon, openLightbox, reducedMotion, segBar, toast } from "./core.js";

const ROLE_OPTIONS = [["bot_admin", "Bot 管理员"], ["owner", "群主"], ["admin", "群管理员"], ["member", "群成员"], ["everyone", "所有人"]];
const PRESET_CHIPS = [["paper", "纸面"], ["ink", "墨色"], ["modern", "现代"], ["bubble", "气泡"]];

let SECTIONS = [];
let FIELDS = [];
let FIELD_BY_KEY = new Map();
let OVERRIDE_KEYS = new Set();

const state = {
  saved: null,
  draft: null,
  legacyCssWarnings: [],
  defaultHelpOverview: "",
  scope: "global",
  section: "trigger",
  overrideGroup: "",
  showAdvanced: false,
  saving: false,
  groups: () => [],
  onChange: () => {},
};

const clone = (value) => structuredClone(value);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function applySchema(schema) {
  SECTIONS = (schema.sections || []).map((sec) => ({
    ...sec,
    fields: Array.isArray(sec.fields) ? [...sec.fields] : [],
  }));
  FIELDS = [];
  FIELD_BY_KEY = new Map();
  OVERRIDE_KEYS = new Set(schema.override_keys || schema.group_override_keys || []);
  for (const sec of SECTIONS) {
    for (const field of sec.fields) {
      const enriched = { ...field, section: sec.id };
      FIELDS.push(enriched);
      FIELD_BY_KEY.set(enriched.key, enriched);
    }
  }
  state.legacyCssWarnings = schema.legacy_css_warnings || [];
  state.defaultHelpOverview = schema.default_help_overview || "";
  if (SECTIONS.length && !SECTIONS.some((s) => s.id === state.section)) {
    state.section = SECTIONS[0].id;
  }
}

function display(field, value) {
  if (value === undefined) return "继承全局";
  if (field?.type === "boolean") return value ? "开启" : "关闭";
  if (field?.type === "select") return (field.options.find(([key]) => key === value) || [value, value])[1];
  if (field?.type === "roles") return value.map((role) => (ROLE_OPTIONS.find(([key]) => key === role) || [role, role])[1]).join("、") || "无";
  if (Array.isArray(value)) return value.join("、") || "（空）";
  if (typeof value === "string") return value.length > 40 ? `${value.slice(0, 40)}…` : value || "（空）";
  return String(value);
}

// ── 差异 ─────────────────────────────────────

export function changes() {
  if (!state.saved || !state.draft) return [];
  const result = [];
  for (const field of FIELDS) {
    if (field.key === "author_aliases") continue;
    if (!same(state.saved[field.key], state.draft[field.key])) {
      result.push({ key: field.key, name: field.label, from: display(field, state.saved[field.key]), to: display(field, state.draft[field.key]) });
    }
  }
  const before = state.saved.group_overrides || {};
  const after = state.draft.group_overrides || {};
  for (const group of [...new Set([...Object.keys(before), ...Object.keys(after)])].sort()) {
    const a = before[group] || {};
    const b = after[group] || {};
    for (const key of [...new Set([...Object.keys(a), ...Object.keys(b)])]) {
      if (same(a[key], b[key])) continue;
      const field = FIELD_BY_KEY.get(key);
      result.push({ key: `override:${group}:${key}`, group, name: `群 ${group} · ${field?.label || key}`, from: display(field, a[key]), to: display(field, b[key]) });
    }
  }
  if (!same(state.saved.author_aliases || {}, state.draft.author_aliases || {})) {
    const count = (map) => Object.values(map || {}).reduce((sum, targets) => sum + Object.values(targets).reduce((n, list) => n + list.length, 0), 0);
    result.push({ key: "author_aliases", name: "作者别名", from: `${count(state.saved.author_aliases)} 个别名`, to: `${count(state.draft.author_aliases)} 个别名` });
  }
  return result;
}

export const isDirty = () => changes().length > 0;

function sectionDirty(sectionId) {
  if (state.scope === "override") {
    const prefix = `override:${state.overrideGroup}:`;
    return changes().some((change) => change.key.startsWith(prefix)
      && FIELD_BY_KEY.get(change.key.slice(prefix.length))?.section === sectionId);
  }
  return changes().some((change) => FIELD_BY_KEY.get(change.key)?.section === sectionId);
}

function visibleFields(section) {
  return section.fields.filter((field) => {
    if (state.scope === "override" && !OVERRIDE_KEYS.has(field.key)) return false;
    if (state.showAdvanced || field.level !== "advanced") return true;
    // 已有未保存改动的高级项保持可见，避免用户丢失感知。
    if (state.scope === "override") {
      return Object.hasOwn(state.draft?.group_overrides?.[state.overrideGroup] || {}, field.key);
    }
    return !same(state.saved?.[field.key], state.draft?.[field.key]);
  });
}

function visibleSections() {
  return SECTIONS.filter((section) => visibleFields(section).length > 0);
}

// ── 控件 ─────────────────────────────────────

function parseLines(value) {
  return [...new Set(value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean))];
}

function fillSeg(bar, ratio) {
  const on = Math.round(bar.children.length * Math.max(0, Math.min(1, ratio)));
  [...bar.children].forEach((cell, index) => cell.classList.toggle("on", index < on));
}

function control(field, value, onChange, { disabled = false, id } = {}) {
  const common = { id, disabled };
  let current = value;
  switch (field.type) {
    case "boolean": {
      const button = el("button.switch", { ...common, type: "button", role: "switch", "aria-checked": String(Boolean(current)), class: `switch${current ? " on" : ""}`, "aria-label": field.label });
      button.addEventListener("click", () => {
        current = !current;
        button.classList.toggle("on", current);
        button.setAttribute("aria-checked", String(current));
        onChange(current);
      });
      return button;
    }
    case "select": {
      const group = el("div.segmented", { role: "radiogroup", "aria-label": field.label }, el("span.seg-pill", { "aria-hidden": "true" }));
      (field.options || []).forEach(([key, label]) => {
        const option = el("button", { type: "button", role: "radio", "aria-checked": String(current === key), class: current === key ? "on" : "", disabled, text: label, dataset: { value: key } });
        option.addEventListener("click", () => {
          if (current === key) return;
          current = key;
          $$(":scope > button", group).forEach((item) => {
            const on = item.dataset.value === key;
            item.classList.toggle("on", on);
            item.setAttribute("aria-checked", String(on));
          });
          slide(group);
          onChange(key);
        });
        group.append(option);
      });
      requestAnimationFrame(() => slide(group, true));
      return group;
    }
    case "number": {
      const input = el("input.input.num", { ...common, type: "number", min: field.min, max: field.max, step: "1", value: String(current ?? "") });
      const ranged = field.max - field.min <= 200;
      const bar = ranged ? segBar(24, ((current ?? field.min) - field.min) / (field.max - field.min || 1)) : null;
      input.addEventListener("change", () => {
        const number = Number(input.value);
        if (!Number.isInteger(number) || number < field.min || number > field.max) {
          input.classList.remove("err");
          void input.offsetWidth;
          input.classList.add("err");
          input.setAttribute("aria-invalid", "true");
          input.title = `请输入 ${field.min} 到 ${field.max} 之间的整数`;
          return;
        }
        input.removeAttribute("aria-invalid");
        input.classList.remove("err");
        current = number;
        if (bar) fillSeg(bar, (number - field.min) / (field.max - field.min || 1));
        onChange(number);
      });
      return ranged ? el("div.seg-input", {}, el("div.row", {}, bar, input)) : input;
    }
    case "list":
    case "textarea": {
      const area = el("textarea.input.area", { ...common, rows: field.type === "list" ? 3 : field.key === "help_overview_template" ? 9 : 4, spellcheck: "false" });
      area.value = field.type === "list" ? (current || []).join("\n") : current || "";
      const sync = () => onChange(field.type === "list" ? parseLines(area.value) : area.value);
      area.addEventListener("change", sync);
      if (field.type === "textarea") area.addEventListener("input", sync);
      return area;
    }
    case "roles": {
      const group = el("div.role-chips", { role: "group", "aria-label": field.label });
      ROLE_OPTIONS.forEach(([key, label]) => {
        const has = (current || []).includes(key);
        const chip = el("button.role-chip", { type: "button", "aria-pressed": String(has), class: `role-chip${has ? " on" : ""}`, disabled, text: label });
        chip.addEventListener("click", () => {
          const on = current.includes(key);
          const next = on ? current.filter((role) => role !== key) : [...current, key];
          if (!next.length) {
            chip.classList.remove("err");
            void chip.offsetWidth;
            chip.classList.add("err");
            toast("至少保留一个角色", "info");
            return;
          }
          current = next;
          chip.classList.toggle("on", !on);
          chip.setAttribute("aria-pressed", String(!on));
          onChange(next);
        });
        group.append(chip);
      });
      return group;
    }
    case "aliases":
      return aliasEditor(current || {}, onChange);
    default: {
      const input = el("input.input", { ...common, type: "text", value: current ?? "" });
      input.addEventListener("change", () => onChange(input.value));
      return input;
    }
  }
}

function aliasEditor(value, onChange) {
  const rows = Object.entries(value).flatMap(([group, targets]) =>
    Object.entries(targets).map(([user, aliases]) => ({ group, user, aliases: aliases.join("，") })));
  const list = el("div.alias-list");
  const commit = () => {
    const result = {};
    for (const row of rows) {
      const group = row.group.trim();
      const user = row.user.trim();
      const aliases = [...new Set(row.aliases.split(/[，,\n]/).map((item) => item.trim()).filter(Boolean))];
      if (!group || !user || !aliases.length) continue;
      result[group] ||= {};
      result[group][user] = [...new Set([...(result[group][user] || []), ...aliases])];
    }
    onChange(result);
  };
  const rowNode = (row) => {
    const input = (key, label, placeholder, numeric) => {
      const node = el("input.input", { type: "text", value: row[key], placeholder, "aria-label": label, inputmode: numeric ? "numeric" : null });
      node.addEventListener("change", () => { row[key] = node.value; commit(); });
      return node;
    };
    const node = el("div.alias-row", {},
      input("group", "群号", "群号", true),
      input("user", "QQ", "QQ", true),
      input("aliases", "别名", "别名，用逗号分隔", false));
    node.append(el("button.icon-btn", {
      type: "button",
      "aria-label": "删除这一行",
      onclick: () => {
        rows.splice(rows.indexOf(row), 1);
        leave(node);
        commit();
      },
    }, icon("x")));
    return node;
  };
  list.append(...rows.map(rowNode));
  const add = el("button.btn.btn-ghost.btn-sm", {
    type: "button",
    onclick: () => {
      const row = { group: state.overrideGroup || "", user: "", aliases: "" };
      rows.push(row);
      const node = rowNode(row);
      list.append(node);
      $("input", node).focus();
    },
  }, "添加别名");
  return el("div.alias-editor", {}, list, add);
}

function leave(node, done) {
  if (reducedMotion()) {
    node.remove();
    done?.();
    return;
  }
  node.style.height = `${node.offsetHeight}px`;
  node.classList.add("leaving");
  setTimeout(() => {
    node.classList.add("collapsing");
    node.style.height = "0px";
    setTimeout(() => {
      node.remove();
      done?.();
    }, 200);
  }, 160);
}

function slide(container, instant = false) {
  if (!container) return;
  const pill = $(":scope > .seg-pill, :scope > .tab-pill", container);
  const active = $(":scope > .on", container);
  if (!pill) return;
  if (!active || !active.offsetWidth) {
    pill.style.opacity = "0";
    return;
  }
  if (instant || reducedMotion()) pill.style.transition = "none";
  Object.assign(pill.style, {
    opacity: "1",
    width: `${active.offsetWidth}px`,
    height: `${active.offsetHeight}px`,
    transform: `translate(${active.offsetLeft}px, ${active.offsetTop}px)`,
  });
  if (instant) requestAnimationFrame(() => { pill.style.transition = ""; });
}

function formRow(field, isChanged, controlNode, extra) {
  const id = `cfg-${field.key}`;
  return el("div.form-row", { class: `form-row${isChanged ? " changed" : ""}`, dataset: { key: field.key } },
    el("div.lbl", {},
      el("label", { for: id },
        el("strong", { text: field.label }),
        field.level === "advanced" ? el("span.adv-tag", { text: "高级" }) : null),
      extra),
    el("div", {}, controlNode, field.hint ? el("div.help", { text: field.hint }) : null));
}

function flash(row) {
  if (!row || reducedMotion()) return;
  row.classList.remove("flash");
  void row.offsetWidth;
  row.classList.add("flash");
  setTimeout(() => row.classList.remove("flash"), 320);
}

function changed(key, changedNow) {
  const row = $(`#config-body .form-row[data-key="${CSS.escape(key)}"]`);
  if (row) {
    row.classList.toggle("changed", changedNow);
    flash(row);
  }
  updateTabDots();
  renderDraft();
  markPreviewStale();
}

// ── 分区标签与范围 ───────────────────────────

function renderTabs() {
  const tabs = $("#anchors");
  const sections = visibleSections();
  if (!sections.length) return;
  if (!sections.some((section) => section.id === state.section)) state.section = sections[0].id;
  tabs.replaceChildren(el("span.tab-pill", { "aria-hidden": "true" }), ...sections.map((section) => el("button", {
    type: "button",
    role: "tab",
    id: `tab-${section.id}`,
    class: state.section === section.id ? "on" : "",
    "aria-selected": String(state.section === section.id),
    "aria-controls": "config-body",
    tabindex: state.section === section.id ? "0" : "-1",
    dataset: { section: section.id },
  }, section.title, el("span.mod", { "aria-hidden": "true", hidden: !sectionDirty(section.id) }))));
  requestAnimationFrame(() => slide(tabs, true));
}

function updateTabDots() {
  $$("#anchors [data-section]").forEach((tab) => {
    const dirty = sectionDirty(tab.dataset.section);
    const dot = $(".mod", tab);
    if (dot.hidden === !dirty) return;
    dot.hidden = !dirty;
    if (dirty && !reducedMotion()) {
      dot.animate([{ transform: "scale(.4)", opacity: 0 }, { transform: "scale(1)", opacity: 1 }], { duration: 200, easing: "cubic-bezier(.2,.8,.2,1)" });
    }
  });
}

function selectSection(id, { focus = false } = {}) {
  if (id === state.section) return;
  const order = visibleSections().map((section) => section.id);
  const direction = order.indexOf(id) > order.indexOf(state.section) ? 1 : -1;
  state.section = id;
  $$("#anchors [data-section]").forEach((tab) => {
    const on = tab.dataset.section === id;
    tab.classList.toggle("on", on);
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : "-1";
    if (on && focus) tab.focus();
  });
  slide($("#anchors"));
  renderBody(direction);
}

function sectionCard(section, rows, banner = null) {
  return el("section.card.card-pad.cfg-section", { id: `sec-${section.id}`, role: "tabpanel", "aria-labelledby": `tab-${section.id}` },
    el("div.card-title", {}, el("div", {}, el("h3", { text: section.title }), el("p", { text: section.description }))),
    banner,
    rows);
}

// ── 旧 CSS 诊断与卡片草稿预览 ────────────────

function legacyCssBanner() {
  if (!state.legacyCssWarnings.length || !state.draft?.card_custom_css) return null;
  const migrate = el("button.btn.btn-tonal.btn-sm", {
    type: "button",
    text: "清空旧 CSS 并切至现代预设",
    onclick: () => {
      state.draft.card_custom_css = "";
      state.draft.card_preset = "modern";
      renderBody();
      updateTabDots();
      renderDraft();
      toast("已写入草稿，请点击右下角“保存”生效");
    },
  });
  return el("div.warn-banner", { role: "status" },
    el("div", {},
      el("strong", { text: "检测到旧版 1.x 卡片自定义 CSS 选择器" }),
      el("p", { text: `发现失效选择器（${state.legacyCssWarnings.join("、")}），在 3.0 模板中不会生效。建议切换为内置预设。` })),
    migrate);
}

const PREVIEW_KINDS = { card: "quote", help: "help" };
const previews = {};

function previewPanel(sectionId) {
  const kind = PREVIEW_KINDS[sectionId];
  const last = previews[kind];
  const result = el("div.preview-result", { "aria-live": "polite" });
  const stale = el("p.preview-stale", { text: "草稿已有新的修改，重新生成可查看最新效果。", hidden: true });
  const sample = kind === "quote"
    ? el("textarea.input.area", { rows: 2, placeholder: "示例文字（留空使用默认句子）", "aria-label": "示例文字" })
    : null;
  if (sample && last?.text) sample.value = last.text;
  const button = el("button.btn.btn-tonal", { type: "button", icon: "image" }, "生成预览");
  const showImages = (images) => {
    const buttons = images.map((url, index) => el("button.thumb.preview-thumb", {
      type: "button",
      "aria-label": `放大查看第 ${index + 1} 张`,
    }, el("img", { src: url, alt: `卡片预览第 ${index + 1} 张` })));
    buttons.forEach((thumb, index) => thumb.addEventListener("click", () => openLightbox(buttons, index)));
    result.replaceChildren(el("div.preview-images", {}, buttons));
  };
  const runPreview = () => busy(button, "生成中", async () => {
    const draft = JSON.stringify(state.draft);
    try {
      const response = await bridge.apiPost("preview/draft", {
        kind,
        config: state.draft,
        text: sample ? sample.value : "",
      });
      previews[kind] = { images: response.images || [], draft, text: sample?.value || "" };
      stale.hidden = true;
      showImages(previews[kind].images);
    } catch (error) {
      result.replaceChildren(el("div.inline-error", { role: "alert", text: error.message }));
    }
  });
  button.addEventListener("click", runPreview);
  const presetBar = kind === "quote"
    ? el("div.preset-bar", {},
      el("span.muted", { text: "快速对比预设：" }),
      ...PRESET_CHIPS.map(([id, label]) => el("button.role-chip", {
        type: "button",
        class: `role-chip${state.draft?.card_preset === id ? " on" : ""}`,
        text: label,
        onclick: () => {
          state.draft.card_preset = id;
          renderBody();
          updateTabDots();
          renderDraft();
        },
      })))
    : null;
  const helpTools = kind === "help" && state.defaultHelpOverview
    ? el("div.preset-bar", {},
      el("span.muted", { text: "快速自定义：" }),
      el("button.btn.btn-ghost.btn-sm", {
        type: "button",
        text: "填入默认帮助模板",
        onclick: () => {
          state.draft.help_overview_template = state.defaultHelpOverview;
          renderBody();
          updateTabDots();
          renderDraft();
          markPreviewStale();
          toast("已将内置默认帮助填入总帮助模板，可直接修改并预览");
        },
      }))
    : null;
  if (last) {
    showImages(last.images);
    stale.hidden = last.draft === JSON.stringify(state.draft);
  } else {
    result.append(el("p.muted", { text: "生成后在这里显示，点击图片可放大。" }));
  }
  return el("div.preview-panel", { dataset: { previewKind: kind } },
    el("div.preview-head", {},
      el("div", {}, el("strong", { text: kind === "help" ? "帮助卡片预览" : "群典卡片预览" }),
        el("p.muted", { text: "使用当前草稿，未保存的修改也会生效；渲染走所配置的文转图服务。" })),
      button),
    presetBar,
    helpTools,
    sample,
    stale,
    result);
}

function markPreviewStale() {
  const panel = $("#config-body [data-preview-kind]");
  const last = panel && previews[panel.dataset.previewKind];
  if (!last) return;
  $(".preview-stale", panel).hidden = last.draft === JSON.stringify(state.draft);
}

function renderGlobal() {
  const section = SECTIONS.find((item) => item.id === state.section);
  if (!section) return [];
  const fields = visibleFields(section);
  const card = sectionCard(
    section,
    fields.map((field) => formRow(
      field,
      !same(state.saved[field.key], state.draft[field.key]),
      control(field, state.draft[field.key], (value) => {
        state.draft[field.key] = value;
        changed(field.key, !same(state.saved[field.key], value));
      }, { id: `cfg-${field.key}` }),
    )),
    section.id === "card" ? legacyCssBanner() : null,
  );
  if (PREVIEW_KINDS[section.id]) card.append(previewPanel(section.id));
  return [card];
}

function overrideRow(field) {
  const group = state.overrideGroup;
  const overrides = state.draft.group_overrides || (state.draft.group_overrides = {});
  const current = () => overrides[group] || {};
  const savedValue = () => state.saved.group_overrides?.[group]?.[field.key];
  const enabled = Object.hasOwn(current(), field.key);
  const toggle = el("button.switch.switch-sm", {
    type: "button", role: "switch", "aria-checked": String(enabled), class: `switch switch-sm${enabled ? " on" : ""}`,
    "aria-label": `覆盖${field.label}`,
  });
  const node = control(field, enabled ? current()[field.key] : state.draft[field.key], (value) => {
    overrides[group] = { ...current(), [field.key]: value };
    changed(field.key, !same(value, savedValue()));
  }, { disabled: !enabled, id: `cfg-${field.key}` });
  const row = formRow(field, !same(current()[field.key], savedValue()), node,
    el("span.override-toggle", {}, toggle, enabled ? "覆盖中" : "继承全局"));
  toggle.addEventListener("click", () => {
    const next = { ...current() };
    if (Object.hasOwn(next, field.key)) delete next[field.key];
    else next[field.key] = clone(state.draft[field.key]);
    if (Object.keys(next).length) overrides[group] = next; else delete overrides[group];
    toggle.classList.toggle("on");
    toggle.setAttribute("aria-checked", String(Object.hasOwn(next, field.key)));
    setTimeout(() => {
      const fresh = overrideRow(field);
      row.replaceWith(fresh);
      flash(fresh);
      $(".switch-sm", fresh).focus();
    }, reducedMotion() ? 0 : 200);
    updateOverrideSummary();
    updateTabDots();
    renderDraft();
  });
  return row;
}

function updateOverrideSummary() {
  const count = Object.keys(state.draft.group_overrides?.[state.overrideGroup] || {}).length;
  const summary = $("#override-summary");
  if (summary && state.overrideGroup) summary.textContent = `群 ${state.overrideGroup} · ${count} 个字段覆盖中，其余继承全局配置。`;
  const clear = $("#override-clear");
  if (clear) clear.disabled = !count;
}

function renderOverride() {
  const known = [...new Set([...state.groups(), ...Object.keys(state.draft.group_overrides || {})])].sort();
  const select = el("select.input", { id: "override-select", "aria-label": "选择群聊" },
    el("option", { value: "", text: known.length ? "选择群聊" : "暂无群聊" }),
    known.map((id) => el("option", { value: id, text: `${id}${state.draft.group_overrides?.[id] ? " · 已覆盖" : ""}` })));
  select.value = state.overrideGroup;
  select.addEventListener("change", () => openGroup(select.value));
  const input = el("input.input", { type: "text", inputmode: "numeric", placeholder: "或输入群号", "aria-label": "输入群号" });
  const open = el("button.btn.btn-ghost", { type: "button", text: "打开" });
  open.addEventListener("click", () => {
    const value = input.value.trim();
    if (!/^\d+$/.test(value) || value === "0") {
      input.classList.remove("err");
      void input.offsetWidth;
      input.classList.add("err");
      toast("群号必须是正整数", "bad");
      return;
    }
    openGroup(value);
  });
  const clear = el("button.btn.btn-danger.btn-sm", { id: "override-clear", type: "button", text: "清空本群覆盖" });
  clear.addEventListener("click", async () => {
    const group = state.overrideGroup;
    const count = Object.keys(state.draft.group_overrides?.[group] || {}).length;
    if (!await confirmAction({ title: "清空群聊覆盖", message: `将从草稿中移除群 ${group} 的 ${count} 个覆盖字段，保存后生效。`, confirm: "清空覆盖" })) return;
    delete state.draft.group_overrides[group];
    refresh();
  });
  const picker = el("div.card.card-pad", {},
    el("div.card-title", {},
      el("div", {}, el("h3", { text: "群聊覆盖" }),
        el("p", { id: "override-summary", text: "只覆盖打开开关的字段，其余继续继承全局配置。" })),
      state.overrideGroup ? clear : null),
    el("div.picker", {}, el("label.field", {}, "群聊", select), el("label.field", {}, "群号", input), open));
  if (!state.overrideGroup) return [picker];
  const section = SECTIONS.find((item) => item.id === state.section);
  if (!section) return [picker];
  const fields = visibleFields(section);
  return [picker, sectionCard(section, fields.map(overrideRow))];
}

function openGroup(group) {
  state.overrideGroup = group;
  renderScope();
  renderBody();
  updateOverrideSummary();
}

function renderJson() {
  const area = el("textarea.input.area.code", { id: "config-json", rows: 24, spellcheck: "false", "aria-label": "完整配置 JSON" });
  area.value = JSON.stringify(state.draft, null, 2);
  const error = el("div.inline-error", { id: "json-error", role: "alert", hidden: true });
  const apply = el("button.btn.btn-primary", { type: "button", text: "应用到草稿" });
  apply.addEventListener("click", () => {
    let parsed;
    try {
      parsed = JSON.parse(area.value);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("顶层必须是对象");
    } catch (exc) {
      error.hidden = false;
      error.textContent = `JSON 无法解析：${exc.message}`;
      area.classList.remove("err");
      void area.offsetWidth;
      area.classList.add("err");
      return;
    }
    error.hidden = true;
    area.classList.remove("err");
    const next = clone(state.draft);
    for (const key of Object.keys(next)) if (Object.hasOwn(parsed, key)) next[key] = parsed[key];
    state.draft = next;
    renderDraft();
    toast("已应用到草稿，保存前仍可继续修改");
  });
  const format = el("button.btn.btn-ghost", { type: "button", text: "重新生成" });
  format.addEventListener("click", () => { area.value = JSON.stringify(state.draft, null, 2); error.hidden = true; });
  return [el("section.card.card-pad", {},
    el("div.card-title", {}, el("div", {}, el("h3", { text: "高级 JSON" }), el("p", { text: "批量粘贴完整配置；应用只更新草稿，最终由后端校验。" }))),
    error, area, el("div.inline-actions", {}, apply, format))];
}

function renderBody(direction = 0) {
  const body = $("#config-body");
  body.replaceChildren(...(state.scope === "global" ? renderGlobal() : state.scope === "override" ? renderOverride() : renderJson()));
  body.classList.remove("swap-left", "swap-right", "swap-up");
  void body.offsetWidth;
  body.classList.add(direction > 0 ? "swap-right" : direction < 0 ? "swap-left" : "swap-up");
  hydrate(body);
}

function renderScope() {
  $$("#scope > button").forEach((button) => {
    const on = button.dataset.scope === state.scope;
    button.classList.toggle("on", on);
    button.setAttribute("aria-checked", String(on));
  });
  slide($("#scope"));
  const tabs = $("#anchors");
  tabs.hidden = state.scope === "json" || (state.scope === "override" && !state.overrideGroup);
  if (!tabs.hidden) renderTabs();
}

// ── 右侧草稿差异 ─────────────────────────────

function renderDraft() {
  const list = changes();
  state.onChange(list.length);
  const side = $("#config-side");
  if (!list.length) {
    side.replaceChildren(el("div.side-body", {},
      el("h3", { text: "当前无未保存修改" }),
      el("p.muted", { text: "所有配置项由后端 Schema 统一校验。修改后会汇总在这里，右下角出现保存入口。" }),
      el("dl.kv", {},
        el("dt", { text: "群聊覆盖" }), el("dd", { text: `${Object.keys(state.draft?.group_overrides || {}).length} 个群` }),
        el("dt", { text: "作者别名" }), el("dd", { text: `${Object.values(state.draft?.author_aliases || {}).reduce((s, t) => s + Object.values(t).reduce((n, l) => n + l.length, 0), 0)} 个` }),
        el("dt", { text: "高级配置" }), el("dd", { text: state.showAdvanced ? "已展开" : "已折叠" }))));
    return;
  }
  side.replaceChildren(el("div.side-body", {},
    el("h3", { text: `待保存 · ${list.length} 项` }),
    el("ul.diff", {}, list.map((item) => el("li", {},
      el("span.name", { text: item.name }),
      el("span.from", { text: item.from }),
      el("span.to", { text: item.to }))))));
}

function refresh() {
  if (!state.draft) return;
  renderScope();
  renderBody();
  renderDraft();
  updateOverrideSummary();
}

export async function loadConfig() {
  const [schema, config] = await Promise.all([
    bridge.apiGet("config/schema"),
    bridge.apiGet("config"),
  ]);
  applySchema(schema);
  state.saved = clone(config);
  state.draft = clone(config);
  refresh();
}

export function onShowConfig() {
  requestAnimationFrame(() => {
    slide($("#scope"), true);
    slide($("#anchors"), true);
  });
}

export function discard() {
  if (!state.saved) return;
  state.draft = clone(state.saved);
  $("#save-error").hidden = true;
  refresh();
  toast("已放弃未保存的修改", "info");
}

export async function save(button) {
  if (state.saving || !state.draft) return;
  const errBox = $("#save-error");
  errBox.hidden = true;
  const aliasChanged = !same(state.saved.author_aliases || {}, state.draft.author_aliases || {});
  if (aliasChanged) {
    try {
      const preview = await bridge.apiPost("aliases/preview", { author_aliases: state.draft.author_aliases });
      if (preview.affected_records > 0) {
        const ok = await confirmAction({
          title: "保存作者别名",
          message: `本次别名修改将影响 ${preview.affected_records} 条记录中的 ${preview.affected_nodes} 个节点归属（不修改原始存档）。确认保存吗？`,
          confirm: "确认保存",
          danger: false,
        });
        if (!ok) return;
      }
    } catch (error) {
      errBox.textContent = `别名校验失败：${error.message}`;
      errBox.hidden = false;
      return;
    }
  }
  state.saving = true;
  try {
    await busy(button, "保存中", async () => {
      const saved = await bridge.apiPost("config/save", state.draft);
      state.saved = clone(saved);
      state.draft = clone(saved);
      const schema = await bridge.apiGet("config/schema");
      state.legacyCssWarnings = schema.legacy_css_warnings || [];
  state.defaultHelpOverview = schema.default_help_overview || "";
      refresh();
      toast("配置已保存并生效");
    });
  } catch (error) {
    errBox.textContent = `保存失败：${error.message}`;
    errBox.hidden = false;
    toast(`保存失败：${error.message}`, "bad");
  } finally {
    state.saving = false;
  }
}

export function initConfig({ groups, onChange }) {
  state.groups = groups;
  state.onChange = onChange;
  $("#scope").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-scope]");
    if (!button || button.dataset.scope === state.scope) return;
    state.scope = button.dataset.scope;
    renderScope();
    renderBody();
  });
  $("#anchors").addEventListener("click", (event) => {
    const tab = event.target.closest("button[data-section]");
    if (tab) selectSection(tab.dataset.section);
  });
  $("#anchors").addEventListener("keydown", (event) => {
    const tabs = $$("#anchors [data-section]");
    const idx = tabs.indexOf(document.activeElement);
    if (idx < 0) return;
    if (event.key === "ArrowRight") { event.preventDefault(); selectSection(tabs[(idx + 1) % tabs.length].dataset.section, { focus: true }); }
    if (event.key === "ArrowLeft") { event.preventDefault(); selectSection(tabs[(idx - 1 + tabs.length) % tabs.length].dataset.section, { focus: true }); }
  });
  $("#show-advanced").addEventListener("click", (event) => {
    const btn = event.currentTarget;
    state.showAdvanced = !state.showAdvanced;
    btn.classList.toggle("on", state.showAdvanced);
    btn.setAttribute("aria-checked", String(state.showAdvanced));
    refresh();
  });
  window.addEventListener("resize", () => {
    slide($("#scope"), true);
    slide($("#anchors"), true);
  });
}
