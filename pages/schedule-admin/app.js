// 课表管理页面前端逻辑（学校 → 班级 两级结构）
// 通过 window.AstrBotPluginPage bridge 与插件后端 Web API 通信。
//
// 层级关系：
//   学校（独立校历 + 作息表）
//     └─ 班级（独立课表 + 推送配置）

const bridge = window.AstrBotPluginPage;

// ------------------------------------------------------------------
// 状态
// ------------------------------------------------------------------
let schools = [];
let classes = [];
let viewMode = null;        // "school" | "class" | "ads"
let currentSchoolId = null; // 当前选中的学校（学校视图；班级视图下为其所属学校）
let currentClassId = null;

let currentSchedule = {};   // { weekday: [lessons] }
let currentWeekday = 0;
let extraSectionSet = new Set();  // 「增加节次」临时添加的节次号

// 广告库状态
let ads = [];
let editingAdId = null;

// 图片识别状态
let recognizeKind = "schedule";  // schedule | section_times | calendar
let recognizeImageBase64 = null;
let recognizePendingData = null;

// DOM 引用
const $ = (id) => document.getElementById(id);

const els = {
  schoolTree: $("school-tree"),
  emptySchool: $("empty-school"),
  noSelection: $("no-selection"),
  schoolDetail: $("school-detail"),
  classDetail: $("class-detail"),
  adsDetail: $("ads-detail"),

  // 学校视图
  schoolTitle: $("school-title"),
  fieldSchoolName: $("field-school-name"),
  fieldSchoolWeek: $("field-school-week"),
  fieldSemesterStart: $("field-semester-start"),
  fieldSemesterEnd: $("field-semester-end"),
  fieldCalendarNotes: $("field-calendar-notes"),
  sectionTimes: $("school-section-times"),

  // 班级视图
  breadcrumbSchool: $("breadcrumb-school"),
  breadcrumbClass: $("breadcrumb-class"),
  classTitle: $("class-title"),
  fieldClassname: $("field-classname"),
  fieldClassSchool: $("field-class-school"),
  fieldEnablePush: $("field-enable-push"),
  fieldShowAds: $("field-show-ads"),
  fieldGroupUmo: $("field-group-umo"),
  fieldGroupId: $("field-group-id"),
  fieldPrivateUmos: $("field-private-umos"),
  privatePushSummary: $("private-push-summary"),
  privatePushList: $("private-push-list"),
  fieldPushHour: $("field-push-hour"),
  fieldPushMinute: $("field-push-minute"),
  fieldAdvanceDays: $("field-advance-days"),
  fieldReminderMinutes: $("field-reminder-minutes"),
  weekdaySelect: $("weekday-select"),
  lessonList: $("lesson-list"),
  emptyLesson: $("empty-lesson"),
  newName: $("new-name"),
  newStart: $("new-start"),
  newEnd: $("new-end"),
  newLocation: $("new-location"),
  newTeacher: $("new-teacher"),
  newWeeks: $("new-weeks"),

  // 识别
  recognizeTarget: $("recognize-target"),
  recognizeDrop: $("recognize-drop"),
  recognizeFile: $("recognize-file"),
  recognizeFilename: $("recognize-filename"),
  recognizeResult: $("recognize-result"),
  btnRecognize: $("btn-recognize"),

  importModal: $("import-modal"),
  importText: $("import-text"),
  toast: $("toast"),

  // 广告库
  adFormTitle: $("ad-form-title"),
  adContent: $("ad-content"),
  adAdvertiser: $("ad-advertiser"),
  adCategory: $("ad-category"),
  adWeight: $("ad-weight"),
  adStartDate: $("ad-start-date"),
  adEndDate: $("ad-end-date"),
  adScope: $("ad-scope"),
  adScopeTargetLabel: $("ad-scope-target-label"),
  adScopeTarget: $("ad-scope-target"),
  adReviewNote: $("ad-review-note"),
  btnSaveAd: $("btn-save-ad"),
  btnAdReset: $("btn-ad-reset"),
  adList: $("ad-list"),
  emptyAds: $("empty-ads"),
  adsGlobalStatus: $("ads-global-status"),
  adsPreviewResult: $("ads-preview-result"),

  // 测试推送
  testKind: $("test-kind"),
  testDateMode: $("test-date-mode"),
  testDateLabel: $("test-date-label"),
  testDate: $("test-date"),
  testIncludeAd: $("test-include-ad"),
  testIncludeAdLabel: $("test-include-ad-label"),
  testTarget: $("test-target"),
  testCustomUmoLabel: $("test-custom-umo-label"),
  testCustomUmo: $("test-custom-umo"),
  testTargetSummary: $("test-target-summary"),
  testPushResult: $("test-push-result"),
};

// ------------------------------------------------------------------
// 工具函数
// ------------------------------------------------------------------

function showToast(msg, isError = false) {
  els.toast.textContent = msg;
  els.toast.hidden = false;
  els.toast.style.background = isError ? "#ef4444" : "";
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => { els.toast.hidden = true; }, 2500);
}

let confirmDialogActive = null;

// 插件页面在 AstrBot 的 sandbox iframe 中运行（未开启 allow-modals），原生 confirm/alert 会被静默拦截并返回 false；
// 这里统一使用页内确认框，返回 Promise<boolean>。
function confirmDialog(message, options = {}) {
  const modal = $("confirm-modal");
  const okBtn = $("confirm-ok");
  const cancelBtn = $("confirm-cancel");
  const title = $("confirm-title");
  const msg = $("confirm-message");
  if (typeof confirmDialogActive === "function") confirmDialogActive(false);

  return new Promise((resolve) => {
    let settled = false;
    const prevFocus = document.activeElement;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      confirmDialogActive = null;
      modal.hidden = true;
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      modal.removeEventListener("click", onBackdrop);
      document.removeEventListener("keydown", onKey, true);
      if (prevFocus && typeof prevFocus.focus === "function") {
        try { prevFocus.focus(); } catch (e) { /* ignore */ }
      }
      resolve(result);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    const onBackdrop = (event) => { if (event.target === modal) finish(false); };
    const onKey = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        finish(false);
      } else if (event.key === "Enter") {
        event.preventDefault();
        event.stopPropagation();
        finish(true);
      }
    };

    title.textContent = options.title || "请确认";
    msg.textContent = String(message ?? "");
    okBtn.textContent = options.okText || "确定";
    cancelBtn.textContent = options.cancelText || "取消";
    okBtn.className = options.danger ? "btn btn-danger" : "btn btn-primary";
    confirmDialogActive = finish;
    modal.hidden = false;
    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
    modal.addEventListener("click", onBackdrop);
    document.addEventListener("keydown", onKey, true);
    okBtn.focus();
  });
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function currentSchool() {
  return schools.find((s) => s.school_id === currentSchoolId) || null;
}

function activeSchoolId() {
  if (viewMode === "class") {
    const sc = classes.find((c) => c.class_id === currentClassId);
    return sc ? sc.school_id : null;
  }
  return currentSchoolId;
}

function currentSelection() {
  if (viewMode === "class" && currentClassId) return { type: "class", id: currentClassId };
  if (viewMode === "school" && currentSchoolId) return { type: "school", id: currentSchoolId };
  return null;
}

function showNoSelection() {
  viewMode = null;
  currentSchoolId = null;
  currentClassId = null;
  renderTree();
  els.noSelection.hidden = false;
  els.schoolDetail.hidden = true;
  els.classDetail.hidden = true;
  els.adsDetail.hidden = true;
}

