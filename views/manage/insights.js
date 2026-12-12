// 数据看板模块：KPI、月度收录趋势、24h 活跃时段、上典/收录/热门排行与热门标签跳转。

import { $, bridge, countUp, el, segBar, task, toast } from "./core.js";

const state = {
  group: "",
  groups: () => [],
  onFilterTag: () => {},
  onSelectRecord: () => {},
};

function kpi(label, value, unit, extra) {
  const num = el("span");
  const card = el("div.stat", {},
    el("div.label", {}, el("span", { text: label })),
    el("div.value", {}, num, unit ? el("small", { text: unit }) : null),
    extra);
  countUp(num, value);
  return card;
}

function barRows(items, maxVal, renderLabel, renderRight) {
  if (!items.length) return el("p.muted", { text: "暂无统计数据。" });
  return el("div.bar-list", {}, items.map((item) => el("div.bar-row", {},
    el("div.bar-head", {},
      renderLabel(item),
      el("span.mono", { text: renderRight(item) })),
    segBar(20, maxVal ? item.count / maxVal : 0))));
}

function renderEmpty(message) {
  $("#insights-kpis").replaceChildren();
  $("#insights-body").replaceChildren(el("div.card.card-pad.empty", { text: message }));
}

function renderData(data) {
  $("#insights-kpis").replaceChildren(
    kpi("有效群典", data.total || 0, "条", el("div.stat-sub", { text: `普通 ${data.messages || 0} · 转发 ${data.forwards || 0}` })),
    kpi("典中典精选", data.starred || 0, "条", el("div.stat-sub", { text: `含图片 ${data.with_images || 0} 条` })),
    kpi("累计播放热度", data.total_sends || 0, "次", el("div.stat-sub", { text: "随机抽典与推送累计" })),
    kpi("本月新增", data.this_month || 0, "条", el("div.stat-sub", { text: `标签 ${(data.tags || []).length} 个` })),
  );

  const months = data.months || [];
  const maxMonth = Math.max(1, ...months.map((m) => m.count));
  const monthCard = el("section.card.card-pad", {},
    el("div.card-title", {}, el("div", {}, el("h3", { text: "月度收录趋势" }), el("p", { text: "最近 12 个有记录月份的收录分布。" }))),
    barRows(months, maxMonth, (m) => el("span.mono", { text: m.month }), (m) => `${m.count} 条`));

  const hours = data.hours || [];
  const maxHour = Math.max(1, ...hours.map((h) => h.count));
  const hourBars = el("div.hour-chart", {}, hours.map((h) => {
    const pct = Math.max(4, Math.round((h.count / maxHour) * 100));
    return el("div.hour-col", { title: `${String(h.hour).padStart(2, "0")}:00 · ${h.count} 条` },
      el("i", { style: `height:${pct}%`, class: h.count === maxHour && h.count > 0 ? "peak" : "" }),
      el("span", { text: h.hour % 3 === 0 ? String(h.hour) : "" }));
  }));
  const hourCard = el("section.card.card-pad", {},
    el("div.card-title", {}, el("div", {}, el("h3", { text: "24 小时活跃时段" }), el("p", { text: "按服务器本地小时统计群典诞生高峰。" }))),
    hourBars);

  const authors = data.top_authors || [];
  const maxAuthor = Math.max(1, ...authors.map((a) => a.count));
  const authorCard = el("section.card.card-pad", {},
    el("div.card-title", {}, el("div", {}, el("h3", { text: "群友上典排行 Top 10" }), el("p", { text: "含普通消息与合并转发参与记录。" }))),
    barRows(authors, maxAuthor, (a) => el("span", { text: a.name }), (a) => `${a.count} 条`));

  const recorders = data.top_recorders || [];
  const maxRec = Math.max(1, ...recorders.map((r) => r.count));
  const hot = data.hot_records || [];
  const recorderCard = el("section.card.card-pad.stack", {},
    el("div", {},
      el("div.card-title", {}, el("div", {}, el("h3", { text: "最勤快收录者 Top 5" }), el("p", { text: "发掘群聊名场面的主力贡献者。" }))),
      barRows(recorders, maxRec, (r) => el("span", { text: r.name }), (r) => `${r.count} 条`)),
    el("div.divider"),
    el("div", {},
      el("div.card-title", {}, el("div", {}, el("h3", { text: "热门播放 Top 5" }), el("p", { text: "被随机抽到次数最多的群典。" }))),
      hot.length
        ? el("ul.hot-list", {}, hot.map((item) => el("li", {},
          el("button.hot-item", { type: "button", onclick: () => state.onSelectRecord(state.group, item.short_id) },
            el("span.chip.plain.mono", { text: `#${item.short_id}` }),
            el("span.hot-text", { text: `[${item.author}] ${item.excerpt || "[图片]"}` }),
            el("span.chip.ok", { text: `${item.send_count} 次` })))))
        : el("p.muted", { text: "还没有播放热度统计。" })));

  const tags = data.tags || [];
  const tagCard = el("section.card.card-pad.wide-span", {},
    el("div.card-title", {}, el("div", {}, el("h3", { text: "热门标签" }), el("p", { text: "点击任意标签将跳回记录页并按该标签筛选。" }))),
    tags.length
      ? el("div.tag-cloud", {}, tags.map((item) => el("button.tag-pill", {
        type: "button",
        onclick: () => state.onFilterTag(state.group, item.tag),
      }, `#${item.tag}`, el("small", { text: String(item.count) }))))
      : el("p.muted", { text: "当前群还没有使用标签。入典时附加 #标签 或在记录详情中添加。" }));

  $("#insights-body").replaceChildren(monthCard, hourCard, authorCard, recorderCard, tagCard);
}

export function syncInsightGroups(preferredGroup) {
  const select = $("#insights-group");
  const groups = state.groups();
  if (preferredGroup && groups.includes(preferredGroup)) state.group = preferredGroup;
  else if (!groups.includes(state.group)) state.group = groups[0] || "";
  select.replaceChildren(...(groups.length
    ? groups.map((id) => el("option", { value: id, text: id }))
    : [el("option", { value: "", text: "暂无群聊" })]));
  select.value = state.group;
  select.disabled = !groups.length;
}

export async function loadInsights(preferredGroup) {
  syncInsightGroups(preferredGroup);
  if (!state.group) {
    renderEmpty("暂无群典数据，收录记录后将自动生成看板。");
    return;
  }
  try {
    const data = await bridge.apiGet("insights", { group_id: state.group });
    renderData(data);
  } catch (error) {
    renderEmpty(`加载看板失败：${error.message}`);
    toast(`加载看板失败：${error.message}`, "bad");
  }
}

export function initInsights({ groups, onFilterTag, onSelectRecord }) {
  state.groups = groups;
  state.onFilterTag = onFilterTag;
  state.onSelectRecord = onSelectRecord;
  $("#insights-group").addEventListener("change", () => {
    state.group = $("#insights-group").value;
    task(() => loadInsights());
  });
}
