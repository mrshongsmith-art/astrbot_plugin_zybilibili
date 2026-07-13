const PUSH_TYPES = ["直播", "转发", "抽奖", "视频", "专栏", "图文"];
let groups = [];

const statusNode = document.querySelector("#status");
const groupsNode = document.querySelector("#groups");

function showStatus(message, error = false) {
  statusNode.textContent = message || "";
  statusNode.classList.toggle("error", error);
}

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function normalizeGroup(group) {
  return {
    umo: String(group.umo || ""),
    target_id: String(group.target_id || ""),
    session_name: String(group.session_name || ""),
    subscriptions: (Array.isArray(group.subscriptions) ? group.subscriptions : []).map((sub) => ({
      uid: String(sub.uid || ""),
      up_name: String(sub.up_name || sub.uid || ""),
      push_types: PUSH_TYPES.filter((type) => (sub.push_types || []).includes(type)),
      enabled: sub.enabled !== false,
    })),
  };
}

function render() {
  if (!groups.length) {
    groupsNode.innerHTML = '<div class="empty">暂无群组订阅，点击“新增群组”开始配置。</div>';
    return;
  }
  groupsNode.innerHTML = groups.map((group, groupIndex) => {
    const title = group.session_name || group.target_id || group.umo || "新群组";
    const subscriptions = group.subscriptions.map((sub, subIndex) => `
      <div class="subscription" data-group="${groupIndex}" data-sub="${subIndex}">
        <label class="field">UID<input data-field="uid" value="${esc(sub.uid)}" inputmode="numeric" /></label>
        <label class="field">UP 主名称<input data-field="up_name" value="${esc(sub.up_name)}" /></label>
        <div class="types">${PUSH_TYPES.map((type) => `<label><input type="checkbox" data-type="${type}" ${sub.push_types.includes(type) ? "checked" : ""} />${type}</label>`).join("")}</div>
        <div><label class="enabled"><input type="checkbox" data-field="enabled" ${sub.enabled ? "checked" : ""} />启用</label><button class="button danger" data-action="delete-sub">删除</button></div>
      </div>`).join("");
    return `
      <details class="group-card">
        <summary class="group-summary"><span class="group-title">${esc(title)}</span><span class="group-count">${group.subscriptions.length} 个 UP · ${esc(group.target_id || "未填写群号")}</span></summary>
        <div class="group-body">
          <div class="group-meta">
            <label class="field">群号/目标 ID<input data-group-field="target_id" data-group="${groupIndex}" value="${esc(group.target_id)}" /></label>
            <button class="button danger" data-action="delete-group" data-group="${groupIndex}">删除群组</button>
          </div>
          <div class="subscriptions">${subscriptions || '<div class="empty">该群组还没有 UP 主。</div>'}</div>
          <button class="button secondary" data-action="add-sub" data-group="${groupIndex}">添加 UP 主</button>
        </div>
      </details>`;
  }).join("");
}

function readForm() {
  document.querySelectorAll("[data-group-field]").forEach((input) => {
    const group = groups[Number(input.dataset.group)];
    group[input.dataset.groupField] = input.value.trim();
  });
  document.querySelectorAll(".subscription").forEach((row) => {
    const group = groups[Number(row.dataset.group)];
    const sub = group.subscriptions[Number(row.dataset.sub)];
    row.querySelectorAll("[data-field]").forEach((input) => {
      sub[input.dataset.field] = input.type === "checkbox" ? input.checked : input.value.trim();
    });
    sub.push_types = [...row.querySelectorAll("[data-type]:checked")].map((input) => input.dataset.type);
  });
}

async function load() {
  showStatus("正在加载订阅…");
  try {
    const result = await window.AstrBotPluginPage.apiGet("subscriptions");
    groups = (result.groups || []).map(normalizeGroup);
    render();
    showStatus(`已加载 ${groups.length} 个群组`);
  } catch (error) {
    showStatus(`加载失败：${error.message}`, true);
  }
}

async function save() {
  readForm();
  for (const group of groups) {
    if (!group.target_id && !group.umo) throw new Error("每个群组至少需要填写群号/目标 ID");
    for (const sub of group.subscriptions) {
      if (!/^\d+$/.test(sub.uid)) throw new Error(`UID 格式错误：${sub.uid}`);
      if (!sub.push_types.length) throw new Error(`UID ${sub.uid} 至少选择一种推送类型`);
    }
  }
  const result = await window.AstrBotPluginPage.apiPost("subscriptions", { groups });
  showStatus(result.message || "保存成功");
  await load();
}

groupsNode.addEventListener("input", () => { readForm(); });
groupsNode.addEventListener("change", () => { readForm(); });
groupsNode.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  event.preventDefault();
  readForm();
  const groupIndex = Number(button.dataset.group);
  const action = button.dataset.action;
  if (action === "delete-group") groups.splice(groupIndex, 1);
  if (action === "add-sub") groups[groupIndex].subscriptions.push({ uid: "", up_name: "", push_types: [...PUSH_TYPES], enabled: true });
  if (action === "delete-sub") groups[groupIndex].subscriptions.splice(Number(button.closest(".subscription").dataset.sub), 1);
  render();
});

document.querySelector("#add-group").addEventListener("click", () => {
  readForm();
  groups.push({ umo: "", target_id: "", session_name: "新群组", subscriptions: [] });
  render();
});
document.querySelector("#refresh").addEventListener("click", load);
document.querySelector("#save").addEventListener("click", async () => {
  try { await save(); } catch (error) { showStatus(`保存失败：${error.message}`, true); }
});

window.AstrBotPluginPage.ready().then(load).catch((error) => showStatus(`页面初始化失败：${error.message}`, true));