// ------------------------------------------------------------------
// 数据加载
// ------------------------------------------------------------------

async function loadAll(selection = null) {
  let sData;
  let cData;
  try {
    [sData, cData] = await Promise.all([
      bridge.apiGet("schools"),
      bridge.apiGet("classes"),
    ]);
  } catch (e) {
    showToast("加载数据失败：" + e.message, true);
    return;
  }
  schools = sData.schools || [];
  classes = cData.classes || [];

  // 决定要展示的目标
  let target = selection;
  if (!target) {
    if (viewMode === "class" && currentClassId && classes.some((c) => c.class_id === currentClassId)) {
      target = { type: "class", id: currentClassId };
    } else if (viewMode === "school" && currentSchoolId && schools.some((s) => s.school_id === currentSchoolId)) {
      target = { type: "school", id: currentSchoolId };
    }
  }
  if (!target) {
    if (viewMode === "ads") {
      // 保持广告库视图，只刷新数据
      renderTree();
      els.noSelection.hidden = true;
      els.schoolDetail.hidden = true;
      els.classDetail.hidden = true;
      els.adsDetail.hidden = false;
      await loadAds();
      return;
    }
    if (classes.length) target = { type: "class", id: classes[0].class_id };
    else if (schools.length) target = { type: "school", id: schools[0].school_id };
  }
  if (!target) {
    showNoSelection();
    return;
  }
  if (target.type === "class") {
    await selectClass(target.id);
  } else {
    selectSchool(target.id);
  }
}

// ------------------------------------------------------------------
// 左侧树：学校 → 班级
// ------------------------------------------------------------------

function renderTree() {
  els.schoolTree.innerHTML = "";
  els.emptySchool.hidden = schools.length > 0;
  if (!schools.length) return;

  for (const school of schools) {
    const li = document.createElement("li");
    li.className = "school-node";

    const row = document.createElement("div");
    row.className = "school-row";
    if (viewMode === "school" && currentSchoolId === school.school_id) row.classList.add("active");

    const nameEl = document.createElement("span");
    nameEl.className = "school-name";
    nameEl.textContent = "🏫 " + (school.name || "未命名学校");
    nameEl.title = school.name || "";
    row.appendChild(nameEl);

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "school-add-btn";
    addBtn.textContent = "＋";
    addBtn.title = "在该学校下新建班级";
    addBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openCreateClassDialog(school.school_id);
    });
    row.appendChild(addBtn);

    row.addEventListener("click", () => selectSchool(school.school_id));
    li.appendChild(row);

    const sub = document.createElement("ul");
    sub.className = "class-sublist";
    const cls = classes.filter((c) => c.school_id === school.school_id);
    if (!cls.length) {
      const emptyLi = document.createElement("li");
      emptyLi.className = "class-sublist-empty";
      emptyLi.textContent = "暂无班级";
      sub.appendChild(emptyLi);
    }
    for (const sc of cls) {
      const cli = document.createElement("li");
      cli.className = "class-item";
      cli.textContent = sc.class_name || sc.class_id;
      cli.dataset.id = sc.class_id;
      if (viewMode === "class" && currentClassId === sc.class_id) cli.classList.add("active");
      cli.addEventListener("click", () => selectClass(sc.class_id));
      sub.appendChild(cli);
    }
    li.appendChild(sub);
    els.schoolTree.appendChild(li);
  }
}

// ------------------------------------------------------------------
// 学校视图
// ------------------------------------------------------------------

function selectSchool(schoolId) {
  const school = schools.find((s) => s.school_id === schoolId);
  if (!school) return;
  viewMode = "school";
  currentSchoolId = schoolId;
  currentClassId = null;
  extraSectionSet = new Set();
  renderTree();

  els.noSelection.hidden = true;
  els.classDetail.hidden = true;
  els.adsDetail.hidden = true;
  els.schoolDetail.hidden = false;
  renderSchoolDetail(school);
}

function renderSchoolDetail(school) {
  els.schoolTitle.textContent = "🏫 " + (school.name || "学校");
  els.fieldSchoolName.value = school.name || "";
  els.fieldSchoolWeek.value = school.teaching_week != null
    ? `第 ${school.teaching_week} 教学周（今天 ${school.today || ""}）`
    : (school.semester_start ? "" : "未设置开学日期");
  els.fieldSemesterStart.value = school.semester_start || "";
  els.fieldSemesterEnd.value = school.semester_end || "";
  els.fieldCalendarNotes.value = (school.calendar_notes || []).join("\n");
  renderSchoolSectionTimes();
}

function renderSchoolSectionTimes() {
  const school = currentSchool();
  const times = (school && school.section_times) || {};
  els.sectionTimes.innerHTML = "";
  const sections = new Set(Array.from({ length: 12 }, (_, index) => index + 1));
  Object.keys(times).forEach((s) => {
    const n = Number(s);
    if (Number.isFinite(n)) sections.add(n);
  });
  for (const s of extraSectionSet) sections.add(s);

  for (const section of [...sections].sort((a, b) => a - b)) {
    const time = times[section] ?? times[String(section)] ?? "";
    const div = document.createElement("div");
    div.className = "section-time-item";
    div.innerHTML = `
      <label>第${section}节</label>
      <input type="text" value="${escapeHtml(time)}" data-section="${section}" placeholder="08:00-08:45" />
    `;
    div.querySelector("input").addEventListener("change", async (e) => {
      await saveSchoolSectionTime(section, e.target.value);
    });
    els.sectionTimes.appendChild(div);
  }
}

async function saveSchoolSectionTime(section, time) {
  const school = currentSchool();
  if (!school) return;
  const value = String(time || "").trim();
  if (!value) {
    renderSchoolSectionTimes();
    return;
  }
  if (!/^\d{1,2}:\d{2}-\d{1,2}:\d{2}$/.test(value)) {
    showToast("时间段格式应为 08:00-08:45", true);
    renderSchoolSectionTimes();
    return;
  }
  const payloadTimes = { ...(school.section_times || {}) };
  payloadTimes[String(section)] = value;
  try {
    const data = await bridge.apiPost(`schools/${school.school_id}/section_times`, {
      section_times: payloadTimes,
    });
    school.section_times = data.section_times || payloadTimes;
    extraSectionSet.delete(section);
    renderSchoolSectionTimes();
    showToast("作息时间已保存");
  } catch (e) {
    showToast("保存失败：" + e.message, true);
    renderSchoolSectionTimes();
  }
}

$("btn-add-section").addEventListener("click", () => {
  const school = currentSchool();
  const times = (school && school.section_times) || {};
  const keys = [...Object.keys(times).map(Number).filter(Number.isFinite), ...extraSectionSet];
  const next = Math.max(12, ...keys) + 1;
  extraSectionSet.add(next);
  renderSchoolSectionTimes();
});

// 保存学校名称
$("btn-save-school").addEventListener("click", async () => {
  const school = currentSchool();
  if (!school) return;
  const name = els.fieldSchoolName.value.trim();
  if (!name) { showToast("学校名称不能为空", true); return; }
  try {
    await bridge.apiPost(`schools/${school.school_id}/update`, { name });
    showToast("学校名称已保存");
    await loadAll({ type: "school", id: school.school_id });
  } catch (e) {
    showToast("保存失败：" + e.message, true);
  }
});

