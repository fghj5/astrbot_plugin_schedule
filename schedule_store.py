"""课表数据模型与持久化存储（学校 → 班级 两级结构）。

本模块负责课表数据的结构定义、读写与查询，是插件的数据层。

数据结构设计：
- **学校（School）**：独立的一份校历（开学日期、学期结束、备注）和一份作息表
  （节次 → 时间映射）。拥有唯一 ``school_id``。
- **班级（SchoolClass）**：隶属于某个学校（``school_id``），拥有一套独立的课表
  与推送配置（绑定的群聊、私聊名单、推送时间等，可覆盖全局默认）。
- 课表数据按班级存储。

持久化采用 AstrBot 原生的插件键值存储（``PluginKVStoreMixin`` 提供的
``put_kv_data`` / ``get_kv_data``），数据保存在框架的 ``data`` 目录下，
更新/重装插件时不会丢失。

向后兼容：旧版本（v1.0 / v1.1）只有「班级」一条线，节次时间按班级存、
开学日期存在全局配置。首次加载时若发现没有 ``schools`` 数据，会自动按班级
的学校名聚合生成学校，并把旧的班级节次时间、全局开学日期迁移到学校上。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field, asdict, replace
from typing import Any, Dict, List, Optional

logger = logging.getLogger("astrbot_plugin_schedule")

# 星期索引 -> 中文名。0 表示周一，与 Python datetime.weekday() 对齐。
WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 默认的节次 -> 时间映射（上午 4 节、下午 4 节、晚上 2 节），可被用户覆盖。
DEFAULT_SECTION_TIMES: Dict[int, str] = {
    1: "08:00-08:45",
    2: "08:55-09:40",
    3: "10:00-10:45",
    4: "10:55-11:40",
    5: "14:00-14:45",
    6: "14:55-15:40",
    7: "16:00-16:45",
    8: "16:55-17:40",
    9: "19:00-19:45",
    10: "19:55-20:40",
}


@dataclass
class Lesson:
    """单节课程。

    Attributes:
        name: 课程名称，如「高等数学」。
        start_section: 起始节次，如 1 表示第 1 节。
        end_section: 结束节次，如 2 表示第 2 节。
        teacher: 授课教师，可选。
        location: 上课地点，如「一教 301」。
        weeks: 上课周次列表，如 [1,2,3,4]；空列表表示全学期每周都上。
        note: 备注，可选。
    """

    name: str
    start_section: int = 1
    end_section: int = 1
    teacher: str = ""
    location: str = ""
    weeks: List[int] = field(default_factory=list)
    note: str = ""

    def sections_label(self) -> str:
        """返回节次标签，如「第1-2节」或「第3节」。"""
        if self.start_section == self.end_section:
            return f"第{self.start_section}节"
        return f"第{self.start_section}-{self.end_section}节"

    def time_label(self, section_times: Dict[int, str]) -> str:
        """根据节次映射返回上课时间段，如「08:00-09:40」。"""
        start = section_times.get(self.start_section)
        end = section_times.get(self.end_section)
        if start and end:
            return f"{start.split('-')[0]}-{end.split('-')[1]}"
        return ""

    def start_time(self, section_times: Dict[int, str]) -> Optional[str]:
        """返回该节课的开始时间「HH:MM」，无节次时间返回 None。"""
        start = section_times.get(self.start_section)
        if not start:
            return None
        return start.split("-")[0].strip()

    def weeks_label(self) -> str:
        """返回周次标签，如「1-8周」或「全学期」。"""
        if not self.weeks:
            return "全学期"
        weeks = sorted(self.weeks)
        ranges: List[str] = []
        start = prev = weeks[0]
        for w in weeks[1:]:
            if w == prev + 1:
                prev = w
            else:
                ranges.append(f"{start}-{prev}" if start != prev else str(start))
                start = prev = w
        ranges.append(f"{start}-{prev}" if start != prev else str(start))
        return ",".join(ranges) + "周"

    def in_week(self, week: int) -> bool:
        """判断该课程在指定周次是否上课。"""
        if not self.weeks:
            return True
        return week in self.weeks


@dataclass
class School:
    """一个学校，拥有一份独立校历与一份作息时间表。

    Attributes:
        school_id: 学校唯一 ID。
        name: 学校名称。
        semester_start: 开学日期（YYYY-MM-DD），用于计算教学周。
        semester_end: 学期结束日期（YYYY-MM-DD），可选。
        calendar_notes: 校历备注（放假、调休等重要日期说明）。
        section_times: 节次 -> 时间段 映射（学校统一作息表）。
    """

    school_id: str
    name: str = ""
    semester_start: str = ""
    semester_end: str = ""
    calendar_notes: List[str] = field(default_factory=list)
    section_times: Dict[int, str] = field(default_factory=lambda: dict(DEFAULT_SECTION_TIMES))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "School":
        times = dict(DEFAULT_SECTION_TIMES)
        raw_times = data.get("section_times")
        if isinstance(raw_times, dict):
            for k, v in raw_times.items():
                try:
                    times[int(k)] = str(v)
                except (TypeError, ValueError):
                    continue
        raw_notes = data.get("calendar_notes")
        notes = [str(n).strip() for n in raw_notes if str(n).strip()] if isinstance(raw_notes, list) else []
        return cls(
            school_id=str(data.get("school_id", "")),
            name=str(data.get("name", "") or ""),
            semester_start=str(data.get("semester_start", "") or ""),
            semester_end=str(data.get("semester_end", "") or ""),
            calendar_notes=notes,
            section_times=times,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "school_id": self.school_id,
            "name": self.name,
            "semester_start": self.semester_start,
            "semester_end": self.semester_end,
            "calendar_notes": list(self.calendar_notes),
            "section_times": {str(k): v for k, v in sorted(self.section_times.items())},
        }


@dataclass
class SchoolClass:
    """一个班级，隶属于某个学校，拥有一套独立的课表与推送配置。

    群聊绑定：一个班级绑定一个群聊（一对一）。``group_umo`` 为绑定的
    群聊会话 UMO 字符串（格式 ``平台:消息类型:会话ID``），``group_id``
    为纯群号（便于展示）。未绑定时两者为空。
    """

    class_id: str
    school_id: str = ""
    school: str = ""
    class_name: str = ""
    group_umo: str = ""
    group_id: str = ""
    push_hour: Optional[int] = None
    push_minute: Optional[int] = None
    advance_days: Optional[int] = None
    class_reminder_minutes: Optional[int] = None
    enable_push: bool = True
    private_umos: List[str] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        """返回展示名，如「XX大学 · 计算机1班」。"""
        if self.school and self.class_name:
            return f"{self.school} · {self.class_name}"
        return self.school or self.class_name or self.class_id

    @property
    def bound_group(self) -> str:
        """返回绑定群聊的可读描述，未绑定返回空串。"""
        return self.group_id or self.group_umo

    def push_recipients(self) -> list[str]:
        return list(dict.fromkeys(umo for umo in [self.group_umo, *self.private_umos] if umo))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SchoolClass":
        # 兼容旧版 push_sessions 字段：迁移到单一 group_umo。
        group_umo = data.get("group_umo", "")
        if not group_umo:
            legacy = data.get("push_sessions") or []
            group_umo = legacy[0] if isinstance(legacy, list) and legacy else ""
        return cls(
            class_id=str(data.get("class_id", "")),
            school_id=str(data.get("school_id", "") or ""),
            school=data.get("school", ""),
            class_name=data.get("class_name", ""),
            group_umo=str(group_umo or ""),
            group_id=str(data.get("group_id", "")),
            push_hour=data.get("push_hour"),
            push_minute=data.get("push_minute"),
            advance_days=data.get("advance_days"),
            class_reminder_minutes=data.get("class_reminder_minutes"),
            enable_push=data.get("enable_push", True),
            private_umos=data.get("private_umos") or [],
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ScheduleStore:
    """多学校多班级课表数据仓库。

    持久化结构（均存于 kv 存储）：
    - ``schools``: 学校列表，每项含名称、校历（学期起止/备注）、作息表
    - ``classes``: 班级列表 ``[{class_id, school_id, school, class_name, ...}, ...]``
    - ``schedule:<class_id>``: 某班的课表 ``{ "<weekday>": [课程, ...] }``
    """

    KEY_CLASSES = "classes"
    KEY_SCHOOLS = "schools"
    PREFIX_SCHEDULE = "schedule:"
    # 旧版（v1.0/v1.1）按班级存的节次时间 key 前缀，仅用于一次性迁移。
    PREFIX_LEGACY_SECTION_TIMES = "section_times:"

    def __init__(self, plugin):
        """plugin: Star 实例，提供 get_kv_data / put_kv_data。"""
        self._plugin = plugin
        self._schools: Dict[str, School] = {}
        self._classes: Dict[str, SchoolClass] = {}
        self._schedules: Dict[str, Dict[int, List[Dict[str, Any]]]] = {}
        self._loaded = False

    # ------------------------------------------------------------------
    # 加载 / 保存
    # ------------------------------------------------------------------

    async def ensure_loaded(self) -> None:
        """首次使用时异步加载全部数据（惰性加载 + 旧数据迁移）。"""
        if self._loaded:
            return
        self._loaded = True
        try:
            # 1. 加载班级
            raw_classes = await self._plugin.get_kv_data(self.KEY_CLASSES, None)
            for item in raw_classes if isinstance(raw_classes, list) else []:
                if not isinstance(item, dict):
                    continue
                sc = SchoolClass.from_dict(item)
                if sc.class_id:
                    self._classes[sc.class_id] = sc

            # 2. 加载学校（若不存在则标记需要迁移）
            raw_schools = await self._plugin.get_kv_data(self.KEY_SCHOOLS, None)
            has_schools = isinstance(raw_schools, list)
            if has_schools:
                for item in raw_schools:
                    if not isinstance(item, dict):
                        continue
                    school = School.from_dict(item)
                    if school.school_id:
                        self._schools[school.school_id] = school

            # 3. 加载每个班级的课表
            for class_id in self._classes:
                await self._load_schedule(class_id)

            # 4. 旧数据迁移 / 兜底：确保每个班级都挂在一个有效学校上
            await self._ensure_schools(legacy=not has_schools)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[课表助手] 加载数据失败: {e}")

    async def _ensure_schools(self, legacy: bool) -> None:
        """确保每个班级都有有效 school_id；必要时从旧数据聚合出学校。"""
        changed = False
        by_name = {s.name: s for s in self._schools.values()}

        for sc in self._classes.values():
            if sc.school_id and sc.school_id in self._schools:
                # 同步展示用学校名
                school = self._schools[sc.school_id]
                if school.name and sc.school != school.name:
                    sc.school = school.name
                    changed = True
                continue

            name = (sc.school or "").strip() or "未命名学校"
            school = by_name.get(name)
            if school is None:
                school = School(school_id=uuid.uuid4().hex[:12], name=name)
                self._schools[school.school_id] = school
                by_name[name] = school
            sc.school_id = school.school_id
            sc.school = school.name
            changed = True

            # 迁移旧版按班级存的节次时间到学校
            old_times = await self._plugin.get_kv_data(
                self.PREFIX_LEGACY_SECTION_TIMES + sc.class_id, None
            )
            if isinstance(old_times, dict) and old_times:
                migrated = dict(DEFAULT_SECTION_TIMES)
                for k, v in old_times.items():
                    try:
                        migrated[int(k)] = str(v)
                    except (TypeError, ValueError):
                        continue
                school.section_times = migrated

        # 旧版全局开学日期（config.semester_start）迁移到没有校历的学校
        if legacy:
            config = getattr(self._plugin, "config", None)
            legacy_start = str(config.get("semester_start", "") or "") if config is not None else ""
            if legacy_start:
                for school in self._schools.values():
                    if not school.semester_start:
                        school.semester_start = legacy_start

        if legacy or changed:
            await self.save_schools()
            await self.save()

    async def _load_schedule(self, class_id: str) -> None:
        raw_sched = await self._plugin.get_kv_data(self.PREFIX_SCHEDULE + class_id, None)
        sched: Dict[int, List[Dict[str, Any]]] = {}
        if isinstance(raw_sched, dict):
            for key, lessons in raw_sched.items():
                try:
                    weekday = int(key)
                except (TypeError, ValueError):
                    continue
                sched[weekday] = self._normalize_lessons(lessons)
        self._schedules[class_id] = sched

    async def save(self) -> None:
        """保存班级列表（课表在修改时单独保存）。"""
        try:
            data = [c.to_dict() for c in self._classes.values()]
            await self._plugin.put_kv_data(self.KEY_CLASSES, data)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[课表助手] 保存班级列表失败: {e}")

    async def save_schools(self) -> None:
        """保存学校列表（含校历、作息表）。"""
        try:
            data = [s.to_dict() for s in self._schools.values()]
            await self._plugin.put_kv_data(self.KEY_SCHOOLS, data)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[课表助手] 保存学校列表失败: {e}")

    async def save_schedule(self, class_id: str) -> None:
        try:
            await self._plugin.put_kv_data(
                self.PREFIX_SCHEDULE + class_id, self._schedules.get(class_id, {})
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[课表助手] 保存课表失败: {e}")

    @staticmethod
    def _normalize_lessons(lessons: Any) -> List[Dict[str, Any]]:
        if not isinstance(lessons, list):
            return []
        return [item for item in lessons if isinstance(item, dict) and item.get("name")]

    # ------------------------------------------------------------------
    # 学校管理
    # ------------------------------------------------------------------

    def list_schools(self) -> List[School]:
        return list(self._schools.values())

    def get_school(self, school_id: str) -> Optional[School]:
        return self._schools.get(school_id)

    def find_school(self, keyword: str) -> Optional[School]:
        """按学校名 / ID 模糊查找学校，找不到返回 None。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return None
        for s in self._schools.values():
            if keyword == s.school_id or keyword in s.name:
                return s
        return None

    def list_classes_of_school(self, school_id: str) -> List[SchoolClass]:
        return [c for c in self._classes.values() if c.school_id == school_id]

    def class_count(self, school_id: str) -> int:
        return sum(1 for c in self._classes.values() if c.school_id == school_id)

    async def add_school(self, name: str) -> School:
        school = School(school_id=uuid.uuid4().hex[:12], name=name.strip())
        self._schools[school.school_id] = school
        await self.save_schools()
        return school

    async def update_school(self, school_id: str, **fields) -> Optional[School]:
        """更新学校信息（name / semester_start / semester_end / calendar_notes）。"""
        school = self._schools.get(school_id)
        if school is None:
            return None
        allowed = {"name", "semester_start", "semester_end", "calendar_notes"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        updated = replace(school, **clean)
        self._schools[school_id] = updated
        # 学校改名时同步班级上的展示名
        if "name" in clean:
            for sc in self._classes.values():
                if sc.school_id == school_id:
                    sc.school = updated.name
            await self.save()
        await self.save_schools()
        return updated

    async def remove_school(self, school_id: str) -> Optional[List[str]]:
        """删除学校及其名下全部班级。返回被删除的 class_id 列表；学校不存在返回 None。"""
        if school_id not in self._schools:
            return None
        removed_classes = [c.class_id for c in self._classes.values() if c.school_id == school_id]
        for cid in removed_classes:
            await self.remove_class(cid)
        self._schools.pop(school_id, None)
        await self.save_schools()
        return removed_classes

    def get_school_section_times(self, school_id: str) -> Dict[int, str]:
        school = self._schools.get(school_id)
        if school is None:
            return dict(DEFAULT_SECTION_TIMES)
        return school.section_times

    def set_school_section_time(self, school_id: str, section: int, time_range: str) -> bool:
        school = self._schools.get(school_id)
        if school is None:
            return False
        school.section_times[section] = time_range
        return True

    # ------------------------------------------------------------------
    # 班级管理
    # ------------------------------------------------------------------

    def list_classes(self) -> List[SchoolClass]:
        return list(self._classes.values())

    def get_class(self, class_id: str) -> Optional[SchoolClass]:
        return self._classes.get(class_id)

    def find_class(self, keyword: str) -> Optional[SchoolClass]:
        """按展示名/学校/班级名模糊查找班级，找不到返回 None。"""
        keyword = keyword.strip()
        if not keyword:
            return None
        for sc in self._classes.values():
            if (
                keyword == sc.class_id
                or keyword in sc.display_name
                or keyword in sc.school
                or keyword in sc.class_name
            ):
                return sc
        return None

    def find_class_by_group(self, group_umo: str) -> Optional[SchoolClass]:
        """按群聊 UMO 查找已绑定的班级，未绑定返回 None。"""
        if not group_umo:
            return None
        for sc in self._classes.values():
            if sc.group_umo == group_umo:
                return sc
        return None

    async def add_class(self, school_id: str, class_name: str) -> Optional[SchoolClass]:
        """在指定学校下创建班级。学校不存在返回 None。"""
        school = self._schools.get(school_id)
        if school is None:
            return None
        sc = SchoolClass(
            class_id=uuid.uuid4().hex[:12],
            school_id=school.school_id,
            school=school.name,
            class_name=class_name.strip(),
        )
        self._classes[sc.class_id] = sc
        self._schedules[sc.class_id] = {}
        await self.save()
        return sc

    async def update_class(self, class_id: str, **fields) -> Optional[SchoolClass]:
        sc = self._classes.get(class_id)
        if sc is None:
            return None
        # school_id / school 不通过该接口修改（需用学校改名接口）
        fields.pop("school_id", None)
        fields.pop("school", None)
        updated = replace(sc, **fields)
        records = [
            (updated if item.class_id == class_id else item).to_dict()
            for item in self._classes.values()
        ]
        await self._plugin.put_kv_data(self.KEY_CLASSES, records)
        self._classes[class_id] = updated
        return updated

    async def remove_class(self, class_id: str) -> bool:
        if class_id not in self._classes:
            return False
        self._classes.pop(class_id, None)
        self._schedules.pop(class_id, None)
        await self.save()
        # 清理持久化的课表数据
        try:
            await self._plugin.delete_kv_data(self.PREFIX_SCHEDULE + class_id)
            await self._plugin.delete_kv_data(self.PREFIX_LEGACY_SECTION_TIMES + class_id)
        except Exception:  # noqa: BLE001
            pass
        return True

    # ------------------------------------------------------------------
    # 课表查询（按班级）
    # ------------------------------------------------------------------

    def get_day(self, class_id: str, weekday: int) -> List[Lesson]:
        """返回指定班级、指定星期的课程列表（已排序）。"""
        lessons_data = self._schedules.get(class_id, {}).get(weekday, [])
        lessons = [Lesson(**l) for l in lessons_data if isinstance(l, dict)]
        return sorted(lessons, key=lambda l: l.start_section)

    def count_lessons(self, class_id: str) -> int:
        """返回指定班级的课程总数（所有星期求和）。"""
        return sum(len(self.get_day(class_id, i)) for i in range(7))

    def lessons_in_week(self, class_id: str, weekday: int, week: int) -> List[Lesson]:
        """返回指定班级、指定星期、指定周次实际要上的课程。"""
        return [l for l in self.get_day(class_id, weekday) if l.in_week(week)]

    def get_section_times(self, class_id: str) -> Dict[int, str]:
        """返回指定班级所属学校的作息时间表（学校级）。"""
        sc = self._classes.get(class_id)
        if sc is not None:
            school = self._schools.get(sc.school_id)
            if school is not None:
                return school.section_times
        return dict(DEFAULT_SECTION_TIMES)

    # ------------------------------------------------------------------
    # 课表编辑（按班级）
    # ------------------------------------------------------------------

    def add_lesson(self, class_id: str, weekday: int, lesson: Lesson) -> None:
        self._schedules.setdefault(class_id, {}).setdefault(weekday, []).append(
            asdict(lesson)
        )

    def remove_lesson(self, class_id: str, weekday: int, index: int) -> bool:
        lessons = self._schedules.get(class_id, {}).get(weekday)
        if not lessons or not (0 <= index < len(lessons)):
            return False
        lessons.pop(index)
        if not lessons:
            self._schedules[class_id].pop(weekday, None)
        return True

    def set_lessons(self, class_id: str, weekday: int, lessons: List[Lesson]) -> None:
        """覆盖指定班级、指定星期的全部课程（用于导入）。"""
        self._schedules.setdefault(class_id, {})[weekday] = [
            asdict(l) for l in lessons
        ]

    def clear_class_schedule(self, class_id: str) -> None:
        self._schedules[class_id] = {}
