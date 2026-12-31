// 课表管理页面前端逻辑
// 通过 window.AstrBotPluginView bridge 与插件后端 Web API 通信。

const bridge = window.AstrBotPluginView;

// 当前状态
let classes = [];
let currentClassId = null;
let currentSchedule = {};   // { weekday: [lessons] }
let currentSectionTimes = {};
let currentWeekday = 0;

// 图片识别状态
let recognizeKind = "schedule";  // schedule | section_times | calendar
let recognizeImageBase64 = null;
let recognizePendingData = null;  // 识别后待确认的数据

// DOM 引用
const $ = (id) => document.getElementById(id);

const els = {
  classList: $("class-list"),
  emptyClass: $("empty-class"),
  noSelection: $("no-selection"),
  classDetail: $("class-detail"),
  classTitle: $("class-title"),
  fieldSchool: $("field-school"),
  fieldClassname: $("field-classname"),
  fieldEnablePush: $("field-enable-push"),
  fieldGroupUmo: $("field-group-umo"),
  fieldGroupId: $("field-group-id"),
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
  sectionTimes: $("section-times"),
  importModal: $("import-modal"),
  importText: $("import-text"),
  toast: $("toast"),
  recognizeDrop: $("recognize-drop"),
  recognizeFile: $("recognize-file"),
  recognizeFilename: $("recognize-filename"),
  recognizeResult: $("recognize-result"),
  btnRecognize: $("btn-recognize"),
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

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// ------------------------------------------------------------------
// 数据加载
// ------------------------------------------------------------------

async function loadClasses(selectId = null) {
  try {
    const data = await bridge.apiGet("classes");
    classes = data.classes || [];
    renderClassList();
    if (selectId) {
      selectClass(selectId);
    } else if (classes.length && !currentClassId) {
      selectClass(classes[0].class_id);
    } else if (!classes.length) {
      currentClassId = null;
      els.noSelection.hidden = false;
      els.classDetail.hidden = true;
    }
  } catch (e) {
    showToast("加载班级失败：" + e.message, true);
  }
}

function renderClassList() {
  els.classList.innerHTML = "";
  if (!classes.length) {
    els.emptyClass.hidden = false;
    return;
  }
  els.emptyClass.hidden = true;
  for (const sc of classes) {
    const li = document.createElement("li");
    li.textContent = sc.display_name || sc.class_name || sc.school || sc.class_id;
    li.dataset.id = sc.class_id;
    if (sc.class_id === currentClassId) li.classList.add("active");
    li.addEventListener("click", () => selectClass(sc.class_id));
    els.classList.appendChild(li);
  }
}

async function selectClass(classId) {
  currentClassId = classId;
  renderClassList();
  const sc = classes.find((c) => c.class_id === classId);
  if (!sc) return;

  els.noSelection.hidden = true;
  els.classDetail.hidden = false;
  els.classTitle.textContent = sc.display_name || "班级";

  // 填充班级设置
  els.fieldSchool.value = sc.school || "";
  els.fieldClassname.value = sc.class_name || "";
  els.fieldEnablePush.checked = sc.enable_push !== false;
  els.fieldGroupUmo.value = sc.group_umo || "";
  els.fieldGroupId.value = sc.group_id || "";
  els.fieldPushHour.value = sc.push_hour ?? "";
  els.fieldPushMinute.value = sc.push_minute ?? "";
  els.fieldAdvanceDays.value = sc.advance_days ?? "";
  els.fieldReminderMinutes.value = sc.class_reminder_minutes ?? "";

  await loadSchedule();
  await loadSectionTimes();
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

async function loadSectionTimes() {
  if (!currentClassId) return;
  try {
    const data = await bridge.apiGet(`classes/${currentClassId}/section_times`);
    currentSectionTimes = data.section_times || {};
    renderSectionTimes();
  } catch (e) {
    showToast("加载节次时间失败：" + e.message, true);
  }
}

// ------------------------------------------------------------------
// 渲染
// ------------------------------------------------------------------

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
    meta.push(`第${l.start_section}-${l.end_section}节`);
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

function renderSectionTimes() {
  els.sectionTimes.innerHTML = "";
  const entries = Object.entries(currentSectionTimes).sort((a, b) => Number(a[0]) - Number(b[0]));
  for (const [section, time] of entries) {
    const div = document.createElement("div");
    div.className = "section-time-item";
    div.innerHTML = `
      <label>第${section}节</label>
      <input type="text" value="${escapeHtml(time)}" data-section="${section}" placeholder="08:00-08:45" />
    `;
    div.querySelector("input").addEventListener("change", async (e) => {
      await saveSectionTime(section, e.target.value);
    });
    els.sectionTimes.appendChild(div);
  }
}

// ------------------------------------------------------------------
// 事件处理
// ------------------------------------------------------------------

// 切换星期
els.weekdaySelect.addEventListener("change", () => {
  currentWeekday = Number(els.weekdaySelect.value);
  renderLessons();
});

// 新建班级
$("btn-add-class").addEventListener("click", async () => {
  const school = prompt("学校名称（如：清华大学）：");
  if (school === null) return;
  const className = prompt("班级名称（如：计算机1班）：");
  if (className === null) return;
  if (!school.trim() && !className.trim()) {
    showToast("学校名和班级名不能同时为空", true);
    return;
  }
  try {
    const data = await bridge.apiPost("classes/create", { school, class_name: className });
    showToast("班级已创建");
    await loadClasses(data.class.class_id);
  } catch (e) {
    showToast("创建失败：" + e.message, true);
  }
});

// 保存班级设置
$("btn-save-class").addEventListener("click", async () => {
  if (!currentClassId) return;
  const payload = {
    school: els.fieldSchool.value,
    class_name: els.fieldClassname.value,
    enable_push: els.fieldEnablePush.checked,
    group_umo: els.fieldGroupUmo.value.trim(),
    group_id: els.fieldGroupId.value.trim(),
    push_hour: els.fieldPushHour.value === "" ? null : Number(els.fieldPushHour.value),
    push_minute: els.fieldPushMinute.value === "" ? null : Number(els.fieldPushMinute.value),
    advance_days: els.fieldAdvanceDays.value === "" ? null : Number(els.fieldAdvanceDays.value),
    class_reminder_minutes: els.fieldReminderMinutes.value === "" ? null : Number(els.fieldReminderMinutes.value),
  };
  try {
    await bridge.apiPost(`classes/${currentClassId}/update`, payload);
    showToast("班级设置已保存");
    await loadClasses(currentClassId);
  } catch (e) {
    showToast("保存失败：" + e.message, true);
  }
});

// 删除班级
$("btn-delete-class").addEventListener("click", async () => {
  if (!currentClassId) return;
  if (!confirm("确定删除该班级及其全部课表数据吗？此操作不可恢复。")) return;
  try {
    await bridge.apiPost(`classes/${currentClassId}/delete`, {});
    showToast("班级已删除");
    currentClassId = null;
    await loadClasses();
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

  // 更新本地数据并保存
  const key = String(currentWeekday);
  currentSchedule[key] = currentSchedule[key] || [];
  currentSchedule[key].push(lesson);
  currentSchedule[key].sort((a, b) => a.start_section - b.start_section);

  try {
    await bridge.apiPost(`classes/${currentClassId}/schedule`, { schedule: currentSchedule });
    renderLessons();
    // 清空表单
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

// 保存节次时间
async function saveSectionTime(section, time) {
  if (!/^\d{1,2}:\d{2}-\d{1,2}:\d{2}$/.test(time)) {
    showToast("时间段格式应为 08:00-08:45", true);
    await loadSectionTimes();
    return;
  }
  currentSectionTimes[section] = time;
  try {
    await bridge.apiPost(`classes/${currentClassId}/section_times`, { section_times: currentSectionTimes });
    showToast("节次时间已保存");
  } catch (e) {
    showToast("保存失败：" + e.message, true);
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
// 图片识别导入
// ------------------------------------------------------------------

// 识别类型切换
document.querySelectorAll(".recognize-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".recognize-tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    recognizeKind = tab.dataset.kind;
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
    // 去掉 data:image/...;base64, 前缀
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
  if (recognizeKind !== "calendar" && !currentClassId) {
    showToast("请先在左侧选择班级", true);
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
  const h = document.createElement("h3");
  const keys = Object.keys(times);
  h.textContent = `识别到 ${keys.length} 个节次时间，请确认后导入`;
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
  const h = document.createElement("h3");
  h.textContent = "识别到校历信息";
  els.recognizeResult.appendChild(h);

  const list = document.createElement("div");
  list.className = "recognize-list";
  if (calendar.semester_start) {
    const item = document.createElement("div");
    item.className = "recognize-item";
    item.innerHTML = `<span class="ri-name">开学日期</span><span class="ri-meta">${escapeHtml(calendar.semester_start)}</span>`;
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
  summary.textContent = "开学日期已保存到全局配置（用于计算教学周）。";
  els.recognizeResult.appendChild(summary);

  const actions = document.createElement("div");
  actions.className = "form-actions";
  actions.innerHTML = `<button class="btn" id="btn-recognize-done">完成</button>`;
  els.recognizeResult.appendChild(actions);
  els.recognizeResult.querySelector("#btn-recognize-done").addEventListener("click", resetRecognize);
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

  // 构造按星期的 schedule 结构，并与现有课表合并（识别结果覆盖对应星期）
  const byDay = {};
  for (const l of lessons) {
    (byDay[l.weekday] = byDay[l.weekday] || []).push(l);
  }
  // 先拉取最新课表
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

// 确认导入作息时间
async function confirmSectionTimesImport() {
  if (!recognizePendingData || !currentClassId) return;
  const times = recognizePendingData.times || {};
  try {
    await bridge.apiPost(`classes/${currentClassId}/section_times`, { section_times: times });
    showToast("节次时间已导入");
    resetRecognize();
    await loadSectionTimes();
  } catch (e) {
    showToast("导入失败：" + e.message, true);
  }
}

// ------------------------------------------------------------------
// 初始化
// ------------------------------------------------------------------

async function init() {
  try {
    await bridge.ready();
  } catch (e) {
    // bridge 未就绪时静默等待
  }
  await loadClasses();
}

init();