// 保存校历
$("btn-save-calendar").addEventListener("click", async () => {
  const school = currentSchool();
  if (!school) return;
  const notes = els.fieldCalendarNotes.value
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
  const payload = {
    semester_start: els.fieldSemesterStart.value,
    semester_end: els.fieldSemesterEnd.value,
    calendar_notes: notes,
  };
  try {
    await bridge.apiPost(`schools/${school.school_id}/update`, payload);
    showToast("校历已保存");
    await loadAll({ type: "school", id: school.school_id });
  } catch (e) {
    showToast("保存失败：" + e.message, true);
  }
});

// 删除学校
$("btn-delete-school").addEventListener("click", async () => {
  const school = currentSchool();
  if (!school) return;
  const count = classes.filter((c) => c.school_id === school.school_id).length;
  const tip = count
    ? `确定删除学校「${school.name}」吗？\n该校下的 ${count} 个班级及其课表、推送配置会一并删除，操作不可恢复。`
    : `确定删除学校「${school.name}」吗？此操作不可恢复。`;
  if (!(await confirmDialog(tip, { title: "删除学校", okText: "删除", danger: true }))) return;
  try {
    await bridge.apiPost(`schools/${school.school_id}/delete`, {});
    showToast("学校已删除");
    currentSchoolId = null;
    await loadAll();
  } catch (e) {
    showToast("删除失败：" + e.message, true);
  }
});

// ------------------------------------------------------------------
// 班级视图
// ------------------------------------------------------------------

async function selectClass(classId) {
  const sc = classes.find((c) => c.class_id === classId);
  if (!sc) return;
  viewMode = "class";
  currentClassId = classId;
  currentSchoolId = sc.school_id;
  renderTree();

  els.noSelection.hidden = true;
  els.schoolDetail.hidden = true;
  els.adsDetail.hidden = true;
  els.classDetail.hidden = false;

  const school = schools.find((s) => s.school_id === sc.school_id);
  els.classTitle.textContent = sc.display_name || sc.class_name || "班级";
  els.breadcrumbSchool.textContent = school ? school.name : (sc.school || "学校");
  els.breadcrumbClass.textContent = sc.class_name || "班级";
  els.fieldClassSchool.value = school ? school.name : (sc.school || "");

  // 填充班级设置
  els.fieldClassname.value = sc.class_name || "";
  els.fieldEnablePush.checked = sc.enable_push !== false;
  els.fieldShowAds.checked = sc.show_ads !== false;
  els.fieldGroupUmo.value = sc.group_umo || "";
  els.fieldGroupId.value = sc.group_id || "";
  const privateUmos = sc.private_umos || [];
  els.fieldPrivateUmos.value = privateUmos.join("\n");
  renderPrivatePushRecipients(privateUmos, sc.enable_push !== false);
  els.fieldPushHour.value = sc.push_hour ?? "";
  els.fieldPushMinute.value = sc.push_minute ?? "";
  els.fieldAdvanceDays.value = sc.advance_days ?? "";
  els.fieldReminderMinutes.value = sc.class_reminder_minutes ?? "";

  updateRecognizeTarget();
  resetTestPush();
  await loadSchedule();
}

function renderPrivatePushRecipients(recipients, enablePush) {
  els.privatePushList.replaceChildren();
  els.privatePushList.hidden = recipients.length === 0;
  const count = recipients.length ? `已保存 ${recipients.length} 位接收人` : "暂无私聊接收人";
  els.privatePushSummary.textContent = enablePush ? count : `${count} · 本班每日推送已停用`;
  for (const umo of recipients) {
    const item = document.createElement("li");
    const identifier = document.createElement("code");
    identifier.textContent = umo;
    item.appendChild(identifier);
    els.privatePushList.appendChild(item);
  }
}

async function loadSchedule() {
  if (!currentClassId) return;
  try {
    const data = await bridge.apiGet(`classes/${currentClassId}/schedule`);
    currentSchedule = data.schedule || {};
    renderLessons();
  } catch (e) {
    showToast("加载课表失败：" + e.message, true);
  }
}

function lessonTimeLabel(l) {
  const school = currentSchool();
  const times = (school && school.section_times) || {};
  const start = times[l.start_section] ?? times[String(l.start_section)];
  const end = times[l.end_section] ?? times[String(l.end_section)];
  if (start && end) {
    return `${String(start).split("-")[0]}-${String(end).split("-")[1]}`;
  }
  return "";
}

function renderLessons() {
  const lessons = currentSchedule[String(currentWeekday)] || [];
  els.lessonList.innerHTML = "";
  if (!lessons.length) {
    els.emptyLesson.hidden = false;
    return;
  }
  els.emptyLesson.hidden = true;

  lessons.forEach((l, index) => {
    const item = document.createElement("div");
    item.className = "lesson-item";

    const meta = [];
    const seg = l.start_section !== l.end_section
      ? `第${l.start_section}-${l.end_section}节`
      : `第${l.start_section}节`;
    const t = lessonTimeLabel(l);
    meta.push(t ? `${seg} ${t}` : seg);
    if (l.location) meta.push(`📍${l.location}`);
    if (l.teacher) meta.push(`👨‍🏫${l.teacher}`);
    if (l.weeks && l.weeks.length) meta.push(`周次：${l.weeks.join(",")}`);
    if (l.note) meta.push(l.note);

    item.innerHTML = `
      <div class="lesson-info">
        <span class="lesson-name">${escapeHtml(l.name)}</span>
        <span class="lesson-meta">${escapeHtml(meta.join(" ｜ "))}</span>
      </div>
      <div class="lesson-actions">
        <button class="btn btn-danger" data-action="del" data-index="${index}">删除</button>
      </div>
    `;
    item.querySelector('[data-action="del"]').addEventListener("click", () => deleteLesson(index));
    els.lessonList.appendChild(item);
  });
}

// 切换星期
els.weekdaySelect.addEventListener("change", () => {
  currentWeekday = Number(els.weekdaySelect.value);
  renderLessons();
});

// 面包屑：返回所属学校
$("btn-back-school").addEventListener("click", () => {
  if (currentSchoolId) selectSchool(currentSchoolId);
});

// 保存班级设置
$("btn-save-class").addEventListener("click", async () => {
  if (!currentClassId) return;
  const payload = {
    class_name: els.fieldClassname.value,
    enable_push: els.fieldEnablePush.checked,
    show_ads: els.fieldShowAds.checked,
    group_umo: els.fieldGroupUmo.value.trim(),
    group_id: els.fieldGroupId.value.trim(),
    private_umos: els.fieldPrivateUmos.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
    push_hour: els.fieldPushHour.value === "" ? null : Number(els.fieldPushHour.value),
    push_minute: els.fieldPushMinute.value === "" ? null : Number(els.fieldPushMinute.value),
    advance_days: els.fieldAdvanceDays.value === "" ? null : Number(els.fieldAdvanceDays.value),
    class_reminder_minutes: els.fieldReminderMinutes.value === "" ? null : Number(els.fieldReminderMinutes.value),
  };
  const classId = currentClassId;
  try {
    const data = await bridge.apiPost(`classes/${classId}/update`, payload);
    const saved = data?.class?.private_umos;
    if (!Array.isArray(saved)) {
      showToast("后端未确认保存私聊名单。请先复制已填的 UMO，再到插件管理重载课表助手。", true);
      return;
    }
    const expected = new Set(payload.private_umos);
    if (saved.length !== expected.size || saved.some((umo) => !expected.has(umo))) {
      showToast("服务器返回的私聊名单与提交内容不一致，请重新保存。", true);
      return;
    }
    showToast("班级设置已保存");
    await loadAll(currentClassId === classId ? { type: "class", id: classId } : null);
  } catch (e) {
    showToast("保存失败：" + e.message, true);
  }
});

