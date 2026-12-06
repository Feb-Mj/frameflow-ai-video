"use strict";
const $ = (s) => document.querySelector(s);
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const paths = {
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  film: "M4 3h16v18H4z M4 8h16 M4 16h16 M8 3v18 M16 3v18",
  flow: "M6 3h12v5H6z M6 16h12v5H6z M12 8v8 M8 12h8",
  image: "M3 3h18v18H3z M3 16l5-5 5 5 3-3 5 5 M15 7h.01",
  layers: "m12 3 10 5-10 5L2 8z M2 12l10 5 10-5 M2 16l10 5 10-5",
  cpu: "M6 6h12v12H6z M9 9h6v6H9z M9 2v4 M15 2v4 M9 18v4 M15 18v4 M2 9h4 M2 15h4 M18 9h4 M18 15h4",
  list: "M8 5h13 M8 12h13 M8 19h13 M3 5h.01 M3 12h.01 M3 19h.01",
  check: "m5 12 4 4L19 6",
  plus: "M12 5v14 M5 12h14",
  arrow: "M5 12h14 m-5-5 5 5-5 5",
  folder: "M3 7V4h6l3 3h9v13H3z",
  download: "M12 3v12 m-5-5 5 5 5-5 M4 16v5h16v-5",
  upload: "M12 16V4 m-5 5 5-5 5 5 M4 17v4h16v-4",
  clock: "M12 8v5l3 2 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0",
  info: "M12 11v6 M12 7h.01 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0",
  play: "m9 5 11 7-11 7z",
  coffee:
    "M5 7h12v8a5 5 0 0 1-5 5H10a5 5 0 0 1-5-5z M17 8h2a3 3 0 0 1 0 6h-2 M8 2v2 M12 2v2",
  edit: "m15 4 5 5-11 11H4v-5z M13 6l5 5",
  save: "M4 3h13l4 4v14H3V3z M7 3v6h9V3 M7 21v-8h10v8",
  mic: "M9 4a3 3 0 0 1 6 0v8a3 3 0 0 1-6 0z M5 10v2a7 7 0 0 0 14 0v-2 M12 19v3 M8 22h8",
  book: "M3 3h7a3 3 0 0 1 3 3v15a4 4 0 0 0-4-2H3z M13 6a3 3 0 0 1 3-3h5v16h-4a4 4 0 0 0-4 2",
  shield: "m12 2 9 4v6c0 5-9 10-9 10S3 17 3 12V6z m-5 10 3 3 5-6",
  money: "M3 5h18v14H3z M12 8v8 M9 10h6 M9 14h6",
};
function icon(name) {
  return `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name] || paths.grid}"/></svg>`;
}
const stageKeys = [
  "brief",
  "script",
  "storyboard",
  "assets",
  "assembly",
  "review",
];
const stageLabels = [
  "任务书",
  "脚本定稿",
  "分镜确认",
  "素材采用",
  "剪辑交接",
  "成片审核",
];
const navs = [
  ["overview", "grid", "制作总览"],
  ["workflow", "flow", "脚本与流程"],
  ["shots", "film", "分镜工作台"],
  ["candidates", "image", "候选素材"],
  ["models", "cpu", "模型岗位"],
  ["tasks", "list", "任务中心"],
  ["review", "shield", "剪辑与审核"],
  ["projects", "folder", "全部项目"],
  ["help", "book", "使用与接手"],
];
let projects = [],
  p = null,
  view = "overview",
  selectedShot = null,
  flowTab = "brief",
  dirty = false,
  busy = false,
  toastTimer,
  savingForm = null,
  reqSeq = 0,
  showArchivedProjects = false,
  showArchivedCandidates = false,
  compareIds = [],
  modelLibrary = [],
  modelDefaults = {},
  showArchivedModels = false,
  modelPresets = { cloud: [], local: [] },
  runtimeStatus = null,
  jobPollTimer = null,
  lastJobSignature = "",
  taskFilter = { shot: "", kind: "", status: "" },
  hideCancelledTasks = false,
  modelFilter = { access: "", capability: "", query: "" },
  lightboxAssetId = null;
function toast(msg, error = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.title = "点击关闭提示";
  el.className = "show" + (error ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = ""), error ? 8000 : 4500);
}
async function api(url, body) {
  const res = await fetch(
    url,
    body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {},
  );
  const data = await res.json();
  if (!res.ok) throw Error(data.error || "请求失败");
  return data;
}
async function refreshList(includeArchived = showArchivedProjects) {
  projects = await api("/api/projects" + (includeArchived ? "?archived=1" : ""));
}
async function openProject(id) {
  if (busy) {
    toast("正在保存或导入素材，请稍候再切换项目", true);
    return;
  }
  if (!canLeave()) return;
  const token = ++reqSeq;
  try {
    const data = await api("/api/projects/" + id);
    if (token !== reqSeq || data.id !== id) return;
    p = data;
    selectedShot = p.shots[0]?.id || null;
    taskFilter = { shot: "", kind: "", status: "" };
    localStorage.setItem("frameflow.project", id);
    dirty = false;
    view = "overview";
    render();
    if (!jobPollTimer) jobPollTimer = setInterval(refreshJobsView, 2500);
  } catch (e) {
    if (token === reqSeq) toast(e.message, true);
  }
}
function canLeave() {
  return (
    !dirty ||
    window.confirm("当前表单尚未保存，离开将丢弃未保存的编辑。是否继续？")
  );
}
function go(v) {
  if (!canLeave()) return;
  dirty = false;
  view = v;
  if (v !== "review") stopAnimatic();
  render();
  window.scrollTo(0, 0);
}
function currentShot() {
  return p.shots.find((s) => s.id === selectedShot) || p.shots[0];
}
function activeShots() {
  return p.shots.filter((s) => !s.archived);
}
function slotAsset(shot, slot = "keyframe") {
  const id = shot.slots?.[slot];
  return shot.candidates.find((a) => a.id === id);
}
function assetFor(shot) {
  if (!shot) return null;
  return slotAsset(shot, "clip") || slotAsset(shot, "keyframe") ||
    shot.candidates.find((a) => a.id === shot.selected);
}
function media(a, controls = false) {
  if (a.mime.startsWith("image/"))
    return `<img src="/media/${esc(a.file)}" alt="${esc(a.name)}" loading="lazy">`;
  if (a.mime.startsWith("video/"))
    return `<video src="/media/${esc(a.file)}" ${controls ? "controls" : "muted"} preload="metadata" playsinline></video>`;
  return `<audio src="/media/${esc(a.file)}" controls preload="metadata"></audio>`;
}
function empty(title, body, button = "") {
  return `<div class="empty">${icon("layers")}<strong>${title}</strong>${body}${button}</div>`;
}
function button(label, action, cls = "", attrs = "") {
  return `<button class="${cls}" data-action="${action}" ${attrs}>${label}</button>`;
}
function head(title, subtitle, actions = "", eyebrow = "PRODUCTION WORKSPACE") {
  return `<div class="page-head"><div><div class="eyebrow">${eyebrow}</div><h1>${title}</h1><p class="subtitle">${subtitle}</p></div><div class="actions">${actions}</div></div>`;
}
function notice(text) {
  return `<div class="hint-box">${icon("info")}<span>${text}</span></div>`;
}
function approvedCount() {
  return stageKeys.filter((k) => p.approvals[k]).length;
}
function money(n) {
  return Number(n).toFixed(2);
}
const jobCents = (j) =>
  Number.isInteger(j.estimated_cost_cents)
    ? j.estimated_cost_cents
    : Math.round(Number(j.estimated_cost || 0) * 100);