// 删除班级
$("btn-delete-class").addEventListener("click", async () => {
  if (!currentClassId) return;
  if (!(await confirmDialog("确定删除该班级及其全部课表数据吗？此操作不可恢复。", { title: "删除班级", okText: "删除", danger: true }))) return;
  try {
    await bridge.apiPost(`classes/${currentClassId}/delete`, {});
    showToast("班级已删除");
    currentClassId = null;
    await loadAll();
  } catch (e) {
    showToast("删除失败：" + e.message, true);
  }
});

// 添加课程
$("btn-add-lesson").addEventListener("click", async () => {
  const name = els.newName.value.trim();
  if (!name) { showToast("请输入课程名", true); return; }
  const startSection = Number(els.newStart.value) || 1;
  const endSection = Number(els.newEnd.value) || 1;
  const weeks = els.newWeeks.value.split(/[,，\s]+/).map((s) => Number(s)).filter((n) => Number.isInteger(n) && n > 0);

  const lesson = {
    name,
    start_section: startSection,
    end_section: endSection,
    location: els.newLocation.value.trim(),
    teacher: els.newTeacher.value.trim(),
    weeks,
  };

  const key = String(currentWeekday);
  currentSchedule[key] = currentSchedule[key] || [];
  currentSchedule[key].push(lesson);
  currentSchedule[key].sort((a, b) => a.start_section - b.start_section);

  try {
    await bridge.apiPost(`classes/${currentClassId}/schedule`, { schedule: currentSchedule });
    renderLessons();
    els.newName.value = "";
    els.newLocation.value = "";
    els.newTeacher.value = "";
    els.newWeeks.value = "";
    showToast("课程已添加");
  } catch (e) {
    showToast("添加失败：" + e.message, true);
    await loadSchedule();
  }
});

// 删除课程
async function deleteLesson(index) {
  const key = String(currentWeekday);
  const lessons = currentSchedule[key] || [];
  if (!lessons.length) return;
  lessons.splice(index, 1);
  try {
    await bridge.apiPost(`classes/${currentClassId}/schedule`, { schedule: currentSchedule });
    renderLessons();
    showToast("课程已删除");
  } catch (e) {
    showToast("删除失败：" + e.message, true);
    await loadSchedule();
  }
}

// 批量导入
$("btn-import").addEventListener("click", () => {
  els.importModal.hidden = false;
  els.importText.value = "";
});
$("btn-import-cancel").addEventListener("click", () => { els.importModal.hidden = true; });
$("btn-import-confirm").addEventListener("click", async () => {
  const text = els.importText.value;
  if (!text.trim()) { showToast("请输入导入内容", true); return; }
  const key = String(currentWeekday);
  currentSchedule[key] = currentSchedule[key] || [];

  for (const line of text.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const lesson = parseImportLine(trimmed);
    if (lesson) currentSchedule[key].push(lesson);
  }
  currentSchedule[key].sort((a, b) => a.start_section - b.start_section);

  try {
    await bridge.apiPost(`classes/${currentClassId}/schedule`, { schedule: currentSchedule });
    els.importModal.hidden = true;
    renderLessons();
    showToast("导入完成");
  } catch (e) {
    showToast("导入失败：" + e.message, true);
  }
});

function parseImportLine(line) {
  let fields;
  if (line.includes("|")) fields = line.split("|").map((s) => s.trim()).filter(Boolean);
  else if (line.includes("\t")) fields = line.split("\t").map((s) => s.trim()).filter(Boolean);
  else fields = line.split(/\s+/);
  if (!fields.length) return null;

  const name = fields[0];
  let startSection = 1, endSection = 1, location = "", teacher = "";
  for (const token of fields.slice(1)) {
    const m = token.match(/^(\d{1,2})\s*-\s*(\d{1,2})$/);
    if (m) { startSection = Number(m[1]); endSection = Number(m[2]); continue; }
    const m2 = token.match(/^(\d{1,2})$/);
    if (m2 && startSection === 1 && endSection === 1 && !location) { startSection = endSection = Number(m2[1]); continue; }
    if (!location) location = token;
    else teacher = (teacher + " " + token).trim();
  }
  return { name, start_section: startSection, end_section: endSection, location, teacher, weeks: [] };
}

// ------------------------------------------------------------------
// 新建学校 / 新建班级
// ------------------------------------------------------------------

const createSchoolDialog = $("create-school-dialog");
const createSchoolForm = $("create-school-form");
const createSchoolError = $("create-school-error");
const createSchoolSubmit = $("btn-create-school-submit");
const createSchoolCancel = $("btn-create-school-cancel");

$("btn-add-school").addEventListener("click", () => {
  createSchoolForm.reset();
  createSchoolError.hidden = true;
  createSchoolDialog.showModal();
});
createSchoolCancel.addEventListener("click", () => createSchoolDialog.close());
createSchoolForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (createSchoolSubmit.disabled) return;
  const name = ($("create-school-name").value || "").trim();
  if (!name) {
    createSchoolError.textContent = "请输入学校名称";
    createSchoolError.hidden = false;
    $("create-school-name").focus();
    return;
  }
  createSchoolError.hidden = true;
  createSchoolSubmit.disabled = true;
  createSchoolCancel.disabled = true;
  try {
    const data = await bridge.apiPost("schools/create", { name });
    createSchoolDialog.close();
    showToast("学校已创建");
    await loadAll({ type: "school", id: data.school.school_id });
  } catch (e) {
    createSchoolError.textContent = "创建失败：" + e.message;
    createSchoolError.hidden = false;
  } finally {
    createSchoolSubmit.disabled = false;
    createSchoolCancel.disabled = false;
  }
});

const createClassDialog = $("create-class-dialog");
const createClassForm = $("create-class-form");
const createClassError = $("create-class-error");
const createClassSubmit = $("btn-create-submit");
const createClassCancel = $("btn-create-cancel");

function openCreateClassDialog(preselectSchoolId = null) {
  if (!schools.length) {
    showToast("请先新建学校，再在学校下创建班级", true);
    return;
  }
  createClassForm.reset();
  createClassError.hidden = true;
  const select = $("create-class-school");
  select.innerHTML = "";
  for (const school of schools) {
    const opt = document.createElement("option");
    opt.value = school.school_id;
    opt.textContent = school.name || "未命名学校";
    select.appendChild(opt);
  }
  const preferred = preselectSchoolId || currentSchoolId;
  if (preferred && schools.some((s) => s.school_id === preferred)) {
    select.value = preferred;
  }
  createClassDialog.showModal();
}

$("btn-add-class").addEventListener("click", () => openCreateClassDialog());
createClassCancel.addEventListener("click", () => createClassDialog.close());
createClassDialog.addEventListener("cancel", (event) => {
  if (createClassSubmit.disabled) event.preventDefault();
});
createClassForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (createClassSubmit.disabled) return;

  const schoolId = $("create-class-school").value;
  const className = ($("create-class-name").value || "").trim();
  if (!schoolId) {
    createClassError.textContent = "请选择所属学校";
    createClassError.hidden = false;
    return;
  }
  if (!className) {
    createClassError.textContent = "请输入班级名称";
    createClassError.hidden = false;
    $("create-class-name").focus();
    return;
  }

  createClassError.hidden = true;
  createClassSubmit.disabled = true;
  createClassCancel.disabled = true;
  try {
    const data = await bridge.apiPost("classes/create", { school_id: schoolId, class_name: className });
    createClassDialog.close();
    showToast("班级已创建");
    await loadAll({ type: "class", id: data.class.class_id });
  } catch (e) {
    createClassError.textContent = "创建失败：" + e.message;
    createClassError.hidden = false;
  } finally {
    createClassSubmit.disabled = false;
    createClassCancel.disabled = false;
  }
});

// ------------------------------------------------------------------
// 图片识别导入
// ------------------------------------------------------------------

function updateRecognizeTarget() {
  const sc = classes.find((c) => c.class_id === currentClassId);
  const school = currentSchool();
  let text = "";
  if (recognizeKind === "schedule") {
    text = sc ? `识别结果将写入班级：${sc.display_name || sc.class_name}` : "请先选择班级";
  } else if (recognizeKind === "section_times") {
    text = school ? `识别结果将写入学校作息表：${school.name}` : "请先选择学校";
  } else {
    text = school ? `识别结果将写入学校校历：${school.name}` : "请先选择学校";
  }
  els.recognizeTarget.textContent = "🎯 " + text;
}

// 识别类型切换
document.querySelectorAll(".recognize-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".recognize-tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    recognizeKind = tab.dataset.kind;
    updateRecognizeTarget();
    resetRecognize();
  });
});

// 点击选择图片
els.recognizeDrop.addEventListener("click", () => els.recognizeFile.click());

// 拖拽上传
els.recognizeDrop.addEventListener("dragover", (e) => {
  e.preventDefault();
  els.recognizeDrop.classList.add("dragover");
});
els.recognizeDrop.addEventListener("dragleave", () => {
  els.recognizeDrop.classList.remove("dragover");
});
els.recognizeDrop.addEventListener("drop", (e) => {
  e.preventDefault();
  els.recognizeDrop.classList.remove("dragover");
  const file = e.dataTransfer.files && e.dataTransfer.files[0];
  if (file) readImageFile(file);
});

// 文件选择
els.recognizeFile.addEventListener("change", () => {
  const file = els.recognizeFile.files && els.recognizeFile.files[0];
  if (file) readImageFile(file);
});

function readImageFile(file) {
  if (!file.type.startsWith("image/")) {
    showToast("请选择图片文件", true);
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    const base64 = String(reader.result).split(",")[1];
    recognizeImageBase64 = base64;
    els.recognizeFilename.textContent = file.name;
    resetRecognize();
  };
  reader.readAsDataURL(file);
}

function resetRecognize() {
  recognizePendingData = null;
  els.recognizeResult.hidden = true;
  els.recognizeResult.innerHTML = "";
}

// 开始识别
els.btnRecognize.addEventListener("click", async () => {
  if (!recognizeImageBase64) {
    showToast("请先选择或拖入图片", true);
    return;
  }
  if (recognizeKind === "schedule" && !currentClassId) {
    showToast("请先在左侧选择班级", true);
    return;
  }
  if (recognizeKind !== "schedule" && !activeSchoolId()) {
    showToast("请先在左侧选择学校或班级", true);
    return;
  }

  els.btnRecognize.disabled = true;
  els.btnRecognize.textContent = "识别中…";

  try {
    let data;
    if (recognizeKind === "schedule") {
      data = await bridge.apiPost("recognize/schedule", {
        class_id: currentClassId,
        image_base64: recognizeImageBase64,
      });
    } else if (recognizeKind === "section_times") {
      data = await bridge.apiPost("recognize/section_times", {
        image_base64: recognizeImageBase64,
      });
    } else {
      data = await bridge.apiPost("recognize/calendar", {
        image_base64: recognizeImageBase64,
      });
    }

    if (recognizeKind === "schedule") {
      recognizePendingData = { kind: "schedule", lessons: data.lessons || [] };
      renderScheduleRecognizeResult(data.lessons || []);
    } else if (recognizeKind === "section_times") {
      recognizePendingData = { kind: "section_times", times: data.section_times || {} };
      renderSectionTimesRecognizeResult(data.section_times || {});
    } else {
      recognizePendingData = { kind: "calendar", calendar: data.calendar || {} };
      renderCalendarRecognizeResult(data.calendar || {});
    }
  } catch (e) {
    renderRecognizeError(e.message || "识别失败");
  } finally {
    els.btnRecognize.disabled = false;
    els.btnRecognize.textContent = "开始识别";
  }
});

function renderScheduleRecognizeResult(lessons) {
  els.recognizeResult.hidden = false;
  els.recognizeResult.innerHTML = "";

  const h = document.createElement("h3");
  h.textContent = `识别到 ${lessons.length} 节课，请确认后导入`;
  els.recognizeResult.appendChild(h);

  const summary = document.createElement("div");
  summary.className = "recognize-summary";
  summary.textContent = "确认无误请点击「确认导入」，将按星期写入当前班级课表。";
  els.recognizeResult.appendChild(summary);

  const list = document.createElement("div");
  list.className = "recognize-list";

  const weekdayNames = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
  const byDay = {};
  for (const l of lessons) {
    (byDay[l.weekday] = byDay[l.weekday] || []).push(l);
  }
  for (const wd of Object.keys(byDay).sort((a, b) => a - b)) {
    const dayLabel = document.createElement("div");
    dayLabel.className = "recognize-day";
    dayLabel.textContent = weekdayNames[Number(wd)];
    list.appendChild(dayLabel);
    for (const l of byDay[wd]) {
      const item = document.createElement("div");
      item.className = "recognize-item";
      const meta = [];
      meta.push(`${l.start_section}-${l.end_section}节`);
      if (l.location) meta.push(l.location);
      if (l.teacher) meta.push(l.teacher);
      if (l.weeks && l.weeks.length) meta.push(`${l.weeks.join(",")}周`);
      item.innerHTML = `
        <span class="ri-name">${escapeHtml(l.name)}</span>
        <span class="ri-meta">${escapeHtml(meta.join(" ｜ "))}</span>
      `;
      list.appendChild(item);
    }
  }
  els.recognizeResult.appendChild(list);

  const actions = document.createElement("div");
  actions.className = "form-actions";
  actions.style.gap = "8px";
  actions.innerHTML = `
    <button class="btn" id="btn-recognize-cancel">取消</button>
    <button class="btn btn-primary" id="btn-recognize-confirm">确认导入</button>
  `;
  els.recognizeResult.appendChild(actions);

  els.recognizeResult.querySelector("#btn-recognize-cancel").addEventListener("click", resetRecognize);
  els.recognizeResult.querySelector("#btn-recognize-confirm").addEventListener("click", confirmScheduleImport);
}