function persistNav() {
  try {
    localStorage.setItem(
      "frameflow.nav",
      JSON.stringify({ project: p.id, view, shot: selectedShot, tab: flowTab }),
    );
  } catch (e) {}
}
function frame(s, i = 0) {
  const a = assetFor(s);
  return `<div class="frame v${i % 3}">${a ? media(a) : `<span class="scene-icon">${icon("coffee")}</span>`}<span class="tag">${a ? "已采用素材" : "分镜占位 · 无素材"}</span><span class="duration">${s.duration}s</span></div>`;
}
function render() {
  if (!p) return;
  const waiting = p.jobs.filter((j) => ["waiting_external", "queued", "submitting", "running", "unknown_submit"].includes(j.status)).length;
  const label = navs.find((n) => n[0] === view)?.[2] || "";
  const switchList = projects.some((x) => x.id === p.id) ? projects : [{ id: p.id, name: p.name, archived_at: p.archived_at }, ...projects];
  $("#app").innerHTML =
    `<div class="shell"><aside class="sidebar"><a href="#" class="brand" data-action="nav" data-view="overview"><span class="brandmark">${icon("flow")}</span><span>FrameFlow<small>LOCAL VIDEO STUDIO</small></span></a><div class="side-label">Workspace / 工作空间</div><nav class="nav">${navs.map(([id, ic, title]) => `<button data-action="nav" data-view="${id}" class="${view === id ? "active" : ""}">${icon(ic)}${title}${id === "tasks" ? `<span class="count" data-job-count ${waiting ? "" : "hidden"}>${waiting}</span>` : ""}</button>`).join("")}</nav><div class="side-label">Current project</div><div class="side-project"><strong>${esc(p.name)}</strong><span>${p.brief.ratio} &nbsp; / &nbsp; ${p.brief.duration}s &nbsp; / &nbsp; ${activeShots().length} 个镜头</span></div><div class="side-bottom"><span class="localdot"></span>本地服务已连接<br>项目与素材保存在你的电脑<div class="version"><span>独立运行 · v0.3.3</span><span>LOCAL</span></div></div></aside><main class="main"><header class="topbar"><div class="breadcrumb"><span>工作空间</span><span>/</span><select class="project-switcher" data-action="quick-switch-project" aria-label="快速切换项目">${switchList.map((x) => `<option value="${x.id}" ${x.id === p.id ? "selected" : ""}>${esc(x.name)}${x.archived_at ? "（已归档）" : ""}</option>`).join("")}</select><span>/</span><span>${label}</span></div><div class="top-actions"><span class="save">${dirty ? "有未保存的修改 · Cmd+S 保存" : "已保存至本机"} · ${p.updated_at.slice(11, 16)}</span>${button(icon("plus") + "新建项目", "new-project", "small ghost")}<span class="avatar">本机</span></div></header><div class="page" id="page">${pageContent()}<div class="footer-note"><span>FrameFlow · 本地优先，逐个镜头完成你的故事</span><span>${p.roles.some((r) => r.mode === "api") ? "API 队列 / 外部手动双模" : "外部手动执行 / API 岗位可配置"}</span></div></div></main></div>`;
  persistNav();
}
async function refreshJobsView() {
  if (!p || busy || dirty || document.hidden || $("#modal")?.open) return;
  const active = document.activeElement;
  if (active && (active.matches("input,textarea,select") || active.isContentEditable)) return;
  if (!p.jobs.some((job) => ["queued", "submitting", "running"].includes(job.status))) return;
  const pid = p.id;
  try {
    const prevAssets = p.jobs.filter((job) => job.asset_id).map((job) => job.asset_id).join(",");
    const data = await api(`/api/projects/${pid}`);
    if (p.id !== pid || busy || dirty || $("#modal")?.open) return;
    const signature = JSON.stringify(data.jobs.map((job) => [job.id, job.status, job.asset_id, job.cost_status, job.actual_cost_cents, job.error]));
    if (signature === lastJobSignature) return;
    lastJobSignature = signature;
    p = data;
    const nextAssets = p.jobs.filter((job) => job.asset_id).map((job) => job.asset_id).join(",");
    if (nextAssets !== prevAssets && ["candidates", "shots", "overview"].includes(view)) {
      render();
      return;
    }
    const waiting = p.jobs.filter((job) => ["waiting_external", "queued", "submitting", "running", "unknown_submit"].includes(job.status)).length;
    const count = $("[data-job-count]");
    if (count) {
      count.textContent = waiting;
      count.hidden = !waiting;
    }
    for (const job of p.jobs) {
      const row = document.querySelector(`[data-job-row="${job.id}"]`);
      if (row) row.outerHTML = taskRow(job);
    }
    const total = $("[data-job-total]");
    if (total && !(hideCancelledTasks || taskFilter.shot || taskFilter.kind || taskFilter.status)) {
      total.textContent = `${p.jobs.length} 个候选任务`;
    }
    for (const key of ["confirmed", "unknown", "estimated"]) {
      const value = document.querySelector(`[data-cost-value="${key}"]`);
      if (value) value.textContent = `¥${money((p.cost_summary?.[key] || 0) / 100)}`;
    }
  } catch (error) {
    // Polling failures must not interrupt an editing session.
  }
}
function pageContent() {
  return {
    overview,
    workflow,
    shots,
    candidates,
    models,
    tasks,
    review,
    projects: projectsPage,
    help,
  }[view]();
}
function overview() {
  const adopted = activeShots().filter((s) => s.selected).length,
    candidates = activeShots().reduce((a, s) => a + s.candidates.length, 0),
    estimate =
      p.jobs
        .filter((j) => j.status !== "cancelled")
        .reduce((a, j) => a + jobCents(j), 0) / 100,
    next = stageKeys.find((k) => !p.approvals[k]);
  return `${head("制作总览", "从一个想法，到每一个被认真选择的镜头。", button(icon("download") + "导出项目包", "export", "ghost") + button("继续制作 " + icon("arrow"), "continue", "primary"))}<div class="stats">${[
    ["项目进度", approvedCount(), "/ 6", "人工确认的流程节点", "flow"],
    [
      "镜头采用",
      adopted,
      "/ " + activeShots().length,
      "每个镜头保留独立采用关系",
      "film",
    ],
    ["候选素材", candidates, "份", "已导入本机的真实素材", "layers"],
    [
      "预算预估",
      "¥" + money(estimate),
      "",
      "上限 ¥" + money(p.brief.budget) + " · 非实际账单",
      "money",
    ],
  ]
    .map(
      ([l, v, u, h, ic]) =>
        `<div class="stat"><div class="label">${l}${icon(ic)}</div><div class="value">${v}<small>${u}</small></div><div class="hint">${h}</div></div>`,
    )
    .join(
      "",
    )}</div><div class="dashboard-grid"><section><div class="panel"><div class="hero"><span class="pill warm">${p.demo ? "示例项目 · 可直接编辑" : "当前制作项目"}</span><span class="hero-number">PROJECT / 01</span><h2>${esc(p.name)}</h2><p>${esc(p.brief.topic || "先填写任务书，确定这条视频要讲的故事。")}</p><div class="hero-meta"><span>${p.brief.ratio} 画幅</span><span>·</span><span>${p.brief.duration} 秒目标时长</span><span>·</span><span>${esc(p.brief.style || "风格待定")}</span></div><div class="actions">${button((next ? "继续 · " + stageLabels[stageKeys.indexOf(next)] : "查看审核结果") + icon("arrow"), "continue", "primary small")}${button("编辑任务书", "edit-brief", "small ghost")}</div></div><div class="panel-head"><h2>制作流程</h2><small>${approvedCount()} / 6 已确认</small></div><div class="pipeline">${stageKeys.map((k, i) => `<button class="stage-button ${p.approvals[k] ? "done" : k === next ? "current" : ""}" data-action="stage" data-stage="${k}"><span class="stage-dot">${p.approvals[k] ? icon("check") : "0" + (i + 1)}</span><span>${stageLabels[i]}</span><small>${p.approvals[k] ? "已确认" : k === next ? "进行中" : "待开始"}</small></button>`).join("")}</div></div><div class="section-row"><h2 class="section-title">${icon("film")}分镜速览 <span class="pill">${activeShots().length} SHOTS</span></h2>${button("全部分镜 " + icon("arrow"), "nav", "small ghost", 'data-view="shots"')}</div>${
    activeShots().length
      ? `<div class="shot-preview-row">${activeShots()
          .slice(0, 3)
          .map(
            (s, i) =>
              `<article class="shot-mini" data-action="open-shot" data-id="${s.id}" tabindex="0">${frame(s, i)}<div class="shot-info"><h3>${String(i + 1).padStart(2, "0")} &nbsp; ${esc(s.title)}</h3><p><span>${s.candidates.length} 个候选</span><span>${s.selected ? "已采用" : "待生成"}</span></p></div></article>`,
          )
          .join("")}</div>`
      : empty(
          "还没有镜头",
          "先写脚本，再建立分镜。",
          button("前往脚本", "nav", "small", 'data-view="workflow"'),
        )
  }<div class="section-row"><h2 class="section-title">${icon("list")}下一步行动</h2></div>${notice(next ? `当前停在「${stageLabels[stageKeys.indexOf(next)]}」。${next === "brief" ? "确认主题、受众、画幅与预算后，点击“确认任务书”开始推进。" : "进入对应页面完成编辑并人工确认，流程才会推进。"}` : "全部流程已人工确认。可导出项目包，发布前再次核对当前成片版本。")}</section><aside class="dashboard-aside"><div class="panel"><div class="panel-head"><h2>模型岗位</h2>${button(icon("edit"), "nav", "small ghost", 'data-view="models" aria-label="配置模型岗位"')}</div><div class="panel-pad">${p.roles
    .filter((r) => ["writer", "image", "video", "voice"].includes(r.id))
    .map(
      (r) =>
        `<div class="model-mini"><span class="model-icon">${icon({ text: "edit", image: "image", video: "play", audio: "mic" }[r.kind])}</span><div><strong>${esc(r.name)}</strong><small>${esc(r.model || "待指定模型")}</small></div><span class="statusdot">${r.mode === "api" ? "API 自动" : "外部手动"}</span></div>`,
    )
    .join(
      "",
    )}</div></div><div class="panel"><div class="panel-head"><h2>最近活动</h2><small>本机记录</small></div><div class="activity">${
    p.events
      .slice(0, 5)
      .map(
        (e) =>
          `<div class="activity-item"><p>${esc(e.message)}</p><time>${esc(e.time)}</time></div>`,
      )
      .join("") || '<p class="muted">暂无活动</p>'
  }</div></div><div class="panel panel-pad"><div class="eyebrow">YOUR LOCAL STUDIO</div><h2 class="section-title">先把流程跑通</h2><p class="row-note">本版支持外部手动回填、API 自动队列、浏览器连播与本地 FFmpeg 渲染；未配置密钥的岗位仍可手动执行。</p>${button("使用与接手说明 " + icon("arrow"), "nav", "small ghost", 'data-view="help"')}</div></aside></div>`;
}
function workflow() {
  const b = p.brief;
  return `${head("脚本与流程", "先把内容讲清楚，再把任务交给不同模型。", button(icon("download") + "导出任务包", "tasks-export", "ghost"))}<div class="tabbar">${[
    ["brief", "01 任务书"],
    ["script", "02 脚本定稿"],
    ["status", "流程确认"],
  ]
    .map(([id, t]) =>
      button(t, "flow-tab", flowTab === id ? "active" : "", `data-tab="${id}"`),
    )
    .join(
      "",
    )}</div>${flowTab === "brief" ? `<div class="two-col"><form class="panel panel-pad" data-form="brief"><div class="form-grid">${field("项目名称", "name", p.name, "text", true)}${field("视频主题", "topic", b.topic, "textarea", true)}${field("目标受众", "audience", b.audience)}${field("视觉风格", "style", b.style)}${field("固定视觉锚点 / 角色画风前缀", "style_anchor", b.style_anchor || "", "textarea", true)}<div class="field"><label for="ratio">画幅</label><select name="ratio" id="ratio">${["9:16", "16:9", "1:1"].map((v) => `<option ${v === b.ratio ? "selected" : ""}>${v}</option>`).join("")}</select></div>${field("目标时长（秒）", "duration", b.duration, "number")}${field("生成预算上限（¥，人工预估）", "budget", b.budget, "number", true)}</div><div class="form-actions"><button class="primary" type="submit">${icon("save")}保存任务书</button>${button("确认任务书", "approve", "ghost", 'data-stage="brief"')}</div></form><aside class="panel panel-pad"><h2 class="section-title">让每个岗位拿到同一份任务书</h2><ol class="note-list"><li>主题决定叙事和分镜方向。</li><li>风格用于约束角色、色彩和参考素材。</li><li>预算是预估成本的提交上限；手动岗位不扣费，API 岗位需确认单价并受单日上限约束。</li><li>更新任务书会重置后续人工确认，历史素材保留。</li></ol><div class="subsection">项目参考图（最多 4 张）</div><div class="badge-line">${(p.reference_assets || []).map((a) => `<span class="pill ref-pill">${esc(a.name)}<button type="button" class="ref-remove" data-action="remove-reference" data-id="${a.id}" aria-label="移除参考图 ${esc(a.name)}" title="移除参考图">×</button></span>`).join("") || '<span class="muted">未上传</span>'}</div><div class="form-actions">${button(icon("upload") + "上传参考图", "upload-reference", "small ghost")}</div><p class="row-note">参考图会随图片/视频任务冻结记录 ID 与 SHA256，不覆盖历史任务。</p></aside></div>` : flowTab === "script" ? `<div class="two-col"><form class="panel panel-pad" data-form="script"><div class="field"><label for="script">脚本 / 旁白正文</label><textarea class="script-area" id="script" name="script" placeholder="在外部模型或已配置的文本 API 完成脚本后，可粘贴或自动写入这里。每行可作为一个镜头的旁白。">${esc(p.script)}</textarea><span class="help">按行建立分镜只执行文本拆分，不是 AI 生成；画面描述需要手动补充或用分镜岗位生成。</span></div><div class="form-actions"><button class="primary" type="submit">${icon("save")}保存脚本</button>${button("确认脚本", "approve", "ghost", 'data-stage="script"')}${button("按行建立分镜", "split-script", "ghost", p.shots.length ? "disabled" : "")}${button("按行同步旁白到现有镜头", "sync-script", "ghost", p.shots.length ? "" : "disabled")}</div></form><div class="panel panel-pad"><div class="eyebrow">WRITER → STORYBOARD</div><h2 class="section-title">脚本交接标准</h2><p class="row-note">当前策划模型：${esc(p.roles.find((r) => r.id === "writer").model || "尚未指定")}。可在任务中心为编剧岗位建立文本任务（手动导出或 API 自动执行）。</p><div class="actions script-role-actions">${button("配置 / 接入策划模型", "nav", "small ghost", 'data-view="models"')}</div><div class="schema-card">给编剧的输入：<br>主题、受众、时长、风格<br><br>要求输出：<br><strong>开场 → 叙事推进 → 收尾</strong><br>旁白按镜头分行，不添加无法实现的动作。</div><p class="row-note">确认脚本前，请先确认任务书。已存在分镜时不能再次批量拆分，避免覆盖素材关系。</p></div></div>` : `<div class="panel"><div class="panel-head"><h2>人工确认节点</h2><small>修改上游会重置下游确认</small></div><div class="table-wrap"><table><thead><tr><th>节点</th><th>验收要求</th><th>状态</th><th>操作</th></tr></thead><tbody>${stageKeys.map((k, i) => `<tr><td>0${i + 1} · ${stageLabels[i]}</td><td>${["主题、画幅、预算已保存", "脚本已保存并经人工确认", "每个镜头都有画面描述", "每个镜头均采用画面素材", "已导入外部剪辑成片", "四项检查全部完成"][i]}</td><td><span class="pill ${p.approvals[k] ? "good" : ""}">${p.approvals[k] ? "已确认" : "待确认"}</span></td><td>${button("进入节点", "stage", "small ghost", `data-stage="${k}"`)} ${button("确认", "approve", "small", `data-stage="${k}" ${p.approvals[k] ? "disabled" : ""}`)}</td></tr>`).join("")}</tbody></table></div></div>`}`;
}
function field(label, name, value, type = "text", wide = false) {
  return `<div class="field ${wide ? "wide" : ""}"><label for="${name}">${label}</label>${type === "textarea" ? `<textarea id="${name}" name="${name}">${esc(value)}</textarea>` : `<input id="${name}" name="${name}" type="${type}" value="${esc(value)}" ${type === "number" ? 'min="0" step="any"' : ""}>`}</div>`;
}
function shots() {
  const s = currentShot();
  return `${head("分镜工作台", "以镜头为单位管理画面、旁白、运镜与生成提示词。", button(icon("plus") + "新增镜头", "add-shot", "primary"))}${p.shots.length ? `<div class="shot-layout"><div class="shot-list">${p.shots.map((x, i) => `<button class="${x.id === s.id ? "active" : ""} ${x.archived ? "archived-shot" : ""}" data-action="choose-shot" data-id="${x.id}"><span>${String(i + 1).padStart(2, "0")}</span><div><strong>${esc(x.title)}</strong><small>${x.duration}s · ${x.candidates.length} 候选 <span class="shot-tracks"><em class="${x.slots?.keyframe ? "on" : ""}" title="关键帧">图</em><em class="${x.slots?.clip ? "on" : ""}" title="动态视频">视</em><em class="${x.slots?.voice ? "on" : ""}" title="配音">音</em></span></small></div></button>`).join("")}${button(icon("plus") + "新增镜头", "add-shot", "ghost")}</div><section><form class="panel panel-pad" data-form="shot" data-id="${s.id}"><div class="shot-editor-head"><h2>${esc(s.title)}</h2><div class="actions">${button("上移", "move-shot", "small ghost", `data-id="${s.id}" data-direction="up" ${p.shots[0].id === s.id ? "disabled" : ""}`)}${button("下移", "move-shot", "small ghost", `data-id="${s.id}" data-direction="down" ${p.shots.at(-1).id === s.id ? "disabled" : ""}`)}${button("后插", "insert-shot", "small ghost", `data-id="${s.id}"`)}${button("复制", "duplicate-shot", "small ghost", `data-id="${s.id}"`)}${s.archived ? button("恢复", "restore-shot", "small ghost", `data-id="${s.id}"`) : button("归档", "archive-shot", "small ghost", `data-id="${s.id}"`)}</div></div><div class="form-grid">${field("镜头名称", "title", s.title)}${field("时长（秒）", "duration", s.duration, "number")}${field("画面描述", "visual", s.visual, "textarea", true)}${field("旁白 / 台词", "narration", s.narration, "textarea", true)}${field("运镜方式", "camera", s.camera)}${field("制作备注", "notes", s.notes)}${field("生成提示词（任务建立时冻结）", "prompt", s.prompt, "textarea", true)}</div><div class="form-actions"><button class="primary" type="submit">${icon("save")}保存镜头</button>${button("由画面+风格+运镜重建提示词", "build-prompt", "ghost", `data-id="${s.id}"`)}${button("查看候选", "shot-candidates", "ghost", `data-id="${s.id}"`)}${button("建立批次", "batch", "ghost", `data-id="${s.id}"`)}</div></form>${s.prompt_stale ? notice("画面描述已变化，但生成提示词仍来自旧描述。请重建提示词或确认继续使用。") : ""}${notice("修改镜头不会覆盖旧任务和旧素材，但会重置分镜及后续确认。请人工核对已有采用素材，必要时建立新批次。")}<div class="panel panel-pad"><h2 class="section-title">当前采用画面</h2>${assetFor(s) ? `<div class="final-preview">${media(assetFor(s), true)}</div>` : `<div class="upload-zone">还没有采用素材。导入候选后，在候选素材页面选择一份图片或视频。</div>`}</div></section></div>` : empty("从第一个镜头开始", "可以按脚本行数建立分镜，或手动新增。", button("新增镜头", "add-shot", "primary"))}`;
}
function candidates() {
  const s = currentShot();
  const slotSummaryHtml = s
    ? `<div class="slot-summary">${[["keyframe", "关键帧"], ["clip", "动态视频"], ["voice", "配音"]].map(([slot, label]) => {
        const a = slotAsset(s, slot);
        return a
          ? `<button type="button" class="pill good" data-action="lightbox" data-id="${a.id}">${label}：${esc(a.name)}</button>`
          : `<span class="pill">${label}：未采用</span>`;
      }).join("")}</div>`
    : "";
  return `${head("候选素材", "多种子并排查看、评分和采用，让选择有据可查。", (p.shots.length ? button(icon("upload") + "导入候选", "upload", "ghost", `data-id="${s.id}"`) + button(icon("plus") + "建立生成批次", "batch", "primary", `data-id="${s.id}"`) : "") + button(icon("upload") + "上传 BGM", "upload-bgm", "ghost") + button("清除 BGM", "clear-bgm", "ghost", p.bgm_asset ? "" : "disabled"))}${notice("图片进关键帧槽、视频进视频槽、音频进配音槽；点击素材打开全屏灯箱（支持 ←/→ 切换），可勾选两份做 A/B 同屏对比。支持多选与拖拽导入，未保存评价不会丢失。")}${p.bgm_asset ? `<div class="hint-box">${icon("mic")}<span>当前 BGM：${esc(p.bgm_asset.name)} · ${(p.bgm_asset.bytes / 1024 / 1024).toFixed(2)} MB</span></div>` : ""}${
    p.shots.length
      ? `<div class="filter-row"><label class="field-label" for="candidate-shot">当前镜头</label><select id="candidate-shot" data-action="shot-filter">${p.shots.map((x, i) => `<option value="${x.id}" ${x.id === s.id ? "selected" : ""}>${String(i + 1).padStart(2, "0")} · ${esc(x.title)}（${x.candidates.length} 个候选）</option>`).join("")}</select><span class="pill">${s.selected ? "已选择采用版本" : "等待采用素材"}</span>${button(`${showArchivedCandidates ? "隐藏" : "显示"}已归档候选（${s.candidates.filter((a) => a.archived).length}）`, "toggle-archived-candidates", "small ghost")}${compareIds.length === 2 ? button("A/B 对比", "compare-open", "small primary") : ""}</div>${slotSummaryHtml}<div class="dropzone" data-dropzone="candidate" data-sid="${s.id}">${icon("upload")}<strong>拖拽文件到这里</strong><span>支持一次多选图片、视频或配音；每次最多100MB</span></div>${
          (showArchivedCandidates ? s.candidates : s.candidates.filter((a) => !a.archived)).length
            ? `<div class="candidate-grid">${(showArchivedCandidates ? s.candidates : s.candidates.filter((a) => !a.archived))
                .map((a) => {
                  const job = p.jobs.find((j) => j.id === a.job_id);
                  const slot = a.mime.startsWith("image/") ? "keyframe" : a.mime.startsWith("video/") ? "clip" : "voice";
                  const active = s.slots?.[slot] === a.id;
                  const slotLabel = { keyframe: "关键帧", clip: "视频", voice: "配音" }[slot];
                  return `<article class="candidate ${active ? "selected" : ""} ${a.archived ? "archived" : ""}"><div class="frame candidate-frame" data-action="lightbox" data-id="${a.id}" tabindex="0" role="button" aria-label="全屏查看 ${esc(a.name)}">${media(a, true)}<span class="tag">${active ? "当前" + slotLabel : a.archived ? "已归档" : "候选素材"}</span>${a.stale ? '<span class="tag stale">分镜已改·待核对</span>' : ""}</div><form class="candidate-body" data-form="candidate" data-id="${a.id}" data-shot="${s.id}"><h3 title="${esc(a.name)}">${esc(a.name)}</h3><p>${esc(job?.model || "手动导入")} · ${job?.seed != null ? "seed " + job.seed : "独立采样 / 无种子记录"}<br>${(a.bytes / 1024 / 1024).toFixed(2)} MB · ${(a.sha256 || "").slice(0, 10)}… ${a.duration_sec ? "· " + a.duration_sec + "s" : ""}</p><label class="field-label" for="rating-${a.id}">人工评分</label><select name="rating" id="rating-${a.id}">${[0, 1, 2, 3, 4, 5].map((n) => `<option value="${n}" ${a.rating === n ? "selected" : ""}>${n === 0 ? "尚未评分" : n + " / 5 分"}</option>`).join("")}</select><textarea name="notes" aria-label="候选评价" placeholder="动作、角色、构图、淘汰原因…">${esc(a.notes)}</textarea><div class="actions"><button class="small" type="submit">保存评价</button>${button(active ? "取消" + slotLabel : "设为" + slotLabel, active ? "clear-slot" : "select", "small " + (active ? "ghost" : "primary"), `data-shot="${s.id}" data-id="${a.id}" data-slot="${slot}"`)}${button(compareIds.includes(a.id) ? "移出A/B" : "加入A/B", "compare-toggle", "small ghost", `data-id="${a.id}"`)}${a.archived ? button("恢复", "restore-candidate", "small ghost", `data-id="${a.id}"`) : button("归档", "archive-candidate", "small ghost", `data-id="${a.id}"`)}</div></form></article>`;
                })
                .join("")}</div>`
            : empty(
                "等待这个镜头的第一份候选",
                "先导出任务给外部模型执行，再把图片、视频或配音导入回来。",
                button(
                  icon("upload") + "导入候选",
                  "upload",
                  "primary",
                  `data-id="${s.id}"`,
                ),
              )
        }`
      : empty(
          "先建立分镜",
          "候选素材必须关联具体镜头。",
          button("前往分镜", "nav", "primary", 'data-view="shots"'),
        )
  }`;
}
const modelKinds = { text: "文本", image: "图片", video: "视频", audio: "配音", review: "预检" };
const protocolNames = {
  openai_compat: "OpenAI 兼容",
  cloud_media: "异步媒体 / 视频",
  macos_say: "macOS 系统语音",
};
const protocolCapabilities = {
  openai_compat: ["text", "image", "audio", "review"],
  cloud_media: ["image", "video", "audio"],
  macos_say: ["audio"],
};
async function refreshModels() {
  const data = await api("/api/models" + (showArchivedModels ? "?archived=1" : ""));
  modelLibrary = data.models || [];
  modelDefaults = data.defaults || {};
}
async function refreshModelExtras() {
  const [presetsRes, runtimeRes] = await Promise.all([
    api("/api/models/presets").catch(() => null),
    api("/api/system/runtime").catch(() => null),
  ]);
  if (presetsRes) modelPresets = presetsRes;
  if (runtimeRes) runtimeStatus = runtimeRes;
}
function modelCredBadge(m) {
  if (m.protocol === "macos_say" || (m.access === "local" && m.auth_mode === "none")) return "无需 Key";
  if (m.key_ready) return "凭据就绪";
  return m.auth_mode === "env" ? `缺环境变量 ${esc(m.env_var || "")}` : "缺凭据";
}
function runtimeBar() {
  const rt = runtimeStatus;
  const ollama = rt?.ollama;
  const say = rt?.macos_say;
  const ff = rt?.ffmpeg;
  const lim = rt?.limits;
  return `<div class="runtime-bar">
    <span class="pill ${ollama?.running ? "good" : ""}">${ollama?.running ? `Ollama 在线 · ${ollama.models.length} 模型` : ollama?.installed ? "Ollama 已装（未运行）" : "未检出 Ollama"}</span>
    <span class="pill ${say?.ready ? "good" : ""}">${say?.ready ? `macOS 语音就绪 · ${say.voices.length} 音色` : "macOS 语音不可用"}</span>
    <span class="pill ${ff?.ready ? "good" : "warm"}">${ff?.ready ? "FFmpeg 已就绪" : "FFmpeg 未配置"}</span>
    <span class="pill">${lim?.daily_budget_cents ? `单日预算 ¥${money(lim.daily_budget_cents / 100)}` : "未设单日预算上限"}</span>
  </div>`;
}
function defaultRolesBar() {
  const activeModels = modelLibrary.filter((m) => !m.archived_at && m.enabled);
  return `<div class="panel panel-pad default-roles-panel"><div class="panel-head"><h2>新建项目默认模型（6 岗位）</h2><small>选“无默认”可随时清除，清除后即可归档模型</small></div><div class="default-roles-grid">${p.roles.map((r) => {
    const compat = activeModels.filter((m) => m.capabilities.includes(r.kind));
    return `<div class="field"><label for="default-role-${r.id}">${esc(r.name)}</label><select id="default-role-${r.id}" data-action="role-default" data-role="${r.id}"><option value="">无默认（不自动绑定）</option>${compat.map((m) => `<option value="${m.id}" ${modelDefaults[r.id] === m.id ? "selected" : ""}>${esc(m.name)} · ${esc(m.model)}</option>`).join("")}</select></div>`;
  }).join("")}</div></div>`;
}
function filteredModels() {
  const q = (modelFilter.query || "").trim().toLowerCase();
  return modelLibrary.filter((m) =>
    (!modelFilter.access || m.access === modelFilter.access) &&
    (!modelFilter.capability || (m.capabilities || []).includes(modelFilter.capability)) &&
    (!q || [m.name, m.provider_name, m.model, m.endpoint, m.category].some((v) => String(v || "").toLowerCase().includes(q)))
  );
}
function modelCardsHtml() {
  const list = filteredModels();
  if (!modelLibrary.length) {
    return empty("还没有接入任何模型", "点击“添加云端 API”、“添加本地模型（含 Bionic / Ollama / LM Studio）”或“扫描本机模型”，30 秒完成接通。", button("添加云端 API", "add-model-cloud", "primary") + button("添加本地 / Bionic", "add-model-local", "small") + button("扫描本机模型", "scan-local", "small ghost"));
  }
  if (!list.length) {
    return `<div class="panel panel-pad"><p class="muted">当前筛选条件下没有匹配的模型。</p></div>`;
  }
  return `<div class="role-grid">${list.map(modelCard).join("")}</div>`;
}
function updateModelCardsDOM() {
  const wrap = $("#model-cards-wrap");
  if (wrap) wrap.innerHTML = modelCardsHtml();
  const count = $("#model-visible-count");
  if (count) {
    const visible = filteredModels().length;
    count.textContent = visible === modelLibrary.length ? `${modelLibrary.length}` : `${visible} / ${modelLibrary.length}`;
  }
}
function modelCard(m) {
  const stateClass = m.connection_status === "connected" ? "good" : m.connection_status === "failed" ? "warm" : "";
  const defaultRoleNames = p.roles.filter((r) => modelDefaults[r.id] === m.id).map((r) => r.name);
  return `<article class="role-card model-card"><header><h2>${esc(m.name)}</h2><span class="pill">${m.access === "local" ? "本地" : "云端 API"}</span></header><p class="model-provider">${esc(m.provider_name)} · ${esc(m.model)} · ${esc(protocolNames[m.protocol] || m.protocol)}</p><div class="badge-line"><span class="pill ${stateClass}">${esc(m.connection_label)}</span><span class="pill ${m.key_ready ? "" : "warm"}">${modelCredBadge(m)}</span>${m.archived_at ? '<span class="pill warm">已归档</span>' : ""}</div>${defaultRoleNames.length ? `<div class="badge-line">${defaultRoleNames.map((n) => `<span class="pill blue">默认：${esc(n)}</span>`).join("")}</div>` : ""}<p class="model-endpoint" title="${esc(m.endpoint || "本机系统命令")}">${esc(m.endpoint || "本机系统命令（免地址）")}</p><div class="badge-line">${m.capabilities.map((k) => `<span class="pill">${modelKinds[k] || k}</span>`).join("")}</div>${m.last_error ? `<p class="model-error">${esc(m.last_error)}</p>` : ""}<div class="form-actions">${m.archived_at ? button("恢复模型", "restore-model", "small primary", `data-id="${m.id}"`) : button("测试连接", "test-model", "small ghost", `data-id="${m.id}"`) + button("编辑", "edit-model", "small", `data-id="${m.id}"`) + button("同平台添新", "clone-model", "small ghost", `data-id="${m.id}"`) + button("删除", "archive-model", "small ghost", `data-id="${m.id}"`)}</div></article>`;
}
function models() {
  const filterActive = !!(modelFilter.access || modelFilter.capability || modelFilter.query);
  const visibleCount = filteredModels().length;
  const countText = visibleCount === modelLibrary.length ? `${modelLibrary.length}` : `${visibleCount} / ${modelLibrary.length}`;
  return `${head("模型岗位", "自助添加云端 API 与本地模型（含 Bionic / Ollama / LM Studio），自动拉取模型列表并绑定到 6 个岗位。", button(icon("plus") + "添加云端 API", "add-model-cloud", "primary") + button(icon("plus") + "添加本地 / Bionic", "add-model-local", "small") + button("扫描本机模型", "scan-local", "small ghost") + button("预算与 FFmpeg", "edit-limits", "small ghost") + button("保存为全局默认岗位", "save-default-roles", "small ghost"))}${notice("全局模型库一次配置、多项目共用。云端与本地（如 Bionic / Open WebUI）API Key 均直写 macOS 系统钥匙串，绝不回传页面或落盘；免密本地服务留空 Key 即可运行。")}${runtimeBar()}${modelLibrary.length ? defaultRolesBar() : ""}<div class="section-row"><h2 class="section-title">${icon("cpu")}已接入模型 <span class="pill" id="model-visible-count">${countText}</span></h2>${button(showArchivedModels ? "隐藏已归档" : "显示已归档", "toggle-models", "small ghost")}</div>${modelLibrary.length ? `<div class="model-filters"><select data-model-filter="access" aria-label="按来源筛选"><option value="">全部来源</option><option value="remote" ${modelFilter.access === "remote" ? "selected" : ""}>云端 API</option><option value="local" ${modelFilter.access === "local" ? "selected" : ""}>本地模型</option></select><select data-model-filter="capability" aria-label="按能力筛选"><option value="">全部能力</option>${Object.entries(modelKinds).map(([k, label]) => `<option value="${k}" ${modelFilter.capability === k ? "selected" : ""}>${label}</option>`).join("")}</select><input type="search" id="model-search" data-model-filter="query" value="${esc(modelFilter.query)}" placeholder="搜索名称 / 平台 / 模型 ID / 地址…" aria-label="搜索已接入模型">${filterActive ? button("重置筛选", "reset-model-filter", "small ghost") : ""}</div>` : ""}<div id="model-cards-wrap">${modelCardsHtml()}</div><div class="section-row"><h2 class="section-title">当前项目岗位分配</h2><div class="actions">${button(icon("save") + "一键保存全部 6 岗位", "save-all-roles", "small primary")}${button("保存并设为全局默认", "save-default-roles", "small ghost")}</div></div><div class="role-grid">${p.roles.map((r) => {
    const bound = r.model_id ? modelLibrary.find((m) => m.id === r.model_id && !m.archived_at) : null;
    const compat = modelLibrary.filter((m) => !m.archived_at && m.enabled && m.capabilities.includes(r.kind));
    return `<form class="role-card" data-form="role" data-id="${r.id}"><header><h2>${esc(r.name)}</h2><span class="pill">${r.kind.toUpperCase()}</span></header><div class="field"><label for="role-model-select-${r.id}">选择已接入模型</label><select name="model_id" id="role-model-select-${r.id}"><option value="">外部手动 / 旧 config 配置</option>${compat.map((m) => `<option value="${m.id}" ${r.model_id === m.id ? "selected" : ""}>${esc(m.name)} · ${esc(m.model)}</option>`).join("")}</select></div>${bound ? `<div class="badge-line"><span class="pill ${bound.connection_status === "connected" ? "good" : ""}">${esc(bound.connection_label)}</span><span class="pill">${modelCredBadge(bound)}</span></div>` : ""}<details class="legacy-fields"${r.model_id ? "" : " open"}><summary>旧手动 / config.local.json 兼容字段</summary>${field("旧供应商 / 执行工具", "provider-" + r.id, r.provider)}${field("旧模型名称或模型 ID", "model-" + r.id, r.model)}</details>${field("岗位职责 / 输入输出约定", "notes-" + r.id, r.notes, "textarea")}<div class="field"><label for="mode-${r.id}">执行模式</label><select name="mode-${r.id}" id="mode-${r.id}"><option value="manual" ${r.mode !== "api" ? "selected" : ""}>外部手动执行</option><option value="api" ${r.mode === "api" ? "selected" : ""}>API 自动执行</option></select></div><label class="check"><input type="checkbox" name="seed" ${r.seed ? "checked" : ""}>该模型支持请求种子（需自行核实）</label><div class="form-actions"><button type="submit" class="small">${icon("save")}保存岗位</button>${button("+ 接入此岗位模型", "add-model-for-role", "small ghost", `data-role="${r.id}" data-kind="${r.kind}"`)}${r.model_id ? button("测试连接", "test-model", "small ghost", `data-id="${r.model_id}"`) : r.mode === "api" ? button("测试旧供应商", "test-provider", "small ghost", `data-id="${r.id}"`) : ""}</div></form>`;
  }).join("")}</div>`;
}
function presetButtonsHtml(access) {
  const list = access === "local" ? modelPresets.local || [] : modelPresets.cloud || [];
  return list.map((preset) => button(esc(preset.name), "apply-preset", "small ghost", `data-preset-id="${esc(preset.id)}" data-preset-access="${access}"`)).join("");
}
function protocolOptionsHtml(access, selected) {
  const opts = access === "local"
    ? [["openai_compat", "OpenAI 兼容（Bionic / Ollama / LM Studio / vLLM）"], ["macos_say", "macOS 系统内置语音（免地址免 Key）"], ["cloud_media", "本地异步媒体网关（生图 / 视频 / 语音）"]]
    : [["openai_compat", "OpenAI 兼容 HTTPS（文本 / 生图 / 语音 / 预检）"], ["cloud_media", "异步云端媒体 API（动态镜头 / 生图 / 语音）"]];
  return opts.map(([id, label]) => `<option value="${id}" ${selected === id ? "selected" : ""}>${label}</option>`).join("");
}
function syncModelFormUI() {
  const form = $('form[data-form="model"]');
  if (!form) return;
  const access = $("#model-access")?.value || "remote";
  const protocol = $("#model-protocol")?.value || "openai_compat";
  const isLocal = access === "local";
  const isSay = protocol === "macos_say";
  const isMedia = protocol === "cloud_media";
  form.querySelectorAll('[data-action="switch-model-access"]').forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.access === access);
  });
  const presetsEl = $("#preset-buttons");
  if (presetsEl) presetsEl.innerHTML = presetButtonsHtml(access);
  const endpointField = $("#model-endpoint-field");
  if (endpointField) endpointField.style.display = isSay ? "none" : "";
  const mediaFields = $("#cloud-media-fields");
  if (mediaFields) mediaFields.style.display = isMedia ? "" : "none";
  const keyField = $("#model-key-field");
  if (keyField) keyField.style.display = isSay ? "none" : "";
  const keyLabel = $("#model-key-label");
  if (keyLabel) {
    keyLabel.textContent = isLocal
      ? "API Key（可选 · 如 Bionic / Open WebUI / vLLM 开启鉴权则填写，直存钥匙串；免密留空）"
      : "API Key（必填 · 直存 macOS 钥匙串，不落盘）";
  }
  const keyInput = $("#model-key");
  if (keyInput && !form.dataset.id && !form.dataset.cloneFrom) {
    keyInput.placeholder = isLocal
      ? "本地服务若需鉴权（如 Bionic）可填 Key；免密服务留空"
      : "输入 API Key（支持探测后保存）";
  }
  const keyRefWrap = $("#model-key-ref-wrap");
  if (keyRefWrap) keyRefWrap.style.display = isSay ? "none" : "";
  const discoverBtn = form.querySelector('[data-action="discover-models"]');
  if (discoverBtn) discoverBtn.textContent = isSay ? "扫描系统音色" : isMedia ? "连通预检" : "拉取可用模型";
  const allowed = protocolCapabilities[protocol] || ["text"];
  form.querySelectorAll('[name="capabilities"]').forEach((box) => {
    const ok = allowed.includes(box.value);
    box.disabled = !ok;
    if (!ok) box.checked = false;
  });
  if (!form.querySelectorAll('[name="capabilities"]:checked').length) {
    allowed.forEach((cap) => {
      const box = form.querySelector(`[name="capabilities"][value="${cap}"]`);
      if (box) box.checked = true;
    });
  }
  const bindSel = $("#model-bind-role");
  if (bindSel && p) {
    const checkedCaps = Array.from(form.querySelectorAll('[name="capabilities"]:checked')).map((x) => x.value);
    const prev = bindSel.value || form.dataset.defaultBindRole || "";
    const matchingRoles = p.roles.filter((r) => checkedCaps.includes(r.kind));
    bindSel.innerHTML = `<option value="">仅加入模型库，稍后手动绑定</option>` +
      matchingRoles.map((r) => `<option value="${r.id}" ${prev === r.id ? "selected" : ""}>立即绑定到「${esc(r.name)}」</option>`).join("");
    form.dataset.defaultBindRole = "";
  }
}
function modelModal(id = null, initialAccess = "remote", opts = {}) {
  const m = id ? modelLibrary.find((item) => item.id === id) : null;
  const src = !m && opts.cloneFromId ? modelLibrary.find((item) => item.id === opts.cloneFromId) : null;
  const base = m || src;
  const access = base ? base.access : initialAccess;
  const defaultProto = opts.presetKind === "video" ? "cloud_media" : "openai_compat";
  const protocol = base ? base.protocol : defaultProto;
  const initCaps = base?.capabilities
    || (opts.presetKind ? [opts.presetKind] : protocolCapabilities[protocol] || ["text", "image", "audio", "review"]);
  const title = m ? "编辑模型" : src ? `同平台添新模型（复用 ${src.provider_name}）` : "自助接入模型";
  showModal(`<form data-form="model" data-id="${m ? m.id : ""}" data-clone-from="${src ? src.id : ""}" data-default-bind-role="${esc(opts.bindRoleId || "")}"><h2>${esc(title)}</h2><div class="tab-switch"><input type="hidden" name="access" id="model-access" value="${access}">${button("云端 API", "switch-model-access", access === "remote" ? "active" : "", 'data-access="remote"')}${button("本地模型 / Bionic / 系统语音", "switch-model-access", access === "local" ? "active" : "", 'data-access="local"')}</div><p class="row-note">云端 API 需 HTTPS；本地模型支持 Bionic / Ollama / LM Studio / 局域网私有地址（支持免密或可选 API Key）及本机 macOS 语音，所有密钥直存系统钥匙串。</p>${src ? `<div class="hint-box">${icon("info")}<span>已预填「${esc(src.name)}」的地址与协议；保持同一服务主机时，留空 API Key 即可安全复用其后台凭据，点“拉取可用模型”即可选择新模型 ID。</span></div>` : ""}<div class="field"><label>常用预设模板（点击一键填表）</label><div id="preset-buttons" class="preset-bar">${presetButtonsHtml(access)}</div></div><div class="field"><label for="model-protocol">接口协议</label><select name="protocol" id="model-protocol">${protocolOptionsHtml(access, protocol)}</select></div><div class="form-grid">${field("模型显示名称", "name", m ? m.name : "")}${field("供应商 / 本地平台", "provider_name", base?.provider_name || "")}<div id="model-endpoint-field" class="field wide">${field("服务地址（OpenAI 填至 /v1；媒体填提交地址）", "endpoint", base?.endpoint || "")}</div>${field("模型 ID / 音色名", "model", m ? m.model : "")}${field("分类标签", "category", base?.category || "通用")}</div><div class="discover-box"><div class="actions">${button("拉取可用模型", "discover-models", "small ghost", `data-id="${m ? m.id : ""}"`)}<span id="discover-status" class="muted">填好地址（若服务需鉴权先填 Key）后可自动获取可用模型点击即填</span></div><div id="discover-chips" class="chip-list"></div></div><div id="cloud-media-fields" class="cloud-media-fields" style="display:none"><div class="form-grid">${field("异步轮询地址（含 {task_id}）", "poll_endpoint", base?.poll_endpoint || "", "text", true)}${field("健康检查地址（可选）", "health_endpoint", base?.health_endpoint || "", "text", true)}${field("任务 ID 路径", "task_id_path", base?.task_id_path || "id")}${field("状态字段路径", "status_path", base?.status_path || "status")}${field("结果 URL 路径", "result_url_path", base?.result_url_path || "url")}${field("参考图字段名", "reference_field", base?.reference_field || "reference_image")}${field('自定义请求头 JSON（可选，如 {"X-DashScope-Async": "enable"}）', "extra_headers", base?.extra_headers && Object.keys(base.extra_headers).length ? JSON.stringify(base.extra_headers, null, 2) : "", "textarea", true)}</div></div><div class="field" id="model-key-field"><label for="model-key" id="model-key-label">API Key（直存 macOS 钥匙串，不落盘）</label><input id="model-key" name="key" type="password" autocomplete="new-password" placeholder="${m?.key_ready || src?.key_ready ? "已配置 / 可复用；留空则沿用原 Key" : "输入 API Key（支持探测后保存）"}"><div class="actions"><label class="check"><input type="checkbox" id="toggle-key">显示新输入的 Key</label>${m?.key_ready && m?.auth_mode === "keychain" ? button("删除钥匙串 Key", "delete-model-key", "small ghost", `data-id="${m.id}"`) : ""}</div></div><details id="model-key-ref-wrap" class="legacy-fields"><summary>高级：手动填写凭据引用（keychain:/env:，可选）</summary><div class="field"><label for="model-key-ref">凭据引用</label><input id="model-key-ref" name="key_ref" value="" placeholder="例如 env:BIONIC_API_KEY 或 env:DEEPSEEK_API_KEY；留空保持原引用"></div></details><fieldset class="model-capabilities"><legend>支持能力（自动匹配可绑定岗位）</legend>${["text", "image", "video", "audio", "review"].map((k) => `<label class="check"><input type="checkbox" name="capabilities" value="${k}" ${initCaps.includes(k) ? "checked" : ""}>${modelKinds[k]}</label>`).join("")}</fieldset>${!m && p ? `<div class="discover-box"><div class="form-grid"><div class="field"><label for="model-bind-role">保存后快捷绑定到当前项目岗位（可选）</label><select name="bind_role_id" id="model-bind-role"></select></div><div class="field field-align-end"><label class="check"><input type="checkbox" name="bind_api_mode" checked>绑定岗位时同步切换为 API 自动执行</label></div></div></div>` : ""}${field("用途与备注", "notes", base?.notes || "", "textarea", true)}<label class="check"><input type="checkbox" name="enabled" ${!m || m.enabled ? "checked" : ""}>启用此模型</label><div class="actions">${button("取消", "close-modal", "ghost")}${button("保存并测试连接", "save-and-test-model", "ghost")}<button class="primary" type="submit">保存模型</button></div></form>`);
  syncModelFormUI();
}
async function scanLocalModal() {
  try {
    runtimeStatus = await api("/api/system/runtime");
  } catch (err) {}
  const ollama = runtimeStatus?.ollama || {};
  const say = runtimeStatus?.macos_say || {};
  const existingModels = new Set(modelLibrary.map((m) => `${m.protocol}:${m.model}:${m.endpoint}`));
  showModal(`<div class="detail-modal"><div class="lightbox-head"><div><h2>扫描本机与局域网模型</h2><p>支持探测 Bionic、LM Studio、Ollama、vLLM 等任意本地 OpenAI 兼容服务及 macOS 系统配音音色。</p></div>${button("关闭", "close-modal", "ghost")}</div><div class="discover-box"><h3>探测自定义本地服务（Bionic / LM Studio / 任意本地 /v1）</h3><div class="preset-bar scan-presets">${[["Bionic (默认端口)", "Bionic", "http://127.0.0.1/v1"], ["LM Studio (1234)", "LM Studio", "http://127.0.0.1:1234/v1"], ["Ollama (11434)", "Ollama", "http://127.0.0.1:11434/v1"], ["Open WebUI / 网关 (3000)", "本地网关", "http://127.0.0.1:3000/v1"], ["llama.cpp / vLLM (8080)", "本地推理", "http://127.0.0.1:8080/v1"]].map(([lbl, prov, url]) => button(lbl, "fill-scan-endpoint", "small ghost", `data-provider="${esc(prov)}" data-endpoint="${esc(url)}"`)).join("")}</div><div class="form-grid"><div class="field"><label for="scan-custom-provider">平台名</label><input id="scan-custom-provider" value="Bionic" placeholder="例如 Bionic / LM Studio"></div><div class="field"><label for="scan-custom-endpoint">本地服务地址（至 /v1）</label><input id="scan-custom-endpoint" value="http://127.0.0.1/v1" placeholder="http://127.0.0.1/v1 或 http://127.0.0.1:端口/v1"></div><div class="field wide"><label for="scan-custom-key">本地 API Key（可选，如 Bionic 开启鉴权则填写；仅用于探测并直存钥匙串）</label><input id="scan-custom-key" type="password" autocomplete="new-password" placeholder="免密服务留空即可"></div></div><div class="actions scan-actions">${button("探测并列出模型", "scan-custom-local", "small primary")}<span id="scan-custom-status" class="muted">点击上方快捷地址或填入自定义端口后探测</span></div><div id="scan-custom-chips" class="chip-list"></div></div><h3>本机 Ollama（${ollama.running ? `在线 · ${ollama.models.length} 个` : ollama.installed ? "已安装但未启动，请先运行 ollama serve" : "未检测到"}）</h3><div class="chip-list">${ollama.models?.length ? ollama.models.map((name) => {
    const added = existingModels.has(`openai_compat:${name}:${ollama.endpoint}`);
    return button(esc(name) + (added ? "（已接入）" : " · 一键接入"), "quick-add-local", added ? "small ghost" : "small primary", `data-kind="ollama" data-model="${esc(name)}" data-endpoint="${esc(ollama.endpoint)}" ${added ? "disabled" : ""}`);
  }).join("") : '<span class="muted">暂无可一键接入的 Ollama 模型。若需安装请运行 ollama pull qwen2.5:7b</span>'}</div><h3>macOS 系统语音配音（${say.ready ? `可用 · 前 ${say.voices.length} 个音色` : "不可用"}）</h3><div class="chip-list">${say.voices?.length ? say.voices.slice(0, 12).map((voice) => {
    const added = existingModels.has(`macos_say:${voice}:`);
    return button(esc(voice) + (added ? "（已接入）" : " · 一键接入"), "quick-add-local", added ? "small ghost" : "small", `data-kind="say" data-model="${esc(voice)}" ${added ? "disabled" : ""}`);
  }).join("") : '<span class="muted">未扫到系统音色</span>'}</div></div>`);
}
function limitsModal() {
  const lim = runtimeStatus?.limits || {};
  const ff = runtimeStatus?.ffmpeg || {};
  showModal(`<form data-form="limits"><h2>单日预算与本机 FFmpeg 设置</h2><p>直接写入本机 config.local.json 的 limits 配置，保留已有供应商字段。</p><div class="form-grid">${field("全库单日预算上限（¥，0=不限）", "daily_budget_yuan", lim.daily_budget_cents ? (lim.daily_budget_cents / 100) : 0, "number", true)}${field("FFmpeg 路径（留空走系统 PATH）", "ffmpeg_path", lim.ffmpeg_path || "", "text", true)}${field("FFprobe 路径（留空走系统 PATH）", "ffprobe_path", lim.ffprobe_path || "", "text", true)}</div><p class="row-note">当前探测：${ff.ready ? `已就绪（${esc(ff.ffmpeg_path)}）` : "未检测到可执行 ffmpeg/ffprobe"}</p><label class="check"><input type="checkbox" name="burn_subtitles" ${lim.burn_subtitles !== false ? "checked" : ""}>本地渲染时自动烧录字幕</label><div class="actions">${button("取消", "close-modal", "ghost")}<button class="primary" type="submit">保存设置</button></div></form>`);
}
const statusNames = {
  waiting_external: "待外部执行",
  queued: "排队中",
  submitting: "提交中",
  running: "运行中",
  unknown_submit: "提交未知·需核实",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};