function renderSectionTimesRecognizeResult(times) {
  els.recognizeResult.hidden = false;
  els.recognizeResult.innerHTML = "";
  const school = currentSchool();
  const h = document.createElement("h3");
  const keys = Object.keys(times);
  h.textContent = `识别到 ${keys.length} 个节次时间，请确认后导入${school ? `「${school.name}」` : ""}`;
  els.recognizeResult.appendChild(h);

  const list = document.createElement("div");
  list.className = "recognize-list";
  for (const section of keys.sort((a, b) => a - b)) {
    const item = document.createElement("div");
    item.className = "recognize-item";
    item.innerHTML = `<span class="ri-name">第 ${section} 节</span><span class="ri-meta">${escapeHtml(times[section])}</span>`;
    list.appendChild(item);
  }
  els.recognizeResult.appendChild(list);

  const actions = document.createElement("div");
  actions.className = "form-actions";
  actions.style.gap = "8px";
  actions.innerHTML = `
    <button class="btn" id="btn-recognize-cancel">取消</button>
    <button class="btn btn-primary" id="btn-recognize-confirm">确认导入</button>
  `;
  els.recognizeResult.appendChild(actions);
  els.recognizeResult.querySelector("#btn-recognize-cancel").addEventListener("click", resetRecognize);
  els.recognizeResult.querySelector("#btn-recognize-confirm").addEventListener("click", confirmSectionTimesImport);
}

function renderCalendarRecognizeResult(calendar) {
  els.recognizeResult.hidden = false;
  els.recognizeResult.innerHTML = "";
  const school = currentSchool();
  const h = document.createElement("h3");
  h.textContent = "识别到校历信息" + (school ? `（将写入「${school.name}」）` : "");
  els.recognizeResult.appendChild(h);

  const list = document.createElement("div");
  list.className = "recognize-list";
  const recognizedStart = calendar.semester_start || calendar.unverified_semester_start;
  if (recognizedStart) {
    const item = document.createElement("div");
    item.className = "recognize-item";
    item.innerHTML = `<span class="ri-name">开学日期</span><span class="ri-meta">${escapeHtml(recognizedStart)}</span>`;
    list.appendChild(item);
  }
  if (calendar.semester_end) {
    const item = document.createElement("div");
    item.className = "recognize-item";
    item.innerHTML = `<span class="ri-name">学期结束</span><span class="ri-meta">${escapeHtml(calendar.semester_end)}</span>`;
    list.appendChild(item);
  }
  for (const note of calendar.notes || []) {
    const item = document.createElement("div");
    item.className = "recognize-item";
    item.innerHTML = `<span class="ri-name">备注</span><span class="ri-meta">${escapeHtml(note)}</span>`;
    list.appendChild(item);
  }
  els.recognizeResult.appendChild(list);

  const summary = document.createElement("div");
  summary.className = "recognize-summary";
  if (calendar.semester_start) {
    summary.textContent = "核对开学日期后，点击「确认保存校历」写入该学校校历。";
  } else {
    summary.textContent = recognizedStart
      ? "识别到的开学日期不完整或无效，请在该学校的校历中手动选择完整日期。"
      : "未识别到开学日期，可在该学校的校历中手动填写。";
  }
  els.recognizeResult.appendChild(summary);

  const actions = document.createElement("div");
  actions.className = "form-actions";
  actions.style.gap = "8px";
  actions.innerHTML = `<button class="btn" id="btn-recognize-done">关闭预览</button>`;
  els.recognizeResult.appendChild(actions);
  actions.querySelector("#btn-recognize-done").addEventListener("click", resetRecognize);
  if (calendar.semester_start) {
    const useDate = document.createElement("button");
    useDate.className = "btn btn-primary";
    useDate.textContent = "确认保存校历";
    useDate.addEventListener("click", confirmCalendarImport);
    actions.appendChild(useDate);
  }
}

function renderRecognizeError(msg) {
  els.recognizeResult.hidden = false;
  els.recognizeResult.innerHTML = "";
  const err = document.createElement("div");
  err.className = "recognize-error";
  err.textContent = "识别失败：" + msg;
  els.recognizeResult.appendChild(err);
}

// 确认导入课表（覆盖式写入对应星期）
async function confirmScheduleImport() {
  if (!recognizePendingData || !currentClassId) return;
  const lessons = recognizePendingData.lessons || [];

  const byDay = {};
  for (const l of lessons) {
    (byDay[l.weekday] = byDay[l.weekday] || []).push(l);
  }
  try {
    const data = await bridge.apiGet(`classes/${currentClassId}/schedule`);
    currentSchedule = data.schedule || {};
  } catch (e) {
    showToast("读取课表失败：" + e.message, true);
    return;
  }
  for (const wd of Object.keys(byDay)) {
    currentSchedule[wd] = byDay[wd];
  }
  try {
    await bridge.apiPost(`classes/${currentClassId}/schedule`, { schedule: currentSchedule });
    showToast("课表已导入");
    resetRecognize();
    await loadSchedule();
  } catch (e) {
    showToast("导入失败：" + e.message, true);
  }
}

// 确认导入作息时间（写入该学校作息表）
async function confirmSectionTimesImport() {
  if (!recognizePendingData) return;
  const schoolId = activeSchoolId();
  if (!schoolId) { showToast("请先选择学校", true); return; }
  const times = recognizePendingData.times || {};
  try {
    await bridge.apiPost(`schools/${schoolId}/section_times`, { section_times: times });
    showToast("作息时间已导入（该校所有班级生效）");
    resetRecognize();
    await loadAll(currentSelection());
  } catch (e) {
    showToast("导入失败：" + e.message, true);
  }
}

// 确认保存校历（写入该学校校历）
async function confirmCalendarImport() {
  if (!recognizePendingData || recognizePendingData.kind !== "calendar") return;
  const schoolId = activeSchoolId();
  if (!schoolId) { showToast("请先选择学校", true); return; }
  const cal = recognizePendingData.calendar || {};
  const payload = {};
  if (cal.semester_start) payload.semester_start = cal.semester_start;
  if (cal.semester_end) payload.semester_end = cal.semester_end;
  if (cal.notes && cal.notes.length) payload.calendar_notes = cal.notes;
  if (!Object.keys(payload).length) {
    showToast("没有可保存的校历信息", true);
    return;
  }
  try {
    await bridge.apiPost(`schools/${schoolId}/update`, payload);
    showToast("校历已保存");
    resetRecognize();
    await loadAll(currentSelection());
  } catch (e) {
    showToast("保存失败：" + e.message, true);
  }
}

// ------------------------------------------------------------------
// 广告库（每日课表底部广告位）
// ------------------------------------------------------------------

async function selectAds() {
  viewMode = "ads";
  currentSchoolId = null;
  currentClassId = null;
  renderTree();
  els.noSelection.hidden = true;
  els.schoolDetail.hidden = true;
  els.classDetail.hidden = true;
  els.adsDetail.hidden = false;
  els.adsPreviewResult.hidden = true;
  els.adsPreviewResult.innerHTML = "";
  resetAdForm();
  await loadAds();
}

$("btn-ads").addEventListener("click", () => selectAds());

async function loadAds() {
  try {
    const data = await bridge.apiGet("ads");
    ads = data.ads || [];
    els.adsGlobalStatus.textContent = data.enabled
      ? "当前状态：全局广告位已开启。每班可在班级设置里单独关闭；没有可用广告时不会展示广告行。"
      : "当前状态：全局广告位已关闭（请到 AstrBot 插件配置中开启「启用每日课表底部广告位」）。";
    renderAdList();
    renderAdScopeTarget(els.adScope.value === "all" ? "" : els.adScopeTarget.value);
  } catch (e) {
    showToast("加载广告库失败：" + e.message, true);
  }
}

function adScopeLabel(ad) {
  return ad.scope_name || "全部班级";
}

function adTimeLabel(ad) {
  if (!ad.start_date && !ad.end_date) return "长期有效";
  return `${ad.start_date || "不限"} ~ ${ad.end_date || "不限"}`;
}

function renderAdList() {
  els.adList.innerHTML = "";
  els.emptyAds.hidden = ads.length > 0;
  for (const ad of ads) {
    const card = document.createElement("div");
    card.className = "ad-card" + (ad.status === "paused" ? " paused" : "");
    const stats = ad.stats || { class_days: 0, days: 0 };
    const meta = [
      ad.category || "其他",
      `权重 ${ad.weight}`,
      `范围：${adScopeLabel(ad)}`,
      `有效期：${adTimeLabel(ad)}`,
      `展示：${stats.class_days} 班·天（${stats.days} 天）`,
    ];
    if (ad.report_count) meta.push(`投诉 ${ad.report_count} 次`);
    card.innerHTML = `
      <div class="ad-card-main">
        <div class="ad-card-line">📣 广告｜${escapeHtml(ad.content)}</div>
        <div class="ad-card-meta">${escapeHtml(meta.join(" ｜ "))}</div>
        ${ad.advertiser ? `<div class="ad-card-meta">广告主：${escapeHtml(ad.advertiser)}</div>` : ""}
        ${ad.review_note ? `<div class="ad-card-meta">审核备注：${escapeHtml(ad.review_note)}</div>` : ""}
      </div>
      <div class="ad-card-actions">
        <span class="ad-status ${ad.status === "active" ? "on" : "off"}">${ad.status === "active" ? "投放中" : "已暂停"}</span>
        <button class="btn" data-ad-action="edit">编辑</button>
        <button class="btn" data-ad-action="toggle">${ad.status === "active" ? "暂停" : "启用"}</button>
        <button class="btn" data-ad-action="report" title="收到投诉点一下，累计 3 次自动暂停">投诉+1</button>
        <button class="btn btn-danger" data-ad-action="delete">删除</button>
      </div>
    `;
    card.querySelectorAll("[data-ad-action]").forEach((btn) => {
      btn.addEventListener("click", () => handleAdAction(btn.dataset.adAction, ad));
    });
    els.adList.appendChild(card);
  }
}

async function handleAdAction(action, ad) {
  if (action === "edit") {
    fillAdForm(ad);
    return;
  }
  if (action === "toggle") {
    const next = ad.status === "active" ? "paused" : "active";
    try {
      await bridge.apiPost(`ads/${ad.ad_id}/update`, { status: next });
      showToast(next === "active" ? "广告已启用" : "广告已暂停");
      await loadAds();
    } catch (e) {
      showToast("操作失败：" + e.message, true);
    }
    return;
  }
  if (action === "report") {
    try {
      const data = await bridge.apiPost(`ads/${ad.ad_id}/report`, {});
      const paused = data && data.paused;
      showToast(paused ? "已记录投诉，累计达 3 次，该广告已自动暂停" : "已记录一次投诉（累计满 3 次自动暂停）");
      await loadAds();
    } catch (e) {
      showToast("记录失败：" + e.message, true);
    }
    return;
  }
  if (action === "delete") {
    if (!(await confirmDialog("确定删除这条广告吗？其曝光统计记录也会一并清除。", { title: "删除广告", okText: "删除", danger: true }))) return;
    try {
      await bridge.apiPost(`ads/${ad.ad_id}/delete`, {});
      if (editingAdId === ad.ad_id) resetAdForm();
      showToast("广告已删除");
      await loadAds();
    } catch (e) {
      showToast("删除失败：" + e.message, true);
    }
  }
}

function renderAdScopeTarget(preselect = "") {
  const scope = els.adScope.value;
  const label = els.adScopeTargetLabel;
  if (scope === "all") {
    label.hidden = true;
    els.adScopeTarget.innerHTML = "";
    return;
  }
  label.hidden = false;
  const options = scope === "school"
    ? schools.map((s) => ({ value: s.school_id, label: s.name || "未命名学校" }))
    : classes.map((c) => ({ value: c.class_id, label: c.display_name || c.class_name || c.class_id }));
  els.adScopeTarget.innerHTML = "";
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = scope === "school" ? "请选择学校" : "请选择班级";
  els.adScopeTarget.appendChild(placeholder);
  for (const o of options) {
    const opt = document.createElement("option");
    opt.value = o.value;
    opt.textContent = o.label;
    els.adScopeTarget.appendChild(opt);
  }
  if (preselect && options.some((o) => o.value === preselect)) {
    els.adScopeTarget.value = preselect;
  }
}

els.adScope.addEventListener("change", () => renderAdScopeTarget());

function fillAdForm(ad) {
  editingAdId = ad.ad_id;
  els.adFormTitle.textContent = "编辑广告";
  els.adContent.value = ad.content || "";
  els.adAdvertiser.value = ad.advertiser || "";
  const categories = [...els.adCategory.options].map((o) => o.value);
  els.adCategory.value = categories.includes(ad.category) ? ad.category : "其他";
  els.adWeight.value = ad.weight || 1;
  els.adStartDate.value = ad.start_date || "";
  els.adEndDate.value = ad.end_date || "";
  els.adScope.value = ad.scope || "all";
  els.adReviewNote.value = ad.review_note || "";
  renderAdScopeTarget(ad.scope_id || "");
  els.btnSaveAd.textContent = "保存修改";
  els.adContent.scrollIntoView({ block: "center" });
}

function resetAdForm() {
  editingAdId = null;
  els.adFormTitle.textContent = "新增广告";
  els.adContent.value = "";
  els.adAdvertiser.value = "";
  els.adCategory.value = "其他";
  els.adWeight.value = 1;
  els.adStartDate.value = "";
  els.adEndDate.value = "";
  els.adScope.value = "all";
  els.adReviewNote.value = "";
  renderAdScopeTarget();
  els.btnSaveAd.textContent = "保存广告";
}

els.btnAdReset.addEventListener("click", () => resetAdForm());

els.btnSaveAd.addEventListener("click", async () => {
  const content = els.adContent.value.trim();
  if (!content) {
    showToast("请输入广告文案", true);
    return;
  }
  const scope = els.adScope.value;
  const payload = {
    content,
    advertiser: els.adAdvertiser.value.trim(),
    category: els.adCategory.value,
    weight: Number(els.adWeight.value) || 1,
    start_date: els.adStartDate.value,
    end_date: els.adEndDate.value,
    scope,
    scope_id: scope === "all" ? "" : els.adScopeTarget.value,
    review_note: els.adReviewNote.value.trim(),
  };
  if (scope !== "all" && !payload.scope_id) {
    showToast(scope === "school" ? "请选择投放的学校" : "请选择投放的班级", true);
    return;
  }
  const wasEditing = Boolean(editingAdId);
  try {
    if (wasEditing) {
      await bridge.apiPost(`ads/${editingAdId}/update`, payload);
    } else {
      await bridge.apiPost("ads/create", payload);
    }
    showToast(wasEditing ? "广告已更新" : "广告已添加");
    resetAdForm();
    await loadAds();
  } catch (e) {
    showToast("保存失败：" + e.message, true);
  }
});