const kindNames = {
  image: "图片",
  video: "视频",
  audio: "配音",
  text: "文本",
  review: "预检",
};
function jobActions(j) {
  const inspect = button("查看参数", "job-detail", "small ghost", `data-id="${j.id}"`) +
    button("复制提示词", "copy-prompt", "small ghost", `data-id="${j.id}"`);
  if (j.asset_id)
    return button("查看素材", "shot-candidates", "small ghost", `data-id="${j.shot_id}"`) + inspect;
  if (j.status === "cancelled") {
    const restore = j.execution === "api" ? "" : button("恢复待执行", "job-status", "small", `data-id="${j.id}" data-status="waiting_external"`);
    return restore + inspect;
  }
  const canRetryApi = j.execution === "api" && j.status === "failed" && j.cost_status === "confirmed" && j.actual_cost_cents === 0;
  const retryBtn = canRetryApi ? button("重试入队", "job-status", "small primary", `data-id="${j.id}" data-status="queued"`) : "";
  const fail = j.execution !== "api"
    ? button(j.status === "failed" ? "重置待执行" : "标记失败", "job-status", "small ghost",
      `data-id="${j.id}" data-status="${j.status === "failed" ? "waiting_external" : "failed"}"`)
    : "";
  const cancel = button("取消", "job-status", "small ghost", `data-id="${j.id}" data-status="cancelled"`);
  if (j.kind === "text" || j.kind === "review") {
    const result = button(j.result_text ? "查看结果" : "回填文本", "text-result", "small primary", `data-id="${j.id}"`);
    return j.status === "completed" ? result + inspect : retryBtn + result + fail + cancel + inspect;
  }
  return retryBtn + button("回填", "upload", "small primary", `data-id="${j.shot_id}" data-job="${j.id}"`) + fail + cancel + inspect;
}
function externalPrompt(job) {
  const params = job.parameters || {};
  return [
    job.prompt || "",
    params.style ? `视觉风格：${params.style}` : "",
    params.style_anchor ? `固定视觉锚点：${params.style_anchor}` : "",
    params.ratio ? `画幅：${params.ratio}` : "",
    params.duration ? `时长：${params.duration}s` : "",
    params.camera ? `运镜：${params.camera}` : "",
    job.reference_asset_id ? `参考素材ID：${job.reference_asset_id}` : "",
  ].filter(Boolean).join("\n");
}
function costState(job) {
  if (job.cost_status === "confirmed" && Number.isInteger(job.actual_cost_cents))
    return { label: `实付 ¥${money(job.actual_cost_cents / 100)}`, cls: "good" };
  if (job.cost_status === "unknown")
    return { label: `未知待核对 ¥${money(jobCents(job) / 100)}`, cls: "warm" };
  return { label: `预估 ¥${money(jobCents(job) / 100)}`, cls: "" };
}
function taskRow(job) {
  const cost = costState(job);
  return `<tr data-job-row="${job.id}"><td>${esc(job.shot_title)}<small>${esc((job.batch_id || "").slice(-8))}</small></td><td>${esc(job.model)}<small>${job.seed == null ? "独立采样" : "seed " + job.seed}</small></td><td>${kindNames[job.kind] || job.kind}</td><td data-job-cost><span class="pill ${cost.cls}">${cost.label}</span></td><td data-job-status><span class="pill ${job.status === "completed" ? "good" : job.status === "waiting_external" ? "warm" : ""}">${statusNames[job.status] || job.status}</span>${job.error ? `<small>${esc(job.error)}</small>` : ""}</td><td data-job-actions><div class="actions">${jobActions(job)}</div></td></tr>`;
}
function jobDetailModal(jobId) {
  const job = p.jobs.find((item) => item.id === jobId);
  if (!job) return;
  showModal(`<div class="detail-modal"><div class="lightbox-head"><div><h2>${esc(job.shot_title)}</h2><p>${kindNames[job.kind] || job.kind} · ${esc(job.model)} · ${statusNames[job.status] || job.status}</p></div>${button("关闭", "close-modal", "ghost")}</div><h3>完整外部执行提示词</h3><pre>${esc(externalPrompt(job))}</pre><h3>冻结参数</h3><pre>${esc(JSON.stringify(job.parameters || {}, null, 2))}</pre>${job.reference_asset_id ? `<p>参考素材：${esc(job.reference_asset_id)}</p>` : ""}<div class="actions">${button("复制完整提示词", "copy-prompt", "primary", `data-id="${job.id}"`)}</div></div>`);
}
function tasks() {
  const summary = p.cost_summary || { confirmed: 0, unknown: 0, estimated: 0 };
  const hasUnknown = p.jobs.some((j) => j.status === "unknown_submit");
  const filtered = [...p.jobs].reverse().filter((j) =>
    (!hideCancelledTasks || j.status !== "cancelled") &&
    (!taskFilter.shot || (j.shot_id || "__project__") === taskFilter.shot) &&
    (!taskFilter.kind || j.kind === taskFilter.kind) &&
    (!taskFilter.status || j.status === taskFilter.status)
  );
  const filterActive = !!(hideCancelledTasks || taskFilter.shot || taskFilter.kind || taskFilter.status);
  const totalLabel = filterActive ? `显示 ${filtered.length} / 共 ${p.jobs.length} 个任务` : `${p.jobs.length} 个候选任务`;
  return `${head("任务中心", "批次固定条件，候选改变种子；失败只补做相关任务。", button(icon("download") + "导出任务 JSON", "tasks-export", "ghost") + button(icon("plus") + "建立批次", "batch", "primary"))}${notice("“待外部执行”未调用模型；“排队中/运行中”只出现在 API 岗位。实付、未知待核对、预估三态独立统计，排队和预估都不等于实际扣费。")}${hasUnknown ? notice("检测到“提交未知·需核实”任务：提交期间网络超时或服务中断，系统绝不自动重发以免重复扣费。请先核对供应商账单后再决定取消或新建补做。") : ""}<div class="stats cost-stats">${[["confirmed", "已确认实付", summary.confirmed, "good"], ["unknown", "未知待核对", summary.unknown, "warm"], ["estimated", "当前预估", summary.estimated, ""]].map(([key, label, cents, cls]) => `<div class="stat" data-cost-card="${key}"><div class="label">${label}</div><div class="value" data-cost-value="${key}">¥${money(cents / 100)}</div><span class="pill ${cls}">${label}</span></div>`).join("")}</div>${
    p.jobs.length
      ? `<div class="task-filters"><select data-task-filter="shot" aria-label="按镜头筛选"><option value="">全部镜头</option><option value="__project__" ${taskFilter.shot === "__project__" ? "selected" : ""}>全片文本任务</option>${p.shots.map((s) => `<option value="${s.id}" ${taskFilter.shot === s.id ? "selected" : ""}>${esc(s.title)}</option>`).join("")}</select><select data-task-filter="kind" aria-label="按类型筛选"><option value="">全部类型</option>${Object.entries(kindNames).map(([k, label]) => `<option value="${k}" ${taskFilter.kind === k ? "selected" : ""}>${label}</option>`).join("")}</select><select data-task-filter="status" aria-label="按状态筛选"><option value="">全部状态</option>${Object.entries(statusNames).map(([k, label]) => `<option value="${k}" ${taskFilter.status === k ? "selected" : ""}>${label}</option>`).join("")}</select><label class="check task-hide-cancelled"><input type="checkbox" data-action="toggle-hide-cancelled" ${hideCancelledTasks ? "checked" : ""}>隐藏已取消</label>${filterActive ? button("重置筛选", "reset-task-filter", "small ghost") : ""}</div><div class="panel"><div class="panel-head"><h2 data-job-total>${totalLabel}</h2><small>任务参数冻结 · 双模执行</small></div>${filtered.length ? `<div class="table-wrap"><table><thead><tr><th>镜头 / 批次</th><th>模型 / 种子</th><th>类型</th><th>费用状态</th><th>状态</th><th>操作</th></tr></thead><tbody>${filtered.map(taskRow).join("")}</tbody></table></div>` : '<div class="panel-pad"><p class="muted">当前筛选条件下没有匹配的任务。</p></div>'}</div>`
      : empty("还没有生成任务", "先配置一个文本、图像、视频、配音或预检岗位，再为镜头建立任务。", button("配置模型岗位", "nav", "primary", 'data-view="models"'))
  }`;
}
function review() {
  let total = 0;
  const reviewReady = !!p.final_asset && !!p.binding_valid;
  return `${head("剪辑与审核", "导出镜头与素材交给剪辑器，或用本机 FFmpeg 一键合成成片后再审核。", button("故事板连播", "play-animatic", "ghost") + button("停止连播", "stop-animatic", "ghost") + button(icon("download") + "导出项目包", "export", "primary"))}<div class="two-col"><section><div class="panel panel-pad"><h2 class="section-title">剪辑清单预览</h2><p class="row-note">按镜头顺序和手工时长排列；配置本机 FFmpeg 后可直接渲染，未安装也可故事板连播或导出剪映轨道。</p><div class="timeline">${activeShots()
    .map((s) => {
      total += s.duration;
      return `<div class="timeline-block ${s.selected ? "" : "missing"}"><strong>${esc(s.title)}</strong><span>${s.duration}s · ${s.selected ? "已采用" : "缺少画面"}</span></div>`;
    })
    .join(
      "",
    )}</div><div class="time-labels"><span>00:00</span><span>合计 ${total.toFixed(1)} 秒 / 目标 ${p.brief.duration} 秒</span></div><div class="actions">${button("下载字幕草稿 SRT", "srt-export", "small ghost")}${button("确认素材采用", "approve", "small", 'data-stage="assets"')}</div></div><div class="panel panel-pad"><div class="shot-editor-head"><h2>故事板连播</h2>${button("按配音校正时长", "align-durations", "small ghost")}</div><div id="animatic-stage" class="final-preview"><span class="muted">点击右上角“故事板连播”审看全片节奏</span></div><p class="row-note">使用各镜头采用的视频/关键帧与配音顺序连播，并压低播放项目 BGM；无 FFmpeg 也可审片。</p></div><div class="panel panel-pad"><div class="shot-editor-head"><h2>成片预览</h2>${button("本地渲染成片", "render-final", "small ghost")}${button(icon("upload") + "导入成片", "upload-final", "small")}</div>${p.final_asset ? `<div class="final-preview">${media(p.final_asset, true)}</div><p class="row-note">${esc(p.final_asset.name)} · ${(p.final_asset.bytes / 1024 / 1024).toFixed(2)} MB · ${esc(p.final_asset.created_at)}<br><span class="pill ${p.binding_valid ? "good" : "warm"}">${p.binding_valid ? "成片已绑定当前镜头顺序、采用素材与时长" : "成片已失效：分镜、采用或时长已变化，请重新导入"}</span></p>` : empty("尚未导入成片", "请在外部剪辑器完成视频，再导入 MP4 或 MOV。")}<div class="actions">${button("确认剪辑交接", "approve", "ghost", 'data-stage="assembly"')}</div></div></section><aside><form class="panel panel-pad" data-form="review"><h2 class="section-title">人工审核清单</h2>${p.final_asset && !p.binding_valid ? notice("当前成片与分镜、采用素材或时长不一致。可保存审核意见，但审核通过前必须重新导入成片。") : ""}<div class="checks">${[
    ["picture", "画面无明显问题，角色与动作符合脚本"],
    ["audio", "配音、音乐和字幕已完整播放检查"],
    ["rights", "素材、字体、音乐及人物使用权已确认"],
    ["spec", "画幅、时长、平台标识与发布规格已核对"],
  ]
    .map(
      ([k, t]) =>
        `<label class="check"><input type="checkbox" name="${k}" ${p.review.checks[k] ? "checked" : ""} ${reviewReady ? "" : "disabled"}>${t}</label>`,
    )
    .join(
      "",
    )}</div><div class="field"><label for="review-notes">审核意见 / 修改记录</label><textarea name="notes" id="review-notes" placeholder="记录具体时间点、问题及修订情况…">${esc(p.review.notes)}</textarea></div><div class="form-actions"><button type="submit" class="primary small">保存审核</button>${button("审核通过", "approve", "small ghost", `data-stage="review" ${reviewReady ? "" : "disabled"}`)}</div></form><div class="review-status"><span class="pill ${p.approvals.review ? "good" : "warm"}">${p.approvals.review ? "人工审核已通过" : "草稿 · 尚未审核通过"}</span><p class="row-note">审核确认时间：${esc(p.approvals.review || "未确认")}<br>发布由你在外部平台手动完成，本版本没有自动发布功能。</p></div><div class="panel panel-pad"><h2 class="section-title">项目包包含</h2><ul class="export-list"><li>任务书、脚本、分镜和时间线 JSON</li><li>模型岗位、任务种子与参数快照</li><li>全部候选、当前成片和采用记录</li><li>基于镜头时长的 SRT 字幕草稿</li><li>人工审核记录与交接提示</li></ul></div></aside></div>`;
}
function projectsPage() {
  return `${head("全部项目", "每条视频拥有独立脚本、岗位配置、候选与确认记录。", button(icon("plus") + "新建项目", "new-project", "primary") + button(showArchivedProjects ? "隐藏已归档项目" : "显示已归档项目", "toggle-archived-projects", "ghost"))}<div class="project-grid">${projects.map((x) => `<article class="project-card ${x.archived_at ? "archived" : ""}" data-action="open-project" data-id="${x.id}" tabindex="0"><div class="badge-line"><span class="pill ${x.demo ? "warm" : ""}">${x.demo ? "示例项目" : "本地项目"}</span><span class="pill">${x.brief.ratio}</span>${x.archived_at ? '<span class="pill warm">已归档</span>' : ""}${x.has_final ? `<span class="pill ${x.binding_valid ? "good" : "warm"}">${x.binding_valid ? "成片已绑定" : "成片待重导"}</span>` : ""}</div><h2>${esc(x.name)}</h2><p>${esc(x.brief.topic || "尚未填写视频主题")}</p><progress class="project-progress" value="${stageKeys.filter((k) => x.approvals[k]).length}" max="6" aria-label="已确认阶段"></progress><footer><span>${x.shot_count} 个镜头 · ${x.job_count || 0} 任务 · ${x.brief.duration}s</span><span>${stageKeys.filter((k) => x.approvals[k]).length}/6 已确认</span></footer><div class="actions">${button(x.archived_at ? "恢复项目" : "归档项目", "project-archive", "small ghost", `data-id="${x.id}" data-rev="${x.rev}" data-archived="${x.archived_at ? "1" : "0"}`)}</div></article>`).join("")}</div>`;
}
async function setProjectArchived(id, rev, archived) {
  try {
    await api(`/api/projects/${id}/${archived ? "restore_project" : "archive_project"}`, { rev });
    await refreshList();
    if (!projects.length && !showArchivedProjects) {
      showArchivedProjects = true;
      await refreshList(true);
    }
    if (p && p.id === id) p = await api(`/api/projects/${id}`);
    render();
    toast(archived ? "项目已恢复" : "项目已归档，可随时恢复");
  } catch (error) {
    toast(error.message, true);
  }
}
function help() {
  return `${head("使用与接手", "使用说明与后续开发约定随代码一起保存，便于交给其他 AI。")}<div class="two-col"><section class="panel panel-pad help-section"><h2>第一次使用</h2><ol><li>新建项目，在任务书填写主题、画幅、时长与预算，保存并确认。</li><li>在外部文本模型生成脚本，粘贴、保存并确认；按行建立分镜。</li><li>逐个补全画面、运镜和提示词，进入流程确认，确认分镜。</li><li>配置模型岗位：在模型岗位页点击“添加云端 API / 添加本地模型 / 扫描本机模型”一键接入。</li><li>建立批次与生成：在任务中心可走 API 自动队列或导出后外部回填。</li><li>回到这里导回真实文件，评分并采用镜头画面、视频与配音。</li><li>确认素材采用，本地 FFmpeg 一键合成成片或导出可读轨道在外部剪辑器精剪。</li><li>导回/确认成片，确认剪辑交接，保存四项人工审核，再确认通过。</li></ol><h2 class="subsection">保存与恢复</h2><p>所有表单点击“保存”后写入本机 SQLite。关闭网页不会丢失已保存数据；未保存修改会提示。重启服务后可继续。示例项目只有脚本和分镜，不含生成结果。</p><p>离开 WorkBuddy 后，在 Finder 双击工作区根目录里的 <code>启动视频工作台.command</code>。保持打开的终端窗口运行，浏览器访问 <code>http://127.0.0.1:8765</code>。停止请在终端按 Ctrl+C。</p><h2 class="subsection">备份</h2><p>停止服务后，把数据库与 <code>media/</code> 备份到主项目 <code>backups/日期-版本/</code>（已 gitignore），或外部磁盘；不要复制整个项目到自身，也不要在“视频流”外层新建备份目录。<code>data/</code> 包含真实素材，不能作为临时文件清理。导出 ZIP 包含可读 <code>adopted/</code> 目录与脱敏工程 JSON，本版暂不支持 ZIP 回导还原。</p></section><aside><div class="panel panel-pad help-section"><h2>随项目提供的文档</h2><div class="schema-card"><strong>README.md</strong> — 项目入口与目录<br><strong>使用说明.md</strong> — 安装、启动、完整操作与排错<br><strong>迭代升级说明.md</strong> — 优先级、迁移和验收约定<br><strong>AI接手说明.md</strong> — 给其他 AI 的当前状态与任务边界<br><strong>待完成与后续执行清单.md</strong> — 缺陷、优先级与验收条件<br><strong>AI台账.md</strong> — 本次文件变更清单</div><p>把整个项目文件夹交给其他 AI，先让它阅读 <code>AI接手说明.md</code>。无需依赖本次对话，也无需安装 WorkBuddy。</p></div><div class="panel panel-pad help-section"><h2>已实现 / 待开发</h2><p>已实现：本地持久化、项目分镜、自助式云端 API 与本地模型中心（OpenAI 兼容 / 异步媒体视频 / macOS 语音）、持久队列、三态费用、素材多轨、灯箱 A/B、拖拽上传、故事板连播、配音校时、可读轨道导出与本地 FFmpeg 渲染。</p><p>外部依赖：云端 API Key 直写系统钥匙串；本地 Ollama 与局域网服务免 Key；FFmpeg 未安装时可在模型页填写静态路径，或使用故事板连播与外部导出。</p><p>密钥不会进入前端、数据库、日志或项目包；统一使用系统钥匙串或后端环境变量。</p></div></aside></div>`;
}
function formKey(f) {
  return [f.dataset.form, f.dataset.id || "", f.dataset.shot || ""].join("|");
}
function captureDrafts() {
  return [...document.querySelectorAll('#page form[data-dirty="true"]')]
    .filter((f) => f !== savingForm)
    .map((f) => ({
      key: formKey(f),
      fields: [...f.elements]
        .filter((x) => x.name)
        .map((x) => ({
          name: x.name,
          value: x.value,
          checked: x.checked,
          type: x.type,
        })),
    }));
}
function restoreDrafts(drafts) {
  for (const draft of drafts) {
    const f = [...document.querySelectorAll("#page form")].find(
      (x) => formKey(x) === draft.key,
    );
    if (!f) continue;
    f.dataset.dirty = "true";
    for (const v of draft.fields) {
      const el = f.elements.namedItem(v.name);
      if (!el) continue;
      if (v.type === "checkbox") el.checked = v.checked;
      else el.value = v.value;
    }
  }
  dirty = !!document.querySelector('#page form[data-dirty="true"]');
  if (dirty && $(".top-actions .save"))
    $(".top-actions .save").textContent = "有未保存的修改";
}
async function mutate(action, body = {}, success = "已保存") {
  if (busy) return false;
  const drafts = captureDrafts();
  const pid = p.id,
    token = ++reqSeq;
  busy = true;
  try {
    const data = await api(`/api/projects/${pid}/${action}`, {
      ...body,
      rev: p.rev,
    });
    if (token !== reqSeq || p.id !== pid || data.id !== pid) return false;
    p = data;
    dirty = false;
    await refreshList();
    render();
    restoreDrafts(drafts);
    if (success) toast(success);
    return true;
  } catch (e) {
    if (token === reqSeq) toast(e.message, true);
    return false;
  } finally {
    busy = false;
    savingForm = null;
  }
}
function showModal(html) {
  const d = $("#modal");
  if (!d.dataset.boundClose) {
    d.dataset.boundClose = "1";
    d.addEventListener("close", () => {
      lightboxAssetId = null;
    });
    d.addEventListener("click", (evt) => {
      if (evt.target === d) d.close();
    });
  }
  d.innerHTML = html;
  if (!d.open) d.showModal();
  d.querySelector("input,select,button")?.focus();
}
function newProjectModal() {
  showModal(
    `<form data-form="new-project"><h2>开始一个新故事</h2><p>创建独立项目；从任务书开始，逐步完成镜头与成片。</p>${field("项目名称", "name", "", "text")}${p ? `<label class="check"><input type="checkbox" name="copy_from" value="${p.id}">复制当前项目的 6 个模型岗位、视觉风格与参考图</label>` : ""}<div class="actions">${button("取消", "close-modal", "ghost")}<button class="primary" type="submit">创建项目 ${icon("arrow")}</button></div></form>`,
  );
}
function batchModal(id) {
  if (!canLeave()) return;
  const shots = activeShots();
  const roles = p.roles.filter((r) => shots.length || r.kind === "text");
  if (!roles.length) {
    toast("请先建立分镜", true);
    return;
  }
  const preferred = id ? "image" : shots.length ? "image" : "writer";
  showModal(
    `<form data-form="batch"><h2>建立执行任务</h2><p>任务参数在此冻结。手动岗位导出后外部执行；API 岗位经付费确认后进入后台队列。</p><div class="field"><label for="batch-role">模型岗位</label><select name="role_id" id="batch-role">${roles.map((r) => `<option value="${r.id}" data-kind="${r.kind}" data-mode="${r.mode || "manual"}" data-configured="${r.model && r.model.trim() ? "1" : "0"}" ${r.id === preferred ? "selected" : ""}>${esc(r.name)} / ${esc(r.model || "未配置")} / ${r.mode === "api" ? "API" : "手动"}</option>`).join("")}</select></div><div id="batch-role-warning" class="hint-box" hidden></div><div class="field" data-batch-scope="shot"><label for="batch-shot">执行镜头</label><select name="shot_id" id="batch-shot">${shots.map((s) => `<option value="${s.id}" ${s.id === (id || selectedShot) ? "selected" : ""}>${esc(s.title)}</option>`).join("")}<option value="all">全部 ${shots.length} 个镜头</option></select></div><div class="form-grid" data-batch-scope="visual">${field("每镜头候选数（1～8）", "count", 2, "number")}${field("起始种子", "seed", 42, "number")}</div><div class="form-grid">${field("每个任务预估费用（¥）", "unit_cost", 0, "number", true)}</div><p class="row-note" data-batch-scope="visual">支持种子的岗位将使用连续种子；不支持的记为独立采样。</p><p class="row-note" data-batch-scope="text">文本任务按全片建立，任务包会带上任务书、脚本、输出格式和验收要求。</p><p class="row-note" data-batch-scope="review">预检任务引用已采用素材，不携带画幅、运镜等生成参数。</p><p class="row-note" data-batch-scope="audio">配音任务按镜头旁白建立，每次 1 条；macOS say 可零成本试音。</p><div id="batch-total-preview" class="hint-box"></div><div id="batch-budget" class="hint-box">正在读取全库单日额度…</div><p class="row-note">预计累计费用不得超过项目预算；API 批次还必须满足全库跨项目单日限额。</p><label class="check" id="batch-paid-confirm"><input type="checkbox" name="confirm_paid" value="1">我确认本次 API 批次的任务数、单价及单日预算，并同意提交</label><div class="actions">${button("取消", "close-modal", "ghost")}<button type="submit" class="primary">建立任务</button></div></form>`,
  );
  updateBatchScope();
  loadBatchBudget();
}
async function loadBatchBudget() {
  const box = $("#batch-budget");
  if (!box) return;
  try {
    const budget = await api("/api/budget");
    box.textContent = `全库今日：已用 ¥${money(budget.used / 100)} · 已确认实付 ¥${money(budget.confirmed / 100)} · 未知 ¥${money(budget.unknown / 100)} · 预估 ¥${money(budget.estimated / 100)}${budget.limit ? ` · 限额 ¥${money(budget.limit / 100)} · 剩余 ¥${money(budget.remaining / 100)}` : " · 未设置单日限额"}`;
  } catch (error) {
    box.textContent = "单日额度读取失败：" + error.message;
  }
}
function updateBatchPreview() {
  const form = $('form[data-form="batch"]');
  const preview = $("#batch-total-preview");
  if (!form || !preview) return;
  const sel = $("#batch-role");
  const kind = sel?.selectedOptions[0]?.dataset.kind || "image";
  const mode = sel?.selectedOptions[0]?.dataset.mode || "manual";
  let shotCount = 1;
  if (kind !== "text") {
    const shotVal = $("#batch-shot")?.value;
    if (shotVal === "all") {
      shotCount = activeShots().filter((s) => kind !== "review" || s.selected).length;
    } else {
      shotCount = shotVal ? 1 : 0;
    }
  }
  const perShot = ["image", "video"].includes(kind) ? Math.max(1, Number(form.elements.count?.value || 1) || 1) : 1;
  const totalJobs = shotCount * perShot;
  const unit = Math.max(0, Number(form.elements.unit_cost?.value || 0) || 0);
  const totalCost = totalJobs * unit;
  preview.textContent = `本次预计：${totalJobs} 个任务 × ¥${money(unit)} = 预计 ¥${money(totalCost)}（${mode === "api" ? "API 自动队列" : "外部手动执行"} · 项目预算上限 ¥${money(p.brief.budget)}）`;
  const paidWrap = $("#batch-paid-confirm");
  if (paidWrap) paidWrap.hidden = mode !== "api";
  const warn = $("#batch-role-warning");
  if (warn) {
    const opt = sel?.selectedOptions[0];
    const configured = opt?.dataset.configured === "1";
    warn.hidden = configured;
    if (!configured && opt) {
      warn.innerHTML = `${icon("info")}<span>当前岗位尚未配置模型，暂无法建立任务。</span>${button("立即接入 / 绑定模型", "open-models-from-modal", "small primary", `data-role="${esc(opt.value)}" data-kind="${esc(kind)}"`)}`;
    }
  }
}
function updateBatchScope() {
  const sel = $("#batch-role");
  if (!sel) return;
  const kind = sel.selectedOptions[0]?.dataset.kind || "image";
  const allowed = {
    shot: ["image", "video", "audio", "review"],
    visual: ["image", "video"],
    audio: ["audio"],
    text: ["text"],
    review: ["review"],
  };
  document.querySelectorAll("[data-batch-scope]").forEach((el) => {
    el.hidden = !(allowed[el.dataset.batchScope] || []).includes(kind);
  });
  updateBatchPreview();
}
function parseExtraHeaders(raw) {
  const text = (raw || "").trim();
  if (!text) return {};
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    throw Error('自定义请求头必须是合法 JSON 对象，例如 {"X-DashScope-Async": "enable"}');
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw Error('自定义请求头必须是 JSON 对象，例如 {"X-DashScope-Async": "enable"}');
  }
  return parsed;
}
function textResultModal(jobId) {
  const job = p.jobs.find((j) => j.id === jobId);
  if (!job) return;
  showModal(
    `<form data-form="text-result" data-id="${job.id}"><h2>${esc(job.shot_title)} · 文本结果</h2><p>粘贴外部模型返回的纯文本或分镜 JSON。应用前必须预览；分镜结果会更新已有镜头并自动追加多余镜头，不删除素材。</p><textarea name="text" class="script-area">${esc(job.result_text || "")}</textarea><div id="text-preview" class="preview-box"></div><div class="actions">${button("取消", "close-modal", "ghost")}${button("预览写入 / 新增", "preview-text", "ghost", `data-id="${job.id}"`)}${job.role_id === "writer" ? button("确认写入脚本", "apply-text", "primary", `data-id="${job.id}" disabled`) : ""}${job.role_id === "storyboard" ? button("确认应用到分镜", "apply-text", "primary", `data-id="${job.id}" disabled`) : ""}<button type="submit">保存结果</button></div></form>`,
  );
}
async function previewTextResult(jobId) {
  const form = document.querySelector(`form[data-form="text-result"][data-id="${jobId}"]`);
  if (!form) return;
  const text = form.elements.text.value;
  try {
    p = await api(`/api/projects/${p.id}/job_text_result`, { rev: p.rev, job_id: jobId, text });
    const preview = await api(`/api/projects/${p.id}/preview_text_result`, { rev: p.rev, job_id: jobId });
    const box = $("#text-preview");
    if (preview.kind === "writer") {
      box.innerHTML = `<strong>将写入脚本：</strong><pre>${esc(preview.script)}</pre>`;
    } else {
      box.innerHTML = `<strong>将更新 ${preview.update_count} 个镜头，新增 ${preview.append_count} 个镜头：</strong><div class="table-wrap"><table><thead><tr><th>序号</th><th>动作</th><th>写入内容</th></tr></thead><tbody>${preview.rows.map((row) => `<tr><td>${row.index}</td><td>${row.action === "append" ? "新增" : "更新"}</td><td><pre>${esc(JSON.stringify(row.after, null, 2))}</pre></td></tr>`).join("")}</tbody></table></div>`;
    }
    box.dataset.ready = "true";
    form.querySelector('[data-action="apply-text"]')?.removeAttribute("disabled");
    toast("预览已生成，请确认后再应用");
  } catch (error) {
    toast(error.message, true);
  }
}
function findCandidate(assetId) {
  for (const shot of p.shots) {
    const asset = shot.candidates.find((item) => item.id === assetId);
    if (asset) return { shot, asset };
  }
  return null;
}
function lightboxModal(assetId) {
  const found = findCandidate(assetId);
  if (!found) return;
  lightboxAssetId = assetId;
  const siblings = found.shot.candidates.filter((a) => !a.archived || a.id === assetId);
  const idx = siblings.findIndex((a) => a.id === assetId);
  const prevId = idx > 0 ? siblings[idx - 1].id : "";
  const nextId = idx >= 0 && idx + 1 < siblings.length ? siblings[idx + 1].id : "";
  const navBtns = siblings.length > 1
    ? button("← 上一个", "lightbox-nav", "small ghost", `data-id="${prevId}" ${prevId ? "" : "disabled"}`) +
      `<span class="pill">${idx + 1} / ${siblings.length}</span>` +
      button("下一个 →", "lightbox-nav", "small ghost", `data-id="${nextId}" ${nextId ? "" : "disabled"}`)
    : "";
  showModal(`<div class="lightbox"><div class="lightbox-head"><div><h2>${esc(found.asset.name)}</h2><p>${esc(found.shot.title)} · ${(found.asset.bytes / 1024 / 1024).toFixed(2)} MB · ${esc((found.asset.sha256 || "").slice(0, 16))}</p></div><div class="actions">${navBtns}${button("关闭", "close-modal", "ghost")}</div></div><div class="lightbox-media">${media(found.asset, true)}</div></div>`);
}
function toggleCompare(assetId) {
  if (compareIds.includes(assetId)) compareIds = compareIds.filter((id) => id !== assetId);
  else {
    if (compareIds.length >= 2) {
      toast("A/B 对比最多选择两份素材", true);
      return;
    }
    compareIds.push(assetId);
  }
  render();
}
function compareModal() {
  if (compareIds.length !== 2) return;
  const items = compareIds.map(findCandidate).filter(Boolean);
  if (items.length !== 2) return;
  showModal(`<div class="compare-modal"><div class="lightbox-head"><div><h2>A / B 同屏对比</h2><p>视频可同步播放、暂停与跳转；图片可并排检查细节。</p></div>${button("关闭", "close-modal", "ghost")}</div><div class="compare-grid">${items.map(({ shot, asset }, index) => `<section><h3>${index === 0 ? "A" : "B"} · ${esc(asset.name)}</h3><p>${esc(shot.title)}</p><div class="compare-media" data-compare-media="${index}">${media(asset, true)}</div></section>`).join("")}</div><div class="actions">${button("同步播放 / 暂停", "compare-sync", "primary")}</div></div>`);
}
function syncComparePlayback() {
  const videos = [...document.querySelectorAll("[data-compare-media] video")];
  if (!videos.length) return;
  if (videos[0].paused) videos.forEach((video) => video.play().catch(() => {}));
  else videos.forEach((video) => video.pause());
}
function uploadFile(sid, jobId, final = false, target = null) {
  const input = document.createElement("input");
  input.type = "file";
  input.multiple = target === "candidate" && !jobId;
  input.accept = final
    ? ".mp4,.mov"
    : target === "reference"
      ? ".png,.jpg,.jpeg,.webp"
      : target === "bgm"
        ? ".mp3,.wav,.m4a"
        : ".png,.jpg,.jpeg,.webp,.mp4,.mov,.mp3,.wav,.m4a";
  input.addEventListener("change", () => uploadFiles([...input.files], sid, jobId, final, target));
  input.click();
}
async function uploadFiles(files, sid, jobId, final = false, target = null) {
  const list = [...files];
  if (!list.length) return;
  if (list.some((file) => file.size > 100 * 1024 * 1024)) {
    toast("素材上限100MB，请先压缩或转码", true);
    return;
  }
  if (busy) {
    toast("正在处理上一项操作，请稍候", true);
    return;
  }
  const drafts = captureDrafts();
  const pid = p.id,
    token = ++reqSeq;
  let imported = false;
  busy = true;
  toast(`正在导入 ${list.length} 个本机素材…`);
  try {
    for (const file of list) {
      const q = new URLSearchParams({
        name: file.name,
        rev: p.rev,
        target: target || (final ? "final" : "candidate"),
      });
      if (sid) q.set("shot_id", sid);
      if (jobId) q.set("job_id", jobId);
      const response = await fetch(`/api/projects/${pid}/upload?${q}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body: file,
      });
      const data = await response.json();
      if (!response.ok) throw Error(data.error || "导入失败");
      if (token !== reqSeq || p.id !== pid || data.id !== pid) {
        toast("项目已切换，素材已保存在原项目，未写入当前界面", true);
        return;
      }
      p = data;
      imported = true;
    }
    await refreshList();
    render();
    restoreDrafts(drafts);
    if (drafts.length) dirty = true;
    toast(`${list.length} 个素材已导入并保存至本机`);
  } catch (error) {
    if (imported && p.id === pid) {
      render();
      restoreDrafts(drafts);
    }
    toast(error.message, true);
  } finally {
    busy = false;
  }
}
async function download(kind) {
  if (!canLeave()) return;
  const names = {
      export: "frameflow-project.zip",
      tasks: "tasks.json",
      subtitles: "subtitles-draft.srt",
    },
    types = {
      export: "application/zip",
      tasks: "application/json",
      subtitles: "text/plain",
    },
    pid = p.id;
  toast("正在生成导出文件…");
  try {
    const r = await fetch(`/api/projects/${pid}/${kind}`);
    const ct = r.headers.get("Content-Type") || "";
    if (!r.ok) {
      let msg = "导出失败，请查看服务终端";
      if (ct.includes("json")) {
        try {
          msg = (await r.json()).error || msg;
        } catch (e) {}
      }
      toast(msg, true);
      return;
    }
    if (!ct.includes(types[kind])) {
      toast("导出内容类型异常，请重试或查看服务终端", true);
      return;
    }
    const blob = await r.blob(),
      url = URL.createObjectURL(blob),
      a = document.createElement("a");
    a.href = url;
    a.download = names[kind] || "export";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    toast("导出完成");
  } catch (e) {
    toast("导出失败：" + e.message, true);
  }
}
document.addEventListener("click", async (e) => {
  const el = e.target.closest("[data-action]");
  if (!el) return;
  e.preventDefault();
  const a = el.dataset.action;
  switch (a) {
    case "nav":
      go(el.dataset.view);
      break;
    case "new-project":
      if (canLeave()) newProjectModal();
      break;
    case "close-modal":
      $("#modal").close();
      break;
    case "lightbox":
      lightboxModal(el.dataset.id);
      break;
    case "lightbox-nav":
      if (el.dataset.id) lightboxModal(el.dataset.id);
      break;
    case "compare-toggle":
      toggleCompare(el.dataset.id);
      break;
    case "compare-open":
      compareModal();
      break;
    case "compare-sync":
      syncComparePlayback();
      break;
    case "job-detail":
      jobDetailModal(el.dataset.id);
      break;
    case "preview-text":
      await previewTextResult(el.dataset.id);
      break;
    case "upload-bgm":
      uploadFile(null, null, false, "bgm");
      break;
    case "clear-bgm":
      if (p.bgm_asset) await mutate("bgm", { asset_id: null }, "BGM 已清除");
      break;
    case "toggle-archived-candidates":
      showArchivedCandidates = !showArchivedCandidates;
      render();
      break;
    case "toggle-archived-projects":
      showArchivedProjects = !showArchivedProjects;
      try {
        await refreshList();
        render();
      } catch (error) {
        toast(error.message, true);
      }
      break;
    case "project-archive":
      await setProjectArchived(el.dataset.id, Number(el.dataset.rev), el.dataset.archived === "1");
      break;
    case "open-project":
      await openProject(el.dataset.id);
      break;
    case "continue": {
      const k = stageKeys.find((k) => !p.approvals[k]) || "review";
      openStage(k);
      break;
    }
    case "edit-brief":
      openStage("brief");
      break;
    case "stage":
      openStage(el.dataset.stage);
      break;
    case "flow-tab":
      if (canLeave()) {
        dirty = false;
        flowTab = el.dataset.tab;
        render();
      }
      break;
    case "open-shot":
      if (canLeave()) {
        dirty = false;
        selectedShot = el.dataset.id;
        view = "shots";
        render();
      }
      break;
    case "choose-shot":
      if (canLeave()) {
        dirty = false;
        selectedShot = el.dataset.id;
        compareIds = [];
        render();
      }
      break;
    case "shot-candidates":
      if (canLeave()) {
        dirty = false;
        selectedShot = el.dataset.id;
        view = "candidates";
        render();
      }
      break;
    case "add-shot":
      if (canLeave() && (await mutate("add_shot"))) {
        selectedShot = p.shots.at(-1).id;
        view = "shots";
        render();
      }
      break;
    case "move-shot":
      if (canLeave())
        await mutate("move_shot", {
          shot_id: el.dataset.id,
          direction: el.dataset.direction,
        });
      break;
    case "insert-shot":
      if (canLeave() && (await mutate("insert_shot", { after_id: el.dataset.id }, "已插入镜头"))) {
        const idx = p.shots.findIndex((s) => s.id === el.dataset.id);
        selectedShot = p.shots[idx + 1]?.id || selectedShot;
        render();
      }
      break;
    case "duplicate-shot":
      if (canLeave() && (await mutate("duplicate_shot", { shot_id: el.dataset.id }, "已复制镜头"))) {
        const idx = p.shots.findIndex((s) => s.id === el.dataset.id);
        selectedShot = p.shots[idx + 1]?.id || selectedShot;
        render();
      }
      break;
    case "archive-shot":
      if (canLeave()) await mutate("archive_shot", { shot_id: el.dataset.id }, "镜头已归档");
      break;
    case "restore-shot":
      if (canLeave()) await mutate("restore_shot", { shot_id: el.dataset.id }, "镜头已恢复");
      break;
    case "build-prompt":
      if (dirty) {
        toast("请先保存镜头编辑", true);
        break;
      }
      await mutate("build_prompt", { shot_id: el.dataset.id }, "提示词已重建");
      break;
    case "split-script":
      if (dirty) {
        toast("请先保存脚本", true);
        break;
      }
      if (await mutate("split_script", {}, "分镜草稿已建立，请补充画面描述")) {
        selectedShot = p.shots[0].id;
        view = "shots";
        render();
      }
      break;
    case "approve":
      if (dirty) {
        toast("请先保存当前编辑，再进行确认", true);
        break;
      }
      await mutate("approve", { stage: el.dataset.stage }, "阶段已人工确认");
      break;
    case "batch":
      batchModal(el.dataset.id);
      break;
    case "add-model":
    case "add-model-cloud":
      if (canLeave()) modelModal(null, "remote");
      break;
    case "add-model-local":
      if (canLeave()) modelModal(null, "local");
      break;
    case "edit-model":
      if (canLeave()) modelModal(el.dataset.id);
      break;
    case "clone-model":
      if (canLeave()) modelModal(null, "remote", { cloneFromId: el.dataset.id });
      break;
    case "add-model-for-role":
      if (canLeave()) {
        const initAccess = el.dataset.kind === "audio" ? "local" : "remote";
        modelModal(null, initAccess, { presetKind: el.dataset.kind, bindRoleId: el.dataset.role });
      }
      break;
    case "open-models-from-modal":
      $("#modal").close();
      view = "models";
      render();
      modelModal(null, el.dataset.kind === "audio" ? "local" : "remote", { presetKind: el.dataset.kind, bindRoleId: el.dataset.role });
      break;
    case "reset-model-filter":
      modelFilter = { access: "", capability: "", query: "" };
      render();
      break;
    case "fill-scan-endpoint":
      if ($("#scan-custom-provider")) $("#scan-custom-provider").value = el.dataset.provider || "";
      if ($("#scan-custom-endpoint")) $("#scan-custom-endpoint").value = el.dataset.endpoint || "";
      if ($("#scan-custom-status")) $("#scan-custom-status").textContent = "已填入快捷地址，点击“探测并列出模型”开始扫描";
      break;
    case "scan-custom-local": {
      const endpoint = ($("#scan-custom-endpoint")?.value || "").trim();
      const prov = ($("#scan-custom-provider")?.value || "").trim() || "本地模型";
      const key = ($("#scan-custom-key")?.value || "").trim();
      const statusEl = $("#scan-custom-status");
      const chipsEl = $("#scan-custom-chips");
      if (statusEl) statusEl.textContent = "正在探测本地服务并拉取模型列表…";
      if (chipsEl) chipsEl.innerHTML = "";
      try {
        const res = await api("/api/models/discover", {
          access: "local", protocol: "openai_compat", endpoint, key,
        });
        const list = res.models || [];
        const existing = new Set(modelLibrary.map((m) => `${m.protocol}:${m.model}:${m.endpoint}`));
        const cleanEp = endpoint.replace(/\/+$/, "");
        if (statusEl) statusEl.textContent = `${res.message || "探测成功"}（${res.latency_ms || 0}ms）${res.hint ? " · " + res.hint : ""}`;
        if (chipsEl) {
          chipsEl.innerHTML = list.length
            ? list.map((mid) => {
                const added = existing.has(`openai_compat:${mid}:${cleanEp}`);
                return button(esc(mid) + (added ? "（已接入）" : " · 一键接入"), "quick-add-custom-local", added ? "small ghost" : "small primary", `data-model="${esc(mid)}" data-provider="${esc(prov)}" data-endpoint="${esc(cleanEp)}" ${added ? "disabled" : ""}`);
              }).join("")
            : '<span class="muted">服务已连通但未返回模型清单，可通过“添加本地 / Bionic”手动填写模型 ID。</span>';
        }
      } catch (err) {
        if (statusEl) statusEl.textContent = "探测失败：" + err.message;
        toast(err.message, true);
      }
      break;
    }
    case "quick-add-custom-local": {
      const modelId = el.dataset.model;
      const prov = el.dataset.provider || "本地模型";
      const endpoint = el.dataset.endpoint || "";
      const key = ($("#scan-custom-key")?.value || "").trim();
      try {
        const payload = {
          name: `${prov} · ${modelId}`, provider_name: prov, access: "local",
          protocol: "openai_compat", endpoint, model: modelId,
          capabilities: ["text", "review"], category: "本地模型", enabled: true,
        };
        if (key) payload.key = key;
        await api("/api/models/create", payload);
        await refreshModels();
        el.disabled = true;
        el.className = "small ghost";
        el.textContent = `${modelId}（已接入）`;
        render();
        toast(`已接入本地模型：${prov} · ${modelId}`);
      } catch (err) { toast(err.message, true); }
      break;
    }
    case "scan-local":
      if (canLeave()) await scanLocalModal();
      break;
    case "edit-limits":
      if (canLeave()) limitsModal();
      break;
    case "switch-model-access": {
      const form = $('form[data-form="model"]');
      const nextAccess = el.dataset.access || "remote";
      if (!form) break;
      $("#model-access").value = nextAccess;
      const protoSel = $("#model-protocol");
      if (protoSel) {
        const curProto = protoSel.value;
        const valid = nextAccess === "local" ? ["openai_compat", "macos_say", "cloud_media"] : ["openai_compat", "cloud_media"];
        protoSel.innerHTML = protocolOptionsHtml(nextAccess, valid.includes(curProto) ? curProto : "openai_compat");
      }
      syncModelFormUI();
      break;
    }
    case "apply-preset": {
      const list = el.dataset.presetAccess === "local" ? modelPresets.local || [] : modelPresets.cloud || [];
      const preset = list.find((item) => item.id === el.dataset.presetId);
      const form = $('form[data-form="model"]');
      if (!preset || !form) break;
      const prevPresetName = form.dataset.presetName || "";
      $("#model-access").value = preset.access;
      const protoSel = $("#model-protocol");
      if (protoSel) protoSel.innerHTML = protocolOptionsHtml(preset.access, preset.protocol);
      form.elements.provider_name.value = preset.provider_name || "";
      form.elements.endpoint.value = preset.endpoint || "";
      form.elements.model.value = preset.model || "";
      form.elements.category.value = preset.category || "通用";
      const curName = form.elements.name.value.trim();
      if (!curName || curName === prevPresetName) form.elements.name.value = preset.name || "";
      form.dataset.presetName = preset.name || "";
      form.elements.notes.value = preset.notes || "";
      for (const k of ["poll_endpoint", "health_endpoint", "task_id_path", "status_path", "result_url_path", "reference_field"]) {
        if (form.elements[k] && preset[k] !== undefined) form.elements[k].value = preset[k];
      }
      if (form.elements.extra_headers) {
        form.elements.extra_headers.value = preset.extra_headers && Object.keys(preset.extra_headers).length
          ? JSON.stringify(preset.extra_headers, null, 2)
          : "";
      }
      if (Array.isArray(preset.capabilities)) {
        form.querySelectorAll('[name="capabilities"]').forEach((box) => {
          box.checked = preset.capabilities.includes(box.value);
        });
      }
      if ($("#discover-chips")) $("#discover-chips").innerHTML = "";
      if ($("#discover-status")) $("#discover-status").textContent = "已应用预设模板，可点击拉取可用模型或保存";
      syncModelFormUI();
      break;
    }
    case "discover-models": {
      const form = $('form[data-form="model"]');
      if (!form) break;
      const v = Object.fromEntries(new FormData(form));
      const statusEl = $("#discover-status");
      const chipsEl = $("#discover-chips");
      if (statusEl) statusEl.textContent = "正在探测并拉取可用模型…";
      if (chipsEl) chipsEl.innerHTML = "";
      try {
        const extraHeaders = v.protocol === "cloud_media" ? parseExtraHeaders(v.extra_headers) : undefined;
        const res = await api("/api/models/discover", {
          model_id: el.dataset.id || undefined,
          clone_key_from: form.dataset.cloneFrom || undefined,
          access: v.access,
          protocol: v.protocol,
          endpoint: v.endpoint || "",
          model: v.model || "",
          key: v.key || "",
          key_ref: v.key_ref || "",
          poll_endpoint: v.poll_endpoint || "",
          health_endpoint: v.health_endpoint || "",
          extra_headers: extraHeaders,
        });
        const list = res.models || [];
        if (statusEl) statusEl.textContent = `${res.message || "探测成功"}（${res.latency_ms || 0}ms）${res.hint ? " · " + res.hint : ""}`;
        if (chipsEl) {
          chipsEl.innerHTML = list.map((mid) => button(esc(mid), "pick-discovered-model", "small ghost", `data-model="${esc(mid)}"`)).join("");
        }
      } catch (err) {
        if (statusEl) statusEl.textContent = "探测失败：" + err.message;
        toast(err.message, true);
      }
      break;
    }
    case "pick-discovered-model": {
      const form = $('form[data-form="model"]');
      if (!form) break;
      form.elements.model.value = el.dataset.model || "";
      if (!form.elements.name.value.trim()) {
        const prefix = form.elements.provider_name.value.trim();
        form.elements.name.value = prefix ? `${prefix} · ${el.dataset.model}` : el.dataset.model;
      }
      break;
    }
    case "delete-model-key":
      if (window.confirm("确定从系统钥匙串删除该模型的 API Key 吗？")) {
        try {
          await api("/api/model-keys", { id: el.dataset.id, action: "delete" });
          await refreshModels();
          modelModal(el.dataset.id);
          render();
          toast("已删除钥匙串 Key");
        } catch (err) { toast(err.message, true); }
      }
      break;
    case "save-and-test-model": {
      const form = $('form[data-form="model"]');
      if (form) await submitModelForm(form, true);
      break;
    }
    case "quick-add-local": {
      const kind = el.dataset.kind;
      const modelId = el.dataset.model;
      try {
        const payload = kind === "say"
          ? { name: `macOS 语音 · ${modelId}`, provider_name: "macOS 系统语音", access: "local", protocol: "macos_say", endpoint: "", model: modelId, capabilities: ["audio"], category: "本机配音", enabled: true }
          : { name: `Ollama · ${modelId}`, provider_name: "Ollama", access: "local", protocol: "openai_compat", endpoint: el.dataset.endpoint || "http://127.0.0.1:11434/v1", model: modelId, capabilities: ["text", "review"], category: "本地模型", enabled: true };
        await api("/api/models/create", payload);
        await refreshModels();
        await scanLocalModal();
        render();
        toast(`已接入本地模型：${modelId}`);
      } catch (err) { toast(err.message, true); }
      break;
    }
    case "toggle-models":
      showArchivedModels = !showArchivedModels;
      refreshModels().then(render).catch((err) => toast(err.message, true));
      break;
    case "archive-model":
      if (canLeave() && window.confirm("删除采用归档方式，可随时恢复。被默认、岗位或未终结任务引用的模型会拒绝删除。继续？")) {
        try {
          await api("/api/models/archive", { id: el.dataset.id });
          await refreshModels();
          render();
          toast("模型已归档");
        } catch (err) { toast(err.message, true); }
      }
      break;
    case "restore-model":
      try {
        await api("/api/models/restore", { id: el.dataset.id });
        await refreshModels();
        render();
        toast("模型已恢复");
      } catch (err) { toast(err.message, true); }
      break;
    case "test-model": {
      const id = el.dataset.id;
      try {
        const result = await api("/api/models/test", { id });
        await refreshModels();
        render();
        toast(result.message || "连接成功", !result.ok);
      } catch (err) {
        await refreshModels().catch(() => {});
        render();
        toast(err.message, true);
      }
      break;
    }
    case "test-provider": {
      const role = p.roles.find((r) => r.id === el.dataset.id);
      if (!role) break;
      try {
        const result = await api("/api/providers/test", { name: role.provider });
        toast(result.ok ? "连接成功" : result.error || "连接失败", !result.ok);
      } catch (err) {
        toast(err.message, true);
      }
      break;
    }
    case "save-all-roles": {
      const roles = p.roles.map((role) => {
        const form = document.querySelector(`form[data-form="role"][data-id="${role.id}"]`);
        if (!form) return role;
        return {
          ...role,
          model_id: form.querySelector('[name="model_id"]')?.value || "",
          provider: form.querySelector(`[name="provider-${role.id}"]`)?.value || "",
          model: form.querySelector(`[name="model-${role.id}"]`)?.value || "",
          notes: form.querySelector(`[name="notes-${role.id}"]`)?.value || "",
          mode: form.querySelector(`[name="mode-${role.id}"]`)?.value || "manual",
          seed: !!form.querySelector('[name="seed"]')?.checked,
        };
      });
      await mutate("roles_bulk", { roles }, "当前项目全部 6 个岗位已保存");
      break;
    }
    case "save-default-roles": {
      const roles = p.roles.map((role) => {
        const form = document.querySelector(`form[data-form="role"][data-id="${role.id}"]`);
        if (!form) return role;
        return {
          ...role,
          model_id: form.querySelector('[name="model_id"]')?.value || "",
          provider: form.querySelector(`[name="provider-${role.id}"]`)?.value || "",
          model: form.querySelector(`[name="model-${role.id}"]`)?.value || "",
          notes: form.querySelector(`[name="notes-${role.id}"]`)?.value || "",
          mode: form.querySelector(`[name="mode-${role.id}"]`)?.value || "manual",
          seed: !!form.querySelector('[name="seed"]')?.checked,
        };
      });
      try {
        const savedProject = await mutate("roles_bulk", { roles }, null);
        if (!savedProject) break;
        await api("/api/settings", { default_roles: p.roles });
        await refreshModels();
        render();
        toast("当前项目岗位与全局默认岗位已同步保存");
      } catch (err) {
        toast(err.message, true);
      }
      break;
    }
    case "upload":
      uploadFile(el.dataset.id, el.dataset.job, false, "candidate");
      break;
    case "upload-final":
      uploadFile(null, null, true);
      break;
    case "render-final": {
      if (!window.confirm("本地渲染会占用 CPU，且需要已配置 ffmpeg。现在开始？")) break;
      try {
        toast("正在本地渲染，可能需要较长时间…");
        const data = await api(`/api/projects/${p.id}/render`, {
          rev: p.rev,
          confirm_render: true,
        });
        p = data;
        dirty = false;
        await refreshList();
        render();
        toast("本地成片已生成并绑定");
      } catch (err) {
        toast(err.message, true);
      }
      break;
    }
    case "select":
      if (dirty) {
        toast("请先保存候选评价", true);
        break;
      }
      await mutate(
        "select",
        { shot_id: el.dataset.shot, asset_id: el.dataset.id, slot: el.dataset.slot },
        "已采用到对应轨道",
      );
      break;
    case "clear-slot":
      if (dirty) {
        toast("请先保存候选评价", true);
        break;
      }
      await mutate(
        "clear_slot",
        { shot_id: el.dataset.shot, slot: el.dataset.slot },
        "已取消采用",
      );
      break;
    case "archive-candidate":
      await mutate("archive_candidate", { asset_id: el.dataset.id }, "候选已归档");
      break;
    case "restore-candidate":
      await mutate("restore_candidate", { asset_id: el.dataset.id }, "候选已恢复");
      break;
    case "upload-reference":
      uploadFile(null, null, false, "reference");
      break;
    case "remove-reference":
      if (canLeave()) await mutate("remove_reference", { asset_id: el.dataset.id }, "参考图已移除");
      break;
    case "reset-task-filter":
      taskFilter = { shot: "", kind: "", status: "" };
      hideCancelledTasks = false;
      render();
      break;
    case "play-animatic":
      playAnimatic();
      break;
    case "stop-animatic":
      stopAnimatic();
      if ($("#animatic-stage")) $("#animatic-stage").innerHTML = '<span class="muted">已停止连播</span>';
      break;
    case "align-durations":
      if (canLeave()) await mutate("align_durations", {}, "已按配音时长校正镜头");
      break;
    case "text-result":
      textResultModal(el.dataset.id);
      break;
    case "copy-prompt": {
      const job = p.jobs.find((j) => j.id === el.dataset.id);
      if (job) {
        try {
          await navigator.clipboard.writeText(externalPrompt(job));
          toast("完整提示词已复制");
        } catch {
          toast("浏览器未允许剪贴板，请从任务 JSON 查看", true);
        }
      }
      break;
    }
    case "apply-text":
      if ($("#text-preview")?.dataset.ready !== "true") {
        toast("请先点击“预览写入 / 新增”，确认后再应用", true);
        break;
      }
      if (await mutate("apply_text_result", { job_id: el.dataset.id }, "文本结果已应用")) $("#modal").close();
      break;
    case "sync-script":
      await mutate("sync_script", {}, "旁白已按行同步到现有镜头");
      break;
    case "job-status":
      await mutate(
        "job_status",
        {
          job_id: el.dataset.id,
          status: el.dataset.status,
          error: el.dataset.status === "failed" ? "人工标记外部执行失败" : "",
        },
        "任务状态已更新",
      );
      break;
    case "export":
      download("export");
      break;
    case "tasks-export":
      download("tasks");
      break;
    case "srt-export":
      download("subtitles");
      break;
  }
});
let animaticTimer = null,
  animaticAudio = null,
  animaticBgm = null;
function stopAnimatic() {
  if (animaticTimer) clearTimeout(animaticTimer);
  animaticTimer = null;
  if (animaticAudio) animaticAudio.pause();
  animaticAudio = null;
  if (animaticBgm) animaticBgm.pause();
  animaticBgm = null;
}
function playAnimatic() {
  const stage = $("#animatic-stage");
  const shots = activeShots();
  if (!stage || !shots.length) {
    toast("还没有可连播的镜头", true);
    return;
  }
  stopAnimatic();
  if (p.bgm_asset) {
    animaticBgm = new Audio(`/media/${encodeURIComponent(p.bgm_asset.file)}`);
    animaticBgm.loop = true;
    animaticBgm.volume = 0.18;
    animaticBgm.play().catch(() => {});
  }
  let index = 0;
  const step = () => {
    if (animaticAudio) {
      animaticAudio.pause();
      animaticAudio = null;
    }
    if (index >= shots.length) {
      stopAnimatic();
      stage.innerHTML = '<span class="muted">连播结束</span>';
      return;
    }
    const shot = shots[index];
    const picture = slotAsset(shot, "clip") || slotAsset(shot, "keyframe");
    if (!picture) {
      stage.innerHTML = `<div class="animatic-missing">${esc(shot.title)} · 缺少画面</div>`;
    } else {
      stage.innerHTML = `${media(picture, false)}<div class="animatic-caption">${esc(shot.narration || "")}</div>`;
      const video = stage.querySelector("video");
      if (video) {
        video.muted = true;
        video.play().catch(() => {});
      }
      const voice = slotAsset(shot, "voice");
      if (voice) {
        animaticAudio = new Audio(`/media/${encodeURIComponent(voice.file)}`);
        animaticAudio.play().catch(() => {});
      }
    }
    index += 1;
    animaticTimer = setTimeout(step, Math.max(500, Number(shot.duration) * 1000));
  };
  step();
}
function openStage(k) {
  if (!canLeave()) return;
  dirty = false;
  if (["brief", "script"].includes(k)) {
    view = "workflow";
    flowTab = k;
  } else
    view = {
      storyboard: "shots",
      assets: "candidates",
      assembly: "review",
      review: "review",
    }[k];
  render();
}
document.addEventListener("change", async (e) => {
  if (e.target.id === "toggle-key") {
    $("#model-key").type = e.target.checked ? "text" : "password";
    return;
  }
  if (e.target.id === "model-protocol" || (e.target.name === "capabilities" && e.target.closest('form[data-form="model"]'))) {
    syncModelFormUI();
    return;
  }
  if (e.target.dataset.action === "quick-switch-project") {
    const targetId = e.target.value;
    if (targetId && p && targetId !== p.id) {
      if (!canLeave()) {
        e.target.value = p.id;
        return;
      }
      dirty = false;
      await openProject(targetId);
    }
    return;
  }
  if (e.target.dataset.modelFilter && e.target.dataset.modelFilter !== "query") {
    modelFilter[e.target.dataset.modelFilter] = e.target.value;
    render();
    return;
  }
  if (e.target.dataset.action === "toggle-hide-cancelled") {
    hideCancelledTasks = e.target.checked;
    render();
    return;
  }
  if (e.target.name === "model_id" && e.target.closest('form[data-form="role"]')) {
    const roleForm = e.target.closest('form[data-form="role"]');
    const rid = roleForm.dataset.id;
    const legacy = roleForm.querySelector(".legacy-fields");
    if (e.target.value) {
      if (legacy) legacy.open = false;
      const modeSel = roleForm.querySelector(`[name="mode-${rid}"]`);
      if (modeSel && modeSel.value === "manual") {
        modeSel.value = "api";
        toast("已切换为 API 自动执行；点击“保存岗位”或“一键保存全部 6 岗位”生效");
      }
    }
  }
  if (e.target.dataset.action === "role-default") {
    try {
      const defaults = {};
      document.querySelectorAll('[data-action="role-default"]').forEach((sel) => {
        if (sel.value) defaults[sel.dataset.role] = sel.value;
      });
      const result = await api("/api/models/defaults", { defaults });
      modelDefaults = result.defaults;
      render();
      toast("默认模型已更新；新建项目自动使用");
    } catch (err) { toast(err.message, true); }
    return;
  }
  if (e.target.id === "batch-role") {
    updateBatchScope();
    return;
  }
  if (e.target.closest('form[data-form="batch"]')) {
    updateBatchPreview();
    return;
  }
  if (e.target.dataset.taskFilter) {
    taskFilter[e.target.dataset.taskFilter] = e.target.value;
    render();
    return;
  }
  if (e.target.dataset.action === "shot-filter") {
    if (canLeave()) {
      dirty = false;
      selectedShot = e.target.value;
      compareIds = [];
      render();
    } else render();
    return;
  }
  if (e.target.closest("#page form")) {
    dirty = true;
    e.target.closest("form").dataset.dirty = "true";
    if ($(".top-actions .save"))
      $(".top-actions .save").textContent = "有未保存的修改";
  }
});
document.addEventListener("input", (e) => {
  if (e.target.dataset.modelFilter === "query") {
    modelFilter.query = e.target.value;
    updateModelCardsDOM();
    return;
  }
  if (e.target.closest('form[data-form="batch"]')) {
    updateBatchPreview();
    return;
  }
  if (e.target.closest("#page form")) {
    dirty = true;
    e.target.closest("form").dataset.dirty = "true";
    if ($(".top-actions .save"))
      $(".top-actions .save").textContent = "有未保存的修改 · Cmd+S 保存";
  }
});
async function submitModelForm(f, runTest = false) {
  const v = Object.fromEntries(new FormData(f));
  const bindRoleId = !f.dataset.id ? (v.bind_role_id || "") : "";
  const bindApiMode = v.bind_api_mode === "on";
  try {
    const payload = {
      ...v,
      id: f.dataset.id || undefined,
      clone_key_from: !f.dataset.id && f.dataset.cloneFrom ? f.dataset.cloneFrom : undefined,
      capabilities: Array.from(f.querySelectorAll('[name="capabilities"]:checked')).map((x) => x.value),
      enabled: v.enabled === "on",
    };
    delete payload.bind_role_id;
    delete payload.bind_api_mode;
    if (payload.protocol === "cloud_media") {
      payload.extra_headers = parseExtraHeaders(v.extra_headers);
    } else {
      delete payload.extra_headers;
    }
    if (!payload.key) delete payload.key;
    if (!payload.key_ref) delete payload.key_ref;
    const saved = await api(f.dataset.id ? "/api/models/update" : "/api/models/create", payload);
    let testMsg = "";
    let testErr = false;
    if (runTest && saved?.model?.id) {
      try {
        const res = await api("/api/models/test", { id: saved.model.id });
        testMsg = " · " + (res.message || "连接成功");
      } catch (err) {
        testMsg = " · 连接测试失败：" + err.message;
        testErr = true;
      }
    }
    $("#modal").close();
    await refreshModels();
    if (bindRoleId && saved?.model?.id && p) {
      const boundOk = await mutate("role", {
        role_id: bindRoleId,
        model_id: saved.model.id,
        mode: bindApiMode ? "api" : "manual",
      }, null);
      if (boundOk) testMsg += " · 已自动绑定至岗位";
    }
    render();
    toast("模型已保存" + testMsg, testErr);
  } catch (err) {
    toast(err.message, true);
  }
}
document.addEventListener("submit", async (e) => {
  const f = e.target;
  if (!f.dataset.form) return;
  e.preventDefault();
  const v = Object.fromEntries(new FormData(f));
  savingForm = f;
  let ok = false;
  switch (f.dataset.form) {
    case "new-project":
      try {
        const next = await api("/api/projects", { name: v.name, copy_from: v.copy_from || null });
        $("#modal").close();
        dirty = false;
        await refreshList();
        await openProject(next.id);
        view = "workflow";
        flowTab = "brief";
        render();
        toast("项目已创建");
      } catch (err) {
        toast(err.message, true);
      }
      break;
    case "brief":
      await mutate("brief", {
        name: v.name,
        brief: {
          topic: v.topic,
          audience: v.audience,
          style: v.style,
          style_anchor: v.style_anchor,
          ratio: v.ratio,
          duration: Number(v.duration),
          budget: Number(v.budget),
        },
      });
      break;
    case "script":
      await mutate("script", { script: v.script });
      break;
    case "shot":
      await mutate("shot", {
        ...v,
        shot_id: f.dataset.id,
        duration: Number(v.duration),
      });
      break;
    case "model":
      await submitModelForm(f, false);
      break;
    case "limits":
      try {
        runtimeStatus = await api("/api/settings/limits", {
          daily_budget_cents: Math.round(Number(v.daily_budget_yuan || 0) * 100),
          ffmpeg_path: v.ffmpeg_path || "",
          ffprobe_path: v.ffprobe_path || "",
          burn_subtitles: v.burn_subtitles === "on",
        });
        $("#modal").close();
        render();
        toast("单日预算与 FFmpeg 设置已保存");
      } catch (err) { toast(err.message, true); }
      break;
    case "role": {
      const id = f.dataset.id;
      await mutate("role", {
        role_id: id,
        model_id: v.model_id || "",
        provider: v["provider-" + id],
        model: v["model-" + id],
        notes: v["notes-" + id],
        mode: v["mode-" + id],
        seed: v.seed === "on",
      });
      break;
    }
    case "batch": {
      const role = p.roles.find((r) => r.id === v.role_id);
      if (!role) {
        toast("模型岗位不存在", true);
        break;
      }
      const body = { role_id: v.role_id, unit_cost: Number(v.unit_cost), confirm_paid: v.confirm_paid === "1" };
      if (["image", "video", "audio", "review"].includes(role.kind)) {
        const chosen =
          v.shot_id === "all"
            ? activeShots().filter((s) => role.kind !== "review" || s.selected)
            : activeShots().filter((s) => s.id === v.shot_id);
        body.shot_ids = chosen.map((s) => s.id);
        if (!body.shot_ids.length) {
          toast(
            role.kind === "review" ? "没有已采用素材的镜头" : "请选择镜头",
            true,
          );
          break;
        }
      }
      if (["image", "video"].includes(role.kind)) {
        body.count = Number(v.count);
        body.seed = Number(v.seed);
      }
      ok = await mutate("batch", body, role.mode === "api" ? "API 队列任务已建立" : "外部执行任务已建立");
      if (ok) {
        $("#modal").close();
        view = "tasks";
        render();
      }
      break;
    }
    case "text-result":
      if (
        await mutate(
          "job_text_result",
          { job_id: f.dataset.id, text: v.text },
          "文本结果已保存",
        )
      ) {
        $("#modal").close();
        render();
      }
      break;
    case "candidate":
      await mutate("candidate", {
        shot_id: f.dataset.shot,
        asset_id: f.dataset.id,
        rating: Number(v.rating),
        notes: v.notes,
      });
      break;
    case "review":
      await mutate("review", {
        notes: v.notes,
        checks: Object.fromEntries(
          ["picture", "audio", "rights", "spec"].map((k) => [k, v[k] === "on"]),
        ),
      });
      break;
  }
});
document.addEventListener("dragover", (e) => {
  const zone = e.target.closest("[data-dropzone]");
  if (!zone) return;
  e.preventDefault();
  zone.classList.add("dragover");
});
document.addEventListener("dragleave", (e) => {
  const zone = e.target.closest("[data-dropzone]");
  if (zone) zone.classList.remove("dragover");
});
document.addEventListener("drop", async (e) => {
  const zone = e.target.closest("[data-dropzone]");
  if (!zone) return;
  e.preventDefault();
  zone.classList.remove("dragover");
  await uploadFiles(e.dataTransfer.files, zone.dataset.sid, null, false, "candidate");
});
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
    const modalForm = $("#modal")?.open ? $('#modal form[data-form]') : null;
    const pageForm = modalForm || document.querySelector('#page form[data-dirty="true"]') || document.querySelector('#page form[data-form]');
    if (pageForm) {
      e.preventDefault();
      pageForm.requestSubmit();
    }
    return;
  }
  if ($("#modal")?.open && lightboxAssetId && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
    const found = findCandidate(lightboxAssetId);
    if (found) {
      const siblings = found.shot.candidates.filter((a) => !a.archived || a.id === lightboxAssetId);
      const idx = siblings.findIndex((a) => a.id === lightboxAssetId);
      const next = e.key === "ArrowLeft" ? siblings[idx - 1] : siblings[idx + 1];
      if (next) {
        e.preventDefault();
        lightboxModal(next.id);
      }
    }
    return;
  }
  if (e.key === "Enter" && e.target.matches('article[data-action], [data-action="lightbox"]'))
    e.target.click();
});
$("#toast")?.addEventListener("click", () => {
  clearTimeout(toastTimer);
  $("#toast").className = "";
});
window.addEventListener("beforeunload", (e) => {
  if (dirty) {
    e.preventDefault();
    e.returnValue = "";
  }
});
async function boot() {
  try {
    await Promise.all([refreshList(), refreshModels(), refreshModelExtras()]);
    if (!projects.length) {
      showArchivedProjects = true;
      await refreshList(true);
      if (projects.length) toast("当前无活跃项目，已自动显示归档项目");
    }
    let nav = null;
    try {
      nav = JSON.parse(localStorage.getItem("frameflow.nav") || "null");
    } catch (e) {}
    let id = (nav && nav.project) || localStorage.getItem("frameflow.project");
    if (!projects.some((x) => x.id === id)) id = projects[0]?.id;
    if (!id) {
      p = null;
      $("#app").innerHTML = `<div class="boot">当前没有可用项目<span>点击下方按钮创建你的第一个本地视频项目。</span><div class="actions">${button(icon("plus") + "新建项目", "new-project", "primary")}</div></div>`;
      return;
    }
    p = await api("/api/projects/" + id);
    selectedShot = p.shots[0]?.id || null;
    if (nav && nav.project === id) {
      view = "overview";
      flowTab = "brief";
      if (navs.some((n) => n[0] === nav.view)) view = nav.view;
      if (p.shots.some((s) => s.id === nav.shot)) selectedShot = nav.shot;
      if (["brief", "script", "status"].includes(nav.tab)) flowTab = nav.tab;
    }
    localStorage.setItem("frameflow.project", id);
    render();
    if (!jobPollTimer) jobPollTimer = setInterval(refreshJobsView, 2500);
  } catch (e) {
    $("#app").innerHTML =
      `<div class="boot">本地服务暂时不可用<span>${esc(e.message)}。请启动工作区根目录中的“启动视频工作台.command”后刷新。</span></div>`;
  }
}
boot();