$("btn-ads-preview").addEventListener("click", async () => {
  try {
    const data = await bridge.apiPost("ads/preview", {});
    renderAdPreview(data);
  } catch (e) {
    showToast("预览失败：" + e.message, true);
  }
});

function renderAdPreview(data) {
  els.adsPreviewResult.hidden = false;
  els.adsPreviewResult.innerHTML = "";
  const title = document.createElement("div");
  title.className = "ad-preview-title";
  title.textContent = `今日推送（${data.date || ""}）各班级将展示的广告：`;
  els.adsPreviewResult.appendChild(title);

  const items = data.items || [];
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "ad-preview-item";
    empty.textContent = "还没有班级，无法预览";
    els.adsPreviewResult.appendChild(empty);
    return;
  }
  for (const item of items) {
    const row = document.createElement("div");
    row.className = "ad-preview-item";
    if (item.line) {
      row.innerHTML = `
        <span class="ad-preview-class">${escapeHtml(item.class_name)}</span>
        <span class="ad-preview-line">${escapeHtml(item.line)}</span>
      `;
    } else {
      row.innerHTML = `
        <span class="ad-preview-class">${escapeHtml(item.class_name)}</span>
        <span class="ad-preview-none">不展示广告（${escapeHtml(item.reason || "无可用广告")}）</span>
      `;
    }
    els.adsPreviewResult.appendChild(row);
  }
  els.adsPreviewResult.scrollIntoView({ block: "nearest" });
}

// ------------------------------------------------------------------
// 测试推送
// ------------------------------------------------------------------

function resetTestPush() {
  els.testKind.value = "daily";
  els.testDateMode.value = "";
  els.testDate.value = "";
  els.testIncludeAd.value = "";
  els.testTarget.value = "class";
  els.testCustomUmo.value = "";
  els.testPushResult.hidden = true;
  els.testPushResult.replaceChildren();
  updateTestPushForm();
}

function updateTestPushForm() {
  els.testDateLabel.hidden = els.testDateMode.value !== "custom";
  els.testIncludeAdLabel.hidden = els.testKind.value !== "daily";
  els.testCustomUmoLabel.hidden = els.testTarget.value !== "custom";

  const sc = classes.find((c) => c.class_id === currentClassId);
  const groupCount = sc && sc.group_umo ? 1 : 0;
  const privateCount = sc && Array.isArray(sc.private_umos) ? sc.private_umos.length : 0;
  const total = groupCount + privateCount;
  if (els.testTarget.value === "custom") {
    els.testTargetSummary.textContent = "只发送到下方填写的测试会话，不影响本班已配置的接收人。";
  } else if (total > 0) {
    els.testTargetSummary.textContent = `将发送给本班已配置的 ${total} 个接收会话（群聊 ${groupCount} 个、私聊 ${privateCount} 个）。`;
  } else {
    els.testTargetSummary.textContent = "本班还没有配置接收会话：请先绑定群聊或填写私聊 UMO，或改用「指定测试会话」。";
  }
}

for (const id of ["test-kind", "test-date-mode", "test-include-ad", "test-target"]) {
  $(id).addEventListener("change", updateTestPushForm);
}

async function buildTestPushPayload() {
  const payload = {
    class_id: currentClassId,
    kind: els.testKind.value,
    target: els.testTarget.value,
  };
  const mode = els.testDateMode.value;
  if (mode === "custom") {
    if (!els.testDate.value) throw new Error("请选择自定义日期");
    payload.date = els.testDate.value;
  } else if (mode !== "") {
    payload.advance_days = Number(mode);
  }
  if (els.testKind.value === "daily" && els.testIncludeAd.value !== "") {
    payload.include_ad = els.testIncludeAd.value === "true";
  }
  if (els.testTarget.value === "custom") {
    const umo = els.testCustomUmo.value.trim();
    if (!umo) throw new Error("请填写测试会话 UMO");
    payload.custom_umo = umo;
  }
  return payload;
}

function renderTestPushResult(data, sent) {
  const box = els.testPushResult;
  box.hidden = false;
  box.replaceChildren();

  const title = document.createElement("div");
  title.className = "test-msg-title";
  title.textContent = `${sent ? "发送结果" : "消息预览"} · ${data.kind_label || ""} · ${data.date || ""}`;
  box.appendChild(title);

  const bubble = document.createElement("pre");
  bubble.className = "test-msg-bubble";
  bubble.textContent = data.text || "";
  box.appendChild(bubble);

  const recipients = data.recipients || [];
  const meta = document.createElement("div");
  meta.className = "test-msg-meta";
  meta.textContent = recipients.length
    ? `接收会话（${recipients.length}）：${recipients.map((r) => `${r.role_label || r.role} ${r.umo}`).join("；")}`
    : "接收会话：无";
  box.appendChild(meta);

  for (const notice of data.notices || []) {
    const item = document.createElement("div");
    item.className = "test-msg-notice";
    item.textContent = `ℹ️ ${notice}`;
    box.appendChild(item);
  }

  if (sent && Array.isArray(data.results)) {
    const list = document.createElement("ul");
    list.className = "test-send-results";
    for (const r of data.results) {
      const li = document.createElement("li");
      li.className = r.ok ? "ok" : "fail";
      li.textContent = r.ok
        ? `✅ ${r.role_label || r.role} ${r.umo} 发送成功`
        : `❌ ${r.role_label || r.role} ${r.umo} 发送失败：${r.error || "未知错误"}`;
      list.appendChild(li);
    }
    box.appendChild(list);
  }
  box.scrollIntoView({ block: "nearest" });
}

$("btn-test-preview").addEventListener("click", async () => {
  if (!currentClassId) return;
  try {
    const payload = await buildTestPushPayload();
    const data = await bridge.apiPost("test/preview", payload);
    renderTestPushResult(data, false);
  } catch (e) {
    showToast("预览失败：" + e.message, true);
  }
});

$("btn-test-send").addEventListener("click", async () => {
  if (!currentClassId) return;
  const btn = $("btn-test-send");
  if (btn.disabled) return;

  let payload;
  try {
    payload = await buildTestPushPayload();
  } catch (e) {
    showToast(e.message, true);
    return;
  }

  btn.disabled = true;
  btn.textContent = "发送中…";
  try {
    // 发送前先取一次预览，确认框里展示的就是即将发出的内容
    const preview = await bridge.apiPost("test/preview", payload);
    renderTestPushResult(preview, false);
    const recipients = preview.recipients || [];
    const lines = recipients.map((r) => `· ${r.role_label || r.role} ${r.umo}`).join("\n");
    const ok = await confirmDialog(`将把这条测试消息真实发送给以下 ${recipients.length} 个会话：\n${lines}\n\n确认发送？`, { title: "发送测试消息", okText: "确认发送" });
    if (!ok) return;

    const data = await bridge.apiPost("test/send", payload);
    renderTestPushResult(data, true);
    if (data.sent) {
      showToast(`测试推送完成：成功 ${data.sent_count} 个，失败 ${data.failed_count} 个`, data.failed_count > 0);
    } else {
      showToast("测试推送失败：没有任何会话收到消息", true);
    }
  } catch (e) {
    showToast("发送失败：" + e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "🚀 发送测试";
  }
});

// ------------------------------------------------------------------
// 初始化
// ------------------------------------------------------------------

async function init() {
  try {
    await bridge.ready();
  } catch (e) {
    // bridge 未就绪时静默等待
  }
  await loadAll();
}

init();
