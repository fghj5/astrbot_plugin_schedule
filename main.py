"""课表助手插件主入口（多学校多班级）。

功能：
1. 课表自动推送：每个班级可独立配置推送会话与时间，每日定时推送课表，
   内容包括课程名称、上课时间、上课地点、教师、周次。
2. 课表查询：通过指令查询任意班级、任意星期的课程安排。
3. 课表导入：支持从教务系统导出的常见文本格式批量导入。
4. 课表编辑：通过指令增删课程、自定义节次时间。
5. 内置管理页面：在 WebUI 中可视化地管理多个班级的课表。

依赖的 AstrBot API：
- ``filter.command`` / ``filter.on_astrbot_loaded``
- ``context.cron_manager``（cron 定时任务）
- ``context.send_message``（主动推送）
- ``PluginKVStoreMixin``（键值存储）
- ``context.register_web_api`` + ``astrbot.api.web``（内置页面后端）
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone as _dt_timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.platform.message_session import MessageSesion
from astrbot.core.platform.message_type import MessageType

from .schedule_store import WEEKDAY_NAMES, Ad, Lesson, School, SchoolClass, ScheduleStore
from . import recognizer

PLUGIN_NAME = "astrbot_plugin_schedule"
JOB_PREFIX = "课表助手推送-"
REMINDER_JOB_PREFIX = "课表助手提醒-"

# cron 的星期字段：python weekday(0=周一) -> cron day_of_week(0=周日, 1=周一...)
# 这里用 1=周一 ... 7=周日 的常见约定
CRON_WEEKDAY = [1, 2, 3, 4, 5, 6, 0]  # 周一..周日


class SchedulePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config if config is not None else AstrBotConfig()
        self.store = ScheduleStore(self)

        # 记录已注册的 cron 任务：job_id -> class_id
        self._jobs: dict[str, str] = {}
        self._class_settings_lock = asyncio.Lock()
        # 记录已注册的「上课前提醒」任务：job_id -> (class_id, weekday)
        self._reminder_jobs: dict[str, tuple[str, int]] = {}

        # 待确认的识别结果：umo -> {kind, class_id, payload}
        self._pending: dict[str, dict] = {}

        self._register_web_apis()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def initialize(self):
        await self.store.ensure_loaded()
        await self._register_all_crons()
        await self._register_all_reminders()

    async def terminate(self):
        cron = self.context.cron_manager
        if cron is None:
            return
        for job_id in list(self._jobs.keys()):
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
        self._jobs.clear()
        for job_id in list(self._reminder_jobs.keys()):
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
        self._reminder_jobs.clear()

    # ------------------------------------------------------------------
    # 定时任务（按班级）
    # ------------------------------------------------------------------

    async def _register_all_crons(self):
        """为所有启用推送的班级注册定时任务。"""
        if not self.config.get("enable_push", True):
            logger.info("[课表助手] 全局推送已关闭。")
            return
        for sc in self.store.list_classes():
            if sc.enable_push and sc.push_recipients():
                await self._register_class_cron(sc)

    async def _register_class_cron(self, sc: SchoolClass):
        cron = self.context.cron_manager
        if cron is None:
            return
        job_name = JOB_PREFIX + sc.class_id
        # 持久化的旧任务在进程重启后没有内存中的回调，重新创建以绑定回调。
        try:
            for job in await cron.list_jobs():
                if job.name == job_name:
                    if job.job_id in self._jobs:
                        return
                    await cron.delete_job(job.job_id)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[课表助手] 检查 {sc.display_name} 的旧推送任务失败: {e}")
            return

        push_hour = sc.push_hour if sc.push_hour is not None else int(self.config.get("push_hour", 21))
        push_minute = sc.push_minute if sc.push_minute is not None else int(self.config.get("push_minute", 0))
        timezone = self.config.get("timezone", "Asia/Shanghai")
        cron_expr = f"{push_minute} {push_hour} * * *"

        try:
            job = await cron.add_basic_job(
                name=job_name,
                cron_expression=cron_expr,
                handler=self._make_push_handler(sc.class_id),
                description=f"推送 {sc.display_name} 课表",
                timezone=timezone,
                persistent=True,
            )
            self._jobs[job.job_id] = sc.class_id
            logger.info(f"[课表助手] 已注册 {sc.display_name} 的推送任务（{push_hour:02d}:{push_minute:02d}）")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[课表助手] 注册 {sc.display_name} 推送失败: {e}")

    def _make_push_handler(self, class_id: str):
        async def _handler():
            await self._push_class(class_id)

        return _handler

    async def _resync_class_cron(self, sc: SchoolClass):
        """班级推送设置变更后重建定时任务。"""
        cron = self.context.cron_manager
        if cron is None:
            return
        # 删除该班级已注册的旧任务。
        for job_id, cid in list(self._jobs.items()):
            if cid != sc.class_id:
                continue
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            self._jobs.pop(job_id, None)

        if self.config.get("enable_push", True) and sc.enable_push and sc.push_recipients():
            await self._register_class_cron(sc)
        await self._resync_class_reminders(sc)

    async def _push_class(self, class_id: str):
        """推送指定班级的课表到已配置的群聊和私聊。"""
        await self.store.ensure_loaded()
        sc = self.store.get_class(class_id)
        if sc is None or not sc.enable_push or not self.config.get("enable_push", True):
            return
        recipients = sc.push_recipients()
        if not recipients:
            return

        advance = sc.advance_days if sc.advance_days is not None else int(self.config.get("advance_days", 1))
        now = self._local_now()
        target_date = now + timedelta(days=advance)
        text = self._render_for_class_date(sc, target_date, advance)

        # 每日课表底部广告位：有可用广告时追加一行（同一班同一天固定同一条）
        ad = self._pick_ad_for_class(sc, now.date())
        if ad is not None:
            text = text + "\n" + self._ad_line(ad)

        sent = await self._send_to_recipients(sc, recipients, text, "课表推送")
        if ad is not None and sent:
            await self.store.record_ad_shown(ad.ad_id, sc.class_id, now.date())

    async def _send_to_recipients(self, sc: SchoolClass, recipients: list[str], text: str, label: str) -> bool:
        """向班级全部接收会话发送文本，返回是否至少成功发送给一个会话。"""
        sent_any = False
        for index, umo in enumerate(recipients, start=1):
            try:
                sent = await self.context.send_message(umo, MessageChain().message(text))
                if sent:
                    sent_any = True
                    logger.info(f"[课表助手] {sc.display_name} {label}已发送到第 {index} 个接收会话")
                else:
                    logger.warning(f"[课表助手] {sc.display_name} {label}的第 {index} 个接收会话的平台不可用")
            except Exception as e:  # noqa: BLE001
                logger.error(f"[课表助手] {sc.display_name} {label}的第 {index} 个接收会话发送失败: {e}")
        return sent_any

    # ------------------------------------------------------------------
    # 广告位
    # ------------------------------------------------------------------

    @staticmethod
    def _ad_line(ad: Ad) -> str:
        """广告在推送消息中的展示行。"""
        return f"📣 广告｜{ad.content}"

    def _pick_ad_for_class(self, sc: SchoolClass, day) -> Optional[Ad]:
        """返回该班级当天应展示的广告（不写曝光记录），受全局/班级开关约束。"""
        if not self.config.get("enable_ads", True):
            return None
        if not getattr(sc, "show_ads", True):
            return None
        return self.store.pick_ad_for_class(sc, day)

    # ------------------------------------------------------------------
    # 上课前提醒（每节课开课前 N 分钟）
    # ------------------------------------------------------------------

    async def _register_all_reminders(self):
        """为所有启用推送且已配置接收人的班级注册上课前提醒任务。"""
        if not self.config.get("enable_class_reminder", True):
            logger.info("[课表助手] 上课前提醒已关闭。")
            return
        if not self.config.get("enable_push", True):
            return
        for sc in self.store.list_classes():
            if sc.enable_push and sc.push_recipients():
                await self._register_class_reminders(sc)

    async def _register_class_reminders(self, sc: SchoolClass):
        """为指定班级的每一节课注册一个开课前提醒任务。"""
        cron = self.context.cron_manager
        if cron is None:
            return

        section_times = self.store.get_section_times(sc.class_id)
        minutes = sc.class_reminder_minutes if sc.class_reminder_minutes is not None else int(self.config.get("class_reminder_minutes", 40))
        timezone = self.config.get("timezone", "Asia/Shanghai")

        for weekday in range(7):
            lessons = self.store.get_day(sc.class_id, weekday)
            for lesson in lessons:
                start = lesson.start_time(section_times)
                if not start:
                    continue
                try:
                    hh, mm = start.split(":")
                    start_h, start_m = int(hh), int(mm)
                except (ValueError, TypeError):
                    continue

                # 提醒时刻 = 开课时间 - 提前量
                total = start_h * 60 + start_m - minutes
                if total < 0:
                    # 跨天（如 0 点开课提前到前一天），暂不支持，跳过
                    continue
                rem_h, rem_m = divmod(total, 60)

                job_name = f"{REMINDER_JOB_PREFIX}{sc.class_id}-{weekday}-{lesson.start_section}"
                cron_weekday = CRON_WEEKDAY[weekday]
                cron_expr = f"{rem_m} {rem_h} * * {cron_weekday}"

                # 幂等：已注册则跳过
                try:
                    jobs = await cron.list_jobs()
                    exists = False
                    for old_job in jobs:
                        if old_job.name != job_name:
                            continue
                        if old_job.job_id in self._reminder_jobs:
                            exists = True
                        else:
                            await cron.delete_job(old_job.job_id)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[课表助手] 检查 {sc.display_name} 的旧提醒任务失败: {e}")
                    continue
                if exists:
                    continue

                try:
                    job = await cron.add_basic_job(
                        name=job_name,
                        cron_expression=cron_expr,
                        handler=self._make_reminder_handler(sc.class_id, weekday, lesson.start_section, lesson.end_section),
                        description=f"提醒 {sc.display_name} {WEEKDAY_NAMES[weekday]}第{lesson.start_section}节",
                        timezone=timezone,
                        persistent=True,
                    )
                    self._reminder_jobs[job.job_id] = (sc.class_id, weekday)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[课表助手] 注册 {sc.display_name} 上课前提醒失败: {e}")

    def _make_reminder_handler(self, class_id: str, weekday: int, start_section: int, end_section: int):
        async def _handler():
            await self._remind_class(class_id, weekday, start_section, end_section)

        return _handler

    async def _remind_class(self, class_id: str, weekday: int, start_section: int, end_section: int):
        """开课前提醒：判断当前教学周该课是否上，上则推送提醒。"""
        await self.store.ensure_loaded()
        sc = self.store.get_class(class_id)
        if (
            sc is None
            or not sc.enable_push
            or not self.config.get("enable_push", True)
            or not self.config.get("enable_class_reminder", True)
        ):
            return
        recipients = sc.push_recipients()
        if not recipients:
            return

        now = self._local_now()
        week = self._current_teaching_week(now, self._school_of(sc))
        lessons = self.store.lessons_in_week(class_id, weekday, week)
        section_times = self.store.get_section_times(class_id)

        # 找到节次匹配的课（单双周过滤已在 lessons_in_week 里处理）
        target = None
        for l in lessons:
            if l.start_section == start_section and l.end_section == end_section:
                target = l
                break

        if target is None:
            return  # 该周这节课不上（如单双周）

        time_label = target.time_label(section_times)
        info = [f"第{target.start_section}-{target.end_section}节" if target.start_section != target.end_section else f"第{target.start_section}节"]
        if target.location:
            info.append(f"📍 {target.location}")
        if target.teacher:
            info.append(f"👨‍🏫 {target.teacher}")

        text = (
            f"🔔 上课提醒\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📖 {target.name}\n"
            f"⏰ {time_label or '时间未设置'}\n"
            f"　　" + " ｜ ".join(info) + "\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"⏳ 还有 {self._reminder_minutes_for(sc)} 分钟上课，别迟到啦～"
        )
        await self._send_to_recipients(sc, recipients, text, "上课提醒")

    def _reminder_minutes_for(self, sc: SchoolClass) -> int:
        return sc.class_reminder_minutes if sc.class_reminder_minutes is not None else int(self.config.get("class_reminder_minutes", 40))

    async def _resync_class_reminders(self, sc: SchoolClass):
        """重建指定班级的上课前提醒任务（先删旧 job 再按需注册）。"""
        cron = self.context.cron_manager
        if cron is None:
            return
        # 删除该班级已注册的提醒 job
        for job_id, (cid, _wd) in list(self._reminder_jobs.items()):
            if cid != sc.class_id:
                continue
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            self._reminder_jobs.pop(job_id, None)

        # 若开启提醒、班级启用推送且已配置接收人，则重新注册
        if (
            self.config.get("enable_class_reminder", True)
            and self.config.get("enable_push", True)
            and sc.enable_push
            and sc.push_recipients()
        ):
            await self._register_class_reminders(sc)

    # ------------------------------------------------------------------
    # 课表渲染
    # ------------------------------------------------------------------

    def _render_for_class_date(self, sc: SchoolClass, target_date: datetime, advance_days: int = 0) -> str:
        weekday = target_date.weekday()
        weekday_name = WEEKDAY_NAMES[weekday]

        if advance_days == 0:
            date_label = "今天"
        elif advance_days == 1:
            date_label = "明天"
        else:
            date_label = target_date.strftime("%m月%d日")

        week = self._current_teaching_week(target_date, self._school_of(sc))
        lessons = self.store.lessons_in_week(sc.class_id, weekday, week)
        section_times = self.store.get_section_times(sc.class_id)

        # 标题区
        header = f"📅 {sc.display_name} · {date_label}（{weekday_name}）"
        sub = []
        if week > 0:
            sub.append(f"第 {week} 周")
        if lessons:
            sub.append(f"共 {len(lessons)} 节课")
        if sub:
            header += "\n" + "　".join(sub)

        lines = [header]
        lines.append("━━━━━━━━━━━━━━━━━━")

        if not lessons:
            lines.append("🎉 今天没有课程，好好休息吧～")
        else:
            for idx, l in enumerate(lessons, 1):
                time_label = l.time_label(section_times)
                # 序号 + 课程名
                head = f"{idx}. {l.name}"
                if time_label:
                    head += f"  ⏰ {time_label}"
                lines.append(head)
                # 信息行：节次 / 地点 / 教师
                info = [f"第{l.start_section}-{l.end_section}节" if l.start_section != l.end_section else f"第{l.start_section}节"]
                if l.location:
                    info.append(f"📍 {l.location}")
                if l.teacher:
                    info.append(f"👨‍🏫 {l.teacher}")
                lines.append("　　" + " ｜ ".join(info))
                # 周次 / 备注
                extra = []
                if l.weeks:
                    extra.append(f"🗓 {l.weeks_label()}")
                if l.note:
                    extra.append(f"📝 {l.note}")
                if extra:
                    lines.append("　　" + " ｜ ".join(extra))

        lines.append("━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    def _local_now(self) -> datetime:
        """返回配置时区下的当前时间（naive datetime）。"""
        tz = None
        try:
            tz = ZoneInfo(self.config.get("timezone") or "Asia/Shanghai")
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            try:
                tz = ZoneInfo("Asia/Shanghai")
            except (ZoneInfoNotFoundError, ValueError, KeyError):
                # 极端情况：系统缺少 tzdata，兜底用固定 UTC+8
                tz = _dt_timezone(timedelta(hours=8))
        return datetime.now(tz).replace(tzinfo=None)

    def _current_teaching_week(self, target_date: datetime, school: School | None = None) -> int:
        """计算当前教学周。优先使用该学校自己的开学日期，其次全局配置。"""
        semester_start = (school.semester_start if school is not None else "") or self.config.get("semester_start", "")
        if semester_start:
            try:
                start = datetime.strptime(semester_start, "%Y-%m-%d")
            except ValueError:
                return 1
            monday = start - timedelta(days=start.weekday())
            target_monday = target_date - timedelta(days=target_date.weekday())
            return max((target_monday - monday).days // 7 + 1, 1)
        return 1

    def _school_of(self, sc: SchoolClass) -> School | None:
        """返回班级所属学校，找不到返回 None。"""
        if sc is None:
            return None
        return self.store.get_school(sc.school_id)

    def _render_week_all(self, sc: SchoolClass, week: int | None = None) -> str:
        section_times = self.store.get_section_times(sc.class_id)
        title = "整周课表" if week is None else f"本周课表（第 {week} 周）"
        lines = [f"📅 {sc.display_name} {title}", "━━━━━━━━━━━━━━━━━━"]
        for i, name in enumerate(WEEKDAY_NAMES):
            if week is None:
                lessons = self.store.get_day(sc.class_id, i)
            else:
                lessons = self.store.lessons_in_week(sc.class_id, i, week)
            if not lessons:
                lines.append(f"{name}　·　休息")
                continue
            brief = "、".join(
                f"{l.name}({l.time_label(section_times) or l.sections_label()})" for l in lessons
            )
            lines.append(f"{name}　📖 {brief}")
        lines.append("━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 指令：查询课表
    # ------------------------------------------------------------------

    @filter.command("课表")
    async def cmd_schedule(self, event: AstrMessageEvent):
        """查看课表。用法：/课表 [班级] [今天|明天|周一|本周|全部]"""
        await self.store.ensure_loaded()
        yield event.plain_result(self._handle_query(event.message_str))

    @filter.command("学校列表")
    async def cmd_list_schools(self, event: AstrMessageEvent):
        """查看所有学校。"""
        await self.store.ensure_loaded()
        schools = self.store.list_schools()
        if not schools:
            yield event.plain_result("还没有任何学校，可先在 WebUI 管理页面中添加学校。")
            return
        lines = ["🏫 学校列表："]
        for i, s in enumerate(schools, 1):
            lines.append(f"{i}. {s.name}（{self.store.class_count(s.school_id)} 个班级）")
        yield event.plain_result("\n".join(lines))

    @filter.command("班级列表")
    async def cmd_list_classes(self, event: AstrMessageEvent):
        """查看所有班级。"""
        await self.store.ensure_loaded()
        classes = self.store.list_classes()
        if not classes:
            yield event.plain_result("还没有任何班级，可先在 WebUI 管理页面中添加。")
            return
        lines = ["📚 班级列表："]
        for i, sc in enumerate(classes, 1):
            bound = f" → 群 {sc.bound_group}" if sc.bound_group else ""
            lines.append(f"{i}. {sc.display_name}（{self.store.count_lessons(sc.class_id)} 节课）{bound}")
        yield event.plain_result("\n".join(lines))

    def _handle_query(self, message_str: str) -> str:
        # 解析参数：/课表 [班级] [星期/今天/明天/本周/全部]
        parts = message_str.strip().split(maxsplit=1)
        if len(parts) < 2:
            return self._query_default(None)

        tokens = parts[1].split()
        sc = None
        arg = "今天"

        # 尝试把第一个 token 识别为班级
        classes = self.store.list_classes()
        if classes:
            first = tokens[0]
            matched = self.store.find_class(first)
            if matched is not None:
                sc = matched
                if len(tokens) > 1:
                    arg = tokens[1]
            else:
                arg = first

        return self._query_class(sc, arg)

    def _query_default(self, sc):
        sc = sc or self._default_class()
        if sc is None:
            return "还没有班级，请先在 WebUI 管理页面中添加班级。"
        now = self._local_now()
        return self._render_for_class_date(sc, now, 0)

    def _query_class(self, sc, arg: str) -> str:
        sc = sc or self._default_class()
        if sc is None:
            return "还没有班级，请先在 WebUI 管理页面中添加班级。"

        if arg == "全部":
            return self._render_week_all(sc)

        now = self._local_now()
        if arg == "本周":
            return self._render_week_all(sc, week=self._current_teaching_week(now, self._school_of(sc)))
        if arg == "今天":
            target, advance = now, 0
        elif arg == "明天":
            target, advance = now + timedelta(days=1), 1
        elif arg in WEEKDAY_NAMES:
            target = self._next_weekday(now, WEEKDAY_NAMES.index(arg))
            advance = None
        else:
            target, advance = now, 0
        return self._render_for_class_date(sc, target, advance if advance is not None else 0)

    def _default_class(self):
        classes = self.store.list_classes()
        return classes[0] if classes else None

    @staticmethod
    def _next_weekday(now: datetime, target_weekday: int) -> datetime:
        return now + timedelta(days=(target_weekday - now.weekday()) % 7)

    # ------------------------------------------------------------------
    # 指令：群聊绑定（一个班级绑定一个群聊）
    # ------------------------------------------------------------------

    @filter.command("绑定群")
    async def cmd_bind_group(self, event: AstrMessageEvent):
        """把当前群聊绑定到指定班级。用法：/绑定群 <班级名>"""
        await self.store.ensure_loaded()

        # 仅群聊可绑定
        if not event.get_group_id():
            yield event.plain_result("请在群聊中发送此指令来绑定群聊。")
            return

        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/绑定群 <班级名>\n示例：/绑定群 计算机1班")
            return

        async with self._class_settings_lock:
            keyword = parts[1].strip()
            sc = self.store.find_class(keyword)
            if sc is None:
                yield event.plain_result(f"未找到班级「{keyword}」，可用 /班级列表 查看。")
                return

            group_umo = event.unified_msg_origin
            group_id = event.get_group_id()

            # 检查该群是否已绑定其他班级
            bound = self.store.find_class_by_group(group_umo)
            if bound is not None and bound.class_id != sc.class_id:
                yield event.plain_result(
                    f"该群已绑定「{bound.display_name}」，如需改绑请先 /解绑群 {bound.class_name}"
                )
                return

            sc.group_umo = group_umo
            sc.group_id = group_id
            await self.store.save()
            await self._resync_class_cron(sc)

        yield event.plain_result(
            f"✅ 已将本群（{group_id}）绑定到「{sc.display_name}」。\n"
            f"每日推送时间：{sc.push_hour if sc.push_hour is not None else int(self.config.get('push_hour', 21)):02d}:"
            f"{sc.push_minute if sc.push_minute is not None else int(self.config.get('push_minute', 0)):02d}"
        )

    @filter.command("解绑群")
    async def cmd_unbind_group(self, event: AstrMessageEvent):
        """解除当前群聊与班级的绑定。用法：/解绑群 [班级名]"""
        await self.store.ensure_loaded()

        group_umo = event.unified_msg_origin

        parts = event.message_str.strip().split(maxsplit=1)
        keyword = parts[1].strip() if len(parts) > 1 else ""

        async with self._class_settings_lock:
            if keyword:
                sc = self.store.find_class(keyword)
            else:
                sc = self.store.find_class_by_group(group_umo)

            if sc is None:
                yield event.plain_result("未找到要解绑的班级，可用 /绑定群 或 /群绑定情况 查看。")
                return

            if sc.group_umo != group_umo:
                yield event.plain_result(f"「{sc.display_name}」绑定的并非当前群聊。")
                return

            sc.group_umo = ""
            sc.group_id = ""
            await self.store.save()
            await self._resync_class_cron(sc)

        yield event.plain_result(f"已解除「{sc.display_name}」与当前群聊的绑定。")

    @filter.command("群绑定情况")
    async def cmd_group_info(self, event: AstrMessageEvent):
        """查看当前群聊（或全部班级）的群聊绑定情况。用法：/群绑定情况 [全部]"""
        await self.store.ensure_loaded()

        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip() == "全部":
            classes = self.store.list_classes()
            if not classes:
                yield event.plain_result("还没有任何班级。")
                return
            lines = ["📋 全部班级群聊绑定情况："]
            for sc in classes:
                bound = f"→ {sc.bound_group}" if sc.bound_group else "（未绑定）"
                state = "✅" if sc.enable_push else "⏸️"
                lines.append(f"{state} {sc.display_name} {bound}")
            yield event.plain_result("\n".join(lines))
            return

        group_umo = event.unified_msg_origin
        sc = self.store.find_class_by_group(group_umo)
        if sc is None:
            yield event.plain_result("当前群聊尚未绑定任何班级，可用 /绑定群 <班级名> 绑定。")
            return
        yield event.plain_result(f"当前群聊（{event.get_group_id()}）已绑定「{sc.display_name}」。")

    # ------------------------------------------------------------------
    # 指令：图片识别自动导入（课表图 / 作息表图 / 校历图）
    # ------------------------------------------------------------------

    @filter.command("识别课表")
    async def cmd_recognize_schedule(self, event: AstrMessageEvent):
        """识别课表图片并预览。用法：/识别课表 [班级名] + 发送课表图片"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        keyword = parts[1].strip() if len(parts) > 1 else ""

        sc = self.store.find_class(keyword) if keyword else self._default_class()
        if sc is None:
            yield event.plain_result("请先指定班级：/识别课表 <班级名>，或用 /班级列表 查看。")
            return

        try:
            text = await recognizer.recognize_image(self.context, event, recognizer.SCHEDULE_IMAGE_PROMPT)
            lessons = recognizer.parse_schedule_result(text)
        except recognizer.RecognitionError as e:
            yield event.plain_result(f"❌ 识别失败：{e}")
            return

        # 存入待确认队列
        self._pending[event.unified_msg_origin] = {
            "kind": "schedule",
            "class_id": sc.class_id,
            "lessons": lessons,
        }

        # 预览（按星期分组展示）
        lines = [f"🔍 识别到「{sc.display_name}」共 {len(lessons)} 节课，请确认：", ""]
        by_day: dict[int, list] = {}
        for l in lessons:
            by_day.setdefault(l["weekday"], []).append(l)
        for wd in sorted(by_day):
            lines.append(f"【{WEEKDAY_NAMES[wd]}】")
            for l in by_day[wd]:
                seg = f"{l['start_section']}-{l['end_section']}节"
                extra = " ｜ ".join(x for x in [l["location"], l["teacher"]] if x)
                weeks = f"（{','.join(map(str, l['weeks']))}周）" if l["weeks"] else ""
                lines.append(f"  · {l['name']} {seg}{weeks}" + (f" ｜ {extra}" if extra else ""))
        lines.append("")
        lines.append("确认无误请回复 /确认导入；取消请回复 /取消导入。")
        yield event.plain_result("\n".join(lines))

    @filter.command("识别作息")
    async def cmd_recognize_times(self, event: AstrMessageEvent):
        """识别作息表图片并预览。用法：/识别作息 [班级名] + 发送作息表图片（写入该班所属学校的作息表）"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        keyword = parts[1].strip() if len(parts) > 1 else ""

        sc = self.store.find_class(keyword) if keyword else self._default_class()
        if sc is None:
            yield event.plain_result("请先指定班级：/识别作息 <班级名>，或用 /班级列表 查看。")
            return

        try:
            text = await recognizer.recognize_image(self.context, event, recognizer.SECTION_TIMES_IMAGE_PROMPT)
            times = recognizer.parse_section_times_result(text)
        except recognizer.RecognitionError as e:
            yield event.plain_result(f"❌ 识别失败：{e}")
            return

        self._pending[event.unified_msg_origin] = {
            "kind": "section_times",
            "class_id": sc.class_id,
            "school_id": sc.school_id,
            "times": times,
        }

        school = self._school_of(sc)
        school_name = school.name if school else sc.school
        lines = [f"🔍 识别到「{school_name}」作息时间 {len(times)} 个节次（该校统一作息表），请确认：", ""]
        for section in sorted(times):
            lines.append(f"  第 {section} 节：{times[section]}")
        lines.append("")
        lines.append("确认无误请回复 /确认导入；取消请回复 /取消导入。")
        yield event.plain_result("\n".join(lines))

    @filter.command("识别校历")
    async def cmd_recognize_calendar(self, event: AstrMessageEvent):
        """识别校历图片并预览。用法：/识别校历 [学校名] + 发送校历图片"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        keyword = parts[1].strip() if len(parts) > 1 else ""

        school = self.store.find_school(keyword) if keyword else None
        if keyword and school is None:
            yield event.plain_result(f"未找到学校「{keyword}」，可用 /学校列表 查看。")
            return
        if school is None:
            sc = self._default_class()
            school = self._school_of(sc) if sc is not None else None
        if school is None:
            schools = self.store.list_schools()
            school = schools[0] if schools else None
        if school is None:
            yield event.plain_result("还没有学校，请先在 WebUI 管理页面中创建学校。")
            return

        try:
            text = await recognizer.recognize_image(self.context, event, recognizer.CALENDAR_IMAGE_PROMPT)
            calendar = recognizer.parse_calendar_result(text)
        except recognizer.RecognitionError as e:
            yield event.plain_result(f"❌ 识别失败：{e}")
            return

        self._pending[event.unified_msg_origin] = {
            "kind": "calendar",
            "school_id": school.school_id,
            "calendar": calendar,
        }

        lines = [f"🔍 识别到「{school.name}」校历信息，请确认：", ""]
        if calendar.get("semester_start"):
            lines.append(f"  开学日期：{calendar['semester_start']}")
        if calendar.get("semester_end"):
            lines.append(f"  学期结束：{calendar['semester_end']}")
        if calendar.get("notes"):
            lines.append("  备注：")
            for n in calendar["notes"]:
                lines.append(f"    · {n}")
        if not calendar.get("semester_start") and not calendar.get("notes"):
            lines.append("  （未能识别出有效日期信息）")
        lines.append("")
        lines.append("确认无误请回复 /确认导入；取消请回复 /取消导入。")
        yield event.plain_result("\n".join(lines))

    @filter.command("确认导入")
    async def cmd_confirm_import(self, event: AstrMessageEvent):
        """确认上一次识别结果并写入。"""
        await self.store.ensure_loaded()
        pending = self._pending.pop(event.unified_msg_origin, None)
        if pending is None:
            yield event.plain_result("没有待确认的识别结果，请先发送图片识别（/识别课表、/识别作息、/识别校历）。")
            return

        kind = pending["kind"]
        if kind == "schedule":
            class_id = pending["class_id"]
            sc = self.store.get_class(class_id)
            if sc is None:
                yield event.plain_result("班级不存在，可能已被删除。")
                return
            lessons = pending["lessons"]
            # 按星期分组写入
            by_day: dict[int, list] = {}
            for l in lessons:
                by_day.setdefault(l["weekday"], []).append(Lesson(
                    name=l["name"],
                    start_section=l["start_section"],
                    end_section=l["end_section"],
                    location=l["location"],
                    teacher=l["teacher"],
                    weeks=l["weeks"],
                ))
            for wd, ls in by_day.items():
                self.store.set_lessons(class_id, wd, ls)
            await self.store.save_schedule(class_id)
            yield event.plain_result(f"✅ 已导入「{sc.display_name}」共 {len(lessons)} 节课。")

        elif kind == "section_times":
            school_id = pending.get("school_id")
            school = self.store.get_school(school_id) if school_id else None
            if school is None:
                yield event.plain_result("学校不存在，可能已被删除。")
                return
            for section, time_range in pending["times"].items():
                self.store.set_school_section_time(school_id, section, time_range)
            await self.store.save_schools()
            # 作息时间变化会影响该校下所有班级的上课前提醒，全部重建
            for sc in self.store.list_classes_of_school(school_id):
                await self._resync_class_reminders(sc)
            yield event.plain_result(f"✅ 已更新「{school.name}」的作息时间（该校所有班级生效）。")

        elif kind == "calendar":
            calendar = pending["calendar"]
            school_id = pending.get("school_id")
            school = self.store.get_school(school_id) if school_id else None
            if school is None:
                yield event.plain_result("学校不存在，可能已被删除。")
                return
            semester_start = calendar.get("semester_start", "")
            if not semester_start:
                yield event.plain_result("未识别到开学日期，可在课表助手 WebUI 该校的校历中手动填写。")
                return
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", semester_start):
                    raise ValueError
                date.fromisoformat(semester_start)
            except ValueError:
                yield event.plain_result("开学日期无效，请在课表助手 WebUI 该校的校历中手动填写。")
                return
            fields = {"semester_start": semester_start}
            if calendar.get("semester_end"):
                fields["semester_end"] = calendar["semester_end"]
            if calendar.get("notes"):
                fields["calendar_notes"] = list(calendar["notes"])
            try:
                await self.store.update_school(school_id, **fields)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[课表助手] 保存校历失败: {e}")
                yield event.plain_result("校历保存失败，请重试。")
                return
            yield event.plain_result(f"✅ 已保存「{school.name}」校历。开学日期：{semester_start}")

    @filter.command("取消导入")
    async def cmd_cancel_import(self, event: AstrMessageEvent):
        """取消待确认的识别结果。"""
        if self._pending.pop(event.unified_msg_origin, None) is None:
            yield event.plain_result("没有待确认的识别结果。")
            return
        yield event.plain_result("已取消，识别结果未导入。")

    @filter.command("导入课表")
    async def cmd_import(self, event: AstrMessageEvent):
        """导入课表。用法：/导入课表 <班级> <星期>\n课程名 | 节次 | 地点 | 教师（每行一节）"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/导入课表 <班级> <星期>\n课程名 | 节次 | 地点 | 教师（每行一节）")
            return

        content = parts[1]
        lines = [ln for ln in content.split("\n") if ln.strip()]
        if not lines:
            yield event.plain_result("导入内容为空。")
            return

        # 第一行：班级 + 星期
        header = lines[0].split()
        if len(header) < 1:
            yield event.plain_result("请在第一行指定班级和星期。")
            return

        if len(header) >= 2:
            sc = self.store.find_class(header[0])
            weekday = self._resolve_weekday(header[1])
            data_lines = lines[1:]
        else:
            sc = self._default_class()
            weekday = self._resolve_weekday(header[0])
            data_lines = lines[1:]

        if sc is None:
            yield event.plain_result(f"未找到班级「{header[0]}」，可用 /班级列表 查看。")
            return
        if weekday is None:
            yield event.plain_result("星期无法识别，可用：周一~周日。")
            return

        imported = 0
        skipped = 0
        for line in data_lines:
            lesson = self._parse_import_line(line)
            if lesson is None:
                skipped += 1
                continue
            self.store.add_lesson(sc.class_id, weekday, lesson)
            imported += 1

        await self.store.save_schedule(sc.class_id)
        msg = f"导入到「{sc.display_name}」{WEEKDAY_NAMES[weekday]}：成功 {imported} 节课"
        if skipped:
            msg += f"，跳过 {skipped} 行"
        yield event.plain_result(msg + "。")

    def _parse_import_line(self, line: str):
        line = line.strip()
        if not line:
            return None
        if "|" in line:
            fields = [f.strip() for f in line.split("|") if f.strip()]
        elif "\t" in line:
            fields = [f.strip() for f in line.split("\t") if f.strip()]
        else:
            fields = line.split()
        if not fields:
            return None

        name = fields[0]
        start_section = end_section = 1
        location = teacher = ""
        for token in fields[1:]:
            m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", token)
            if m:
                start_section, end_section = int(m.group(1)), int(m.group(2))
                continue
            m2 = re.fullmatch(r"(\d{1,2})", token)
            if m2 and start_section == 1 and end_section == 1 and not location:
                start_section = end_section = int(m2.group(1))
                continue
            if not location:
                location = token
            else:
                teacher = f"{teacher} {token}".strip()

        return Lesson(
            name=name,
            start_section=start_section,
            end_section=end_section,
            location=location,
            teacher=teacher,
        )

    # ------------------------------------------------------------------
    # 指令：添加 / 删除课程
    # ------------------------------------------------------------------

    @filter.command("添加课程")
    async def cmd_add(self, event: AstrMessageEvent):
        """添加课程。用法：/添加课程 <班级> <星期> <课程名> [节次] [地点] [教师]"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/添加课程 <班级> <星期> <课程名> [节次 如3-4] [地点] [教师]")
            return
        args = parts[1].split()
        if len(args) < 3:
            yield event.plain_result("至少需要：班级、星期、课程名。")
            return

        sc = self.store.find_class(args[0])
        if sc is None:
            yield event.plain_result(f"未找到班级「{args[0]}」。")
            return
        weekday = self._resolve_weekday(args[1])
        if weekday is None:
            yield event.plain_result(f"无法识别星期「{args[1]}」。")
            return

        name = args[2]
        start_section = end_section = 1
        location = teacher = ""
        for token in args[3:]:
            m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", token)
            if m:
                start_section, end_section = int(m.group(1)), int(m.group(2))
            elif not location:
                location = token
            else:
                teacher = f"{teacher} {token}".strip()

        lesson = Lesson(name=name, start_section=start_section, end_section=end_section, location=location, teacher=teacher)
        self.store.add_lesson(sc.class_id, weekday, lesson)
        await self.store.save_schedule(sc.class_id)
        yield event.plain_result(f"已添加：{sc.display_name} {WEEKDAY_NAMES[weekday]} {name}（{lesson.sections_label()}）")

    @filter.command("删除课程")
    async def cmd_del(self, event: AstrMessageEvent):
        """删除课程。用法：/删除课程 <班级> <星期> <序号>"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/删除课程 <班级> <星期> <序号>。")
            return
        args = parts[1].split()
        if len(args) < 3:
            yield event.plain_result("用法：/删除课程 <班级> <星期> <序号>。")
            return

        sc = self.store.find_class(args[0])
        if sc is None:
            yield event.plain_result(f"未找到班级「{args[0]}」。")
            return
        weekday = self._resolve_weekday(args[1])
        if weekday is None:
            yield event.plain_result(f"无法识别星期「{args[1]}」。")
            return
        try:
            index = int(args[2]) - 1
        except ValueError:
            yield event.plain_result("序号必须是数字。")
            return

        if self.store.remove_lesson(sc.class_id, weekday, index):
            await self.store.save_schedule(sc.class_id)
            yield event.plain_result(f"已删除 {WEEKDAY_NAMES[weekday]} 的第 {index + 1} 节课。")
        else:
            yield event.plain_result("序号无效。")

    @filter.command("设置节次时间")
    async def cmd_set_time(self, event: AstrMessageEvent):
        """设置节次时间（写入班级所属学校的统一作息表）。用法：/设置节次时间 <班级> <节次> <时间段>"""
        await self.store.ensure_loaded()
        parts = event.message_str.strip().split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("用法：/设置节次时间 <班级> <节次> <时间段 如08:00-08:45>")
            return
        args = parts[1].split()
        if len(args) < 3:
            yield event.plain_result("用法：/设置节次时间 <班级> <节次> <时间段>")
            return

        sc = self.store.find_class(args[0])
        if sc is None:
            yield event.plain_result(f"未找到班级「{args[0]}」。")
            return
        school = self._school_of(sc)
        if school is None:
            yield event.plain_result(f"「{sc.display_name}」未关联学校，请在 WebUI 管理页面检查。")
            return
        try:
            section = int(args[1])
        except ValueError:
            yield event.plain_result("节次必须是数字。")
            return
        time_range = args[2]
        if not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", time_range):
            yield event.plain_result("时间段格式应为 08:00-08:45。")
            return
        self.store.set_school_section_time(school.school_id, section, time_range)
        await self.store.save_schools()
        for item in self.store.list_classes_of_school(school.school_id):
            await self._resync_class_reminders(item)
        yield event.plain_result(f"已设置「{school.name}」第 {section} 节时间为 {time_range}（该校所有班级生效）。")

    # ------------------------------------------------------------------
    # 工具函数
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_weekday(token: str):
        token = token.strip()
        for i, name in enumerate(WEEKDAY_NAMES):
            if token == name or token == name.replace("周", "星期"):
                return i
        m = re.fullmatch(r"([1-7])", token)
        if m:
            return int(m.group(1)) - 1
        return None

    # ------------------------------------------------------------------
    # Web API（供内置管理页面调用）
    # ------------------------------------------------------------------

    def _register_web_apis(self):
        # 注意：视图 bridge 仅提供 apiGet/apiPost，因此写操作统一用 POST。
        # 学校（每校独立的校历 + 作息表）
        self.context.register_web_api(f"/{PLUGIN_NAME}/schools", self._api_list_schools, ["GET"], "列出所有学校")
        self.context.register_web_api(f"/{PLUGIN_NAME}/schools/create", self._api_create_school, ["POST"], "创建学校")
        self.context.register_web_api(f"/{PLUGIN_NAME}/schools/<school_id>/update", self._api_update_school, ["POST"], "更新学校信息/校历")
        self.context.register_web_api(f"/{PLUGIN_NAME}/schools/<school_id>/delete", self._api_delete_school, ["POST"], "删除学校")
        self.context.register_web_api(f"/{PLUGIN_NAME}/schools/<school_id>/section_times", self._api_get_school_section_times, ["GET"], "获取学校作息表")
        self.context.register_web_api(f"/{PLUGIN_NAME}/schools/<school_id>/section_times", self._api_save_school_section_times, ["POST"], "保存学校作息表")
        # 班级
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes", self._api_list_classes, ["GET"], "列出所有班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/create", self._api_create_class, ["POST"], "创建班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/update", self._api_update_class, ["POST"], "更新班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/delete", self._api_delete_class, ["POST"], "删除班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/schedule", self._api_get_schedule, ["GET"], "获取班级课表")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/schedule", self._api_save_schedule, ["POST"], "保存班级课表")
        # 广告位（每日课表底部）
        self.context.register_web_api(f"/{PLUGIN_NAME}/ads", self._api_list_ads, ["GET"], "列出广告库")
        self.context.register_web_api(f"/{PLUGIN_NAME}/ads/create", self._api_create_ad, ["POST"], "新增广告")
        self.context.register_web_api(f"/{PLUGIN_NAME}/ads/<ad_id>/update", self._api_update_ad, ["POST"], "更新广告")
        self.context.register_web_api(f"/{PLUGIN_NAME}/ads/<ad_id>/delete", self._api_delete_ad, ["POST"], "删除广告")
        self.context.register_web_api(f"/{PLUGIN_NAME}/ads/<ad_id>/report", self._api_report_ad, ["POST"], "记录广告投诉")
        self.context.register_web_api(f"/{PLUGIN_NAME}/ads/preview", self._api_preview_ads, ["POST"], "预览明日广告投放")
        # 图片识别
        self.context.register_web_api(f"/{PLUGIN_NAME}/recognize/schedule", self._api_recognize_schedule, ["POST"], "识别课表图片")
        self.context.register_web_api(f"/{PLUGIN_NAME}/recognize/section_times", self._api_recognize_section_times, ["POST"], "识别作息表图片")
        self.context.register_web_api(f"/{PLUGIN_NAME}/recognize/calendar", self._api_recognize_calendar, ["POST"], "识别校历图片")

    # ------------------------------------------------------------------
    # Web API：学校
    # ------------------------------------------------------------------

    def _school_json(self, school: School) -> dict:
        """学校对外 JSON：含班级数、当前教学周等派生信息。"""
        d = school.to_dict()
        d["class_count"] = self.store.class_count(school.school_id)
        d["today"] = self._local_now().date().isoformat()
        d["teaching_week"] = self._current_teaching_week(self._local_now(), school) if school.semester_start else None
        return d

    async def _api_list_schools(self):
        await self.store.ensure_loaded()
        return json_response({"schools": [self._school_json(s) for s in self.store.list_schools()]})

    async def _api_create_school(self):
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        name = str(payload.get("name", "") or "").strip()
        if not name:
            return error_response("学校名称不能为空", status_code=400)
        if any(s.name == name for s in self.store.list_schools()):
            return error_response(f"已存在同名学校「{name}」", status_code=400)
        async with self._class_settings_lock:
            school = await self.store.add_school(name)
            return json_response({"school": self._school_json(school)})

    async def _api_update_school(self, school_id: str):
        """更新学校名称 / 校历（开学日期、学期结束、备注）。"""
        await self.store.ensure_loaded()
        if self.store.get_school(school_id) is None:
            return error_response("学校不存在", status_code=404)
        payload = await request.json(default={})
        fields = {}
        if "name" in payload:
            name = str(payload.get("name") or "").strip()
            if not name:
                return error_response("学校名称不能为空", status_code=400)
            if any(s.name == name and s.school_id != school_id for s in self.store.list_schools()):
                return error_response(f"已存在同名学校「{name}」", status_code=400)
            fields["name"] = name
        for key, label in (("semester_start", "开学日期"), ("semester_end", "学期结束日期")):
            if key in payload:
                value = str(payload.get(key) or "").strip()
                if value:
                    try:
                        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                            raise ValueError
                        date.fromisoformat(value)
                    except ValueError:
                        return error_response(f"{label}格式应为 YYYY-MM-DD", status_code=400)
                fields[key] = value
        if "calendar_notes" in payload:
            raw_notes = payload["calendar_notes"]
            if isinstance(raw_notes, str):
                raw_notes = raw_notes.splitlines()
            if not isinstance(raw_notes, list):
                return error_response("calendar_notes 必须为字符串或列表", status_code=400)
            fields["calendar_notes"] = [str(n).strip() for n in raw_notes if str(n).strip()]
        async with self._class_settings_lock:
            school = await self.store.update_school(school_id, **fields)
            if school is None:
                return error_response("学校不存在", status_code=404)
            return json_response({"school": self._school_json(school)})

    async def _api_delete_school(self, school_id: str):
        await self.store.ensure_loaded()
        async with self._class_settings_lock:
            if self.store.get_school(school_id) is None:
                return error_response("学校不存在", status_code=404)
            removed = await self.store.remove_school(school_id) or []
            await self._cleanup_class_jobs(removed)
            return json_response({"deleted": True, "deleted_classes": removed})

    async def _api_get_school_section_times(self, school_id: str):
        await self.store.ensure_loaded()
        if self.store.get_school(school_id) is None:
            return error_response("学校不存在", status_code=404)
        return json_response({"section_times": self.store.get_school_section_times(school_id)})

    async def _api_save_school_section_times(self, school_id: str):
        await self.store.ensure_loaded()
        if self.store.get_school(school_id) is None:
            return error_response("学校不存在", status_code=404)
        payload = await request.json(default={})
        times = payload.get("section_times")
        if not isinstance(times, dict):
            return error_response("section_times 必须是对象", status_code=400)
        # 先整体校验，避免部分写入
        updates: dict[int, str] = {}
        for k, v in times.items():
            try:
                section = int(k)
            except (TypeError, ValueError):
                continue
            if not (1 <= section <= 30):
                continue
            value = str(v).strip()
            if not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", value):
                return error_response(f"第 {section} 节时间格式应为 HH:MM-HH:MM", status_code=400)
            updates[section] = value
        async with self._class_settings_lock:
            for section, value in updates.items():
                self.store.set_school_section_time(school_id, section, value)
            await self.store.save_schools()
            # 作息时间变化会影响该校下所有班级的上课前提醒，全部重建
            for sc in self.store.list_classes_of_school(school_id):
                await self._resync_class_reminders(sc)
        return json_response({"saved": True, "section_times": self.store.get_school_section_times(school_id)})

    # ------------------------------------------------------------------
    # Web API：班级
    # ------------------------------------------------------------------

    async def _api_list_classes(self):
        await self.store.ensure_loaded()
        return json_response({"classes": [c.to_dict() for c in self.store.list_classes()]})

    async def _api_create_class(self):
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        school_id = str(payload.get("school_id", "") or "").strip()
        if not school_id and payload.get("school"):
            # 兼容旧前端：按学校名查找
            school = self.store.find_school(str(payload.get("school") or "").strip())
            school_id = school.school_id if school else ""
        class_name = str(payload.get("class_name", "") or "").strip()
        if not class_name:
            return error_response("班级名称不能为空", status_code=400)
        if self.store.get_school(school_id) is None:
            return error_response("请先选择所属学校（学校不存在）", status_code=400)
        async with self._class_settings_lock:
            sc = await self.store.add_class(school_id, class_name)
            if sc is None:
                return error_response("所属学校不存在", status_code=400)
            return json_response({"class": sc.to_dict()})

    async def _api_update_class(self, class_id: str):
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        fields = {}
        for k in ("class_name", "group_umo", "group_id", "push_hour", "push_minute", "advance_days", "class_reminder_minutes", "enable_push", "show_ads"):
            if k in payload:
                fields[k] = payload[k]
        for k in ("enable_push", "show_ads"):
            if k in fields:
                fields[k] = bool(fields[k])
        if "class_name" in fields:
            name = str(fields["class_name"] or "").strip()
            if not name:
                return error_response("班级名称不能为空", status_code=400)
            fields["class_name"] = name
        if "private_umos" in payload:
            values = payload["private_umos"]
            if not isinstance(values, list):
                return error_response("私聊 UMO 必须为列表", status_code=400)
            private_umos = []
            for index, value in enumerate(values, start=1):
                try:
                    session = MessageSesion.from_str(value.strip() if isinstance(value, str) else "")
                    if (
                        session.message_type != MessageType.FRIEND_MESSAGE
                        or not session.platform_id.strip()
                        or not session.session_id.strip()
                    ):
                        raise ValueError
                except ValueError:
                    return error_response(f"第 {index} 个私聊 UMO 无效，请复制私聊 /sid 返回的完整 UMO", status_code=400)
                private_umos.append(str(session))
            fields["private_umos"] = list(dict.fromkeys(private_umos))
        async with self._class_settings_lock:
            try:
                sc = await self.store.update_class(class_id, **fields)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[课表助手] 保存班级设置失败: {e}")
                return error_response("班级设置保存失败，请重试", status_code=500)
            if sc is None:
                return error_response("班级不存在", status_code=404)
            await self._resync_class_cron(sc)
            return json_response({"class": sc.to_dict()})

    async def _cleanup_class_jobs(self, class_ids):
        """清理指定班级的推送与上课前提醒定时任务。"""
        cron = self.context.cron_manager
        if cron is None:
            return
        ids = set(class_ids or [])
        for job_id, cid in list(self._jobs.items()):
            if cid not in ids:
                continue
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            self._jobs.pop(job_id, None)
        for job_id, (cid, _wd) in list(self._reminder_jobs.items()):
            if cid not in ids:
                continue
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            self._reminder_jobs.pop(job_id, None)

    async def _api_delete_class(self, class_id: str):
        await self.store.ensure_loaded()
        async with self._class_settings_lock:
            if self.store.get_class(class_id) is None:
                return error_response("班级不存在", status_code=404)
            await self._cleanup_class_jobs([class_id])
            ok = await self.store.remove_class(class_id)
            if not ok:
                return error_response("班级不存在", status_code=404)
            return json_response({"deleted": True})

    async def _api_get_schedule(self, class_id: str):
        await self.store.ensure_loaded()
        if self.store.get_class(class_id) is None:
            return error_response("班级不存在", status_code=404)
        data = {}
        for i in range(7):
            data[str(i)] = [asdict_l(l) for l in self.store.get_day(class_id, i)]
        return json_response({"schedule": data})

    async def _api_save_schedule(self, class_id: str):
        await self.store.ensure_loaded()
        if self.store.get_class(class_id) is None:
            return error_response("班级不存在", status_code=404)
        payload = await request.json(default={})
        schedule = payload.get("schedule")
        if not isinstance(schedule, dict):
            return error_response("schedule 必须是对象", status_code=400)
        for key, lessons in schedule.items():
            try:
                weekday = int(key)
            except (TypeError, ValueError):
                continue
            if not (0 <= weekday <= 6):
                continue
            lesson_list = []
            for item in lessons if isinstance(lessons, list) else []:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                try:
                    lesson_list.append(Lesson(
                        name=str(item["name"]),
                        start_section=int(item.get("start_section", 1)),
                        end_section=int(item.get("end_section", 1)),
                        teacher=str(item.get("teacher", "")),
                        location=str(item.get("location", "")),
                        weeks=[int(w) for w in item.get("weeks", [])],
                        note=str(item.get("note", "")),
                    ))
                except (TypeError, ValueError):
                    continue
            self.store.set_lessons(class_id, weekday, lesson_list)
        await self.store.save_schedule(class_id)
        # 课表变更后重建上课前提醒任务
        sc = self.store.get_class(class_id)
        if sc is not None:
            await self._resync_class_reminders(sc)
        return json_response({"saved": True})

    # ------------------------------------------------------------------
    # Web API：广告位
    # ------------------------------------------------------------------

    AD_CONTENT_MAX = 60
    AD_SCOPE_LABELS = {"all": "全部班级", "school": "指定学校", "class": "指定班级"}

    def _ad_json(self, ad: Ad) -> dict:
        """广告对外 JSON：附带曝光统计与投放范围的展示名。"""
        d = ad.to_dict()
        d["stats"] = self.store.ad_stats().get(ad.ad_id, {"class_days": 0, "days": 0})
        scope_name = ""
        if ad.scope == "school":
            school = self.store.get_school(ad.scope_id)
            scope_name = school.name if school else "（学校已删除）"
        elif ad.scope == "class":
            sc = self.store.get_class(ad.scope_id)
            scope_name = sc.display_name if sc else "（班级已删除）"
        d["scope_name"] = scope_name or self.AD_SCOPE_LABELS.get(ad.scope, ad.scope)
        return d

    def _validate_ad_payload(self, payload: dict, existing: Optional[Ad] = None):
        """校验广告新增/编辑的提交内容，返回 (fields, error_message)。"""
        fields: dict = {}
        if existing is None or "content" in payload:
            content = str(payload.get("content", "") or "")
            content = re.sub(r"\s+", " ", content).strip()
            if not content:
                return {}, "广告文案不能为空"
            if len(content) > self.AD_CONTENT_MAX:
                return {}, f"广告文案不能超过 {self.AD_CONTENT_MAX} 个字"
            lowered = content.lower()
            if "http://" in lowered or "https://" in lowered or "www." in lowered:
                return {}, "广告文案不要带链接（外链易触发平台风控）"
            fields["content"] = content
        if "advertiser" in payload:
            fields["advertiser"] = str(payload.get("advertiser", "") or "").strip()[:40]
        if "category" in payload:
            fields["category"] = str(payload.get("category", "") or "").strip()[:20] or "其他"
        if "weight" in payload:
            try:
                weight = int(payload.get("weight", 1))
            except (TypeError, ValueError):
                return {}, "权重必须是 1–99 的整数"
            if not (1 <= weight <= 99):
                return {}, "权重必须是 1–99 的整数"
            fields["weight"] = weight
        for key, label in (("start_date", "开始日期"), ("end_date", "结束日期")):
            if key in payload:
                value = str(payload.get(key, "") or "").strip()
                if value:
                    try:
                        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                            raise ValueError
                        date.fromisoformat(value)
                    except ValueError:
                        return {}, f"{label}格式应为 YYYY-MM-DD"
                fields[key] = value
        if "status" in payload:
            status = str(payload.get("status", "") or "").strip()
            if status not in ("active", "paused"):
                return {}, "状态只能是 active 或 paused"
            fields["status"] = status
        if "scope" in payload:
            scope = str(payload.get("scope", "") or "all").strip() or "all"
            if scope not in ("all", "school", "class"):
                return {}, "投放范围只能是全部班级 / 指定学校 / 指定班级"
            fields["scope"] = scope
        if "scope_id" in payload or "scope" in payload:
            scope = fields.get("scope", existing.scope if existing is not None else "all")
            raw_scope_id = payload.get("scope_id", "") if "scope_id" in payload else (existing.scope_id if existing is not None else "")
            scope_id = str(raw_scope_id or "").strip()
            if scope == "all":
                scope_id = ""
            elif scope == "school":
                if not self.store.get_school(scope_id):
                    return {}, "请选择有效的学校"
            else:
                if not self.store.get_class(scope_id):
                    return {}, "请选择有效的班级"
            fields["scope_id"] = scope_id
        if "review_note" in payload:
            fields["review_note"] = str(payload.get("review_note", "") or "").strip()[:200]
        start = fields.get("start_date", existing.start_date if existing is not None else "")
        end = fields.get("end_date", existing.end_date if existing is not None else "")
        if start and end and start > end:
            return {}, "结束日期不能早于开始日期"
        return fields, ""

    async def _api_list_ads(self):
        await self.store.ensure_loaded()
        return json_response({
            "ads": [self._ad_json(a) for a in self.store.list_ads()],
            "enabled": bool(self.config.get("enable_ads", True)),
            "today": self._local_now().date().isoformat(),
        })

    async def _api_create_ad(self):
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        fields, err = self._validate_ad_payload(payload)
        if err:
            return error_response(err, status_code=400)
        fields.setdefault("status", "active")
        fields.setdefault("scope", "all")
        fields.setdefault("weight", 1)
        async with self._class_settings_lock:
            ad = await self.store.add_ad(**fields)
            return json_response({"ad": self._ad_json(ad)})

    async def _api_update_ad(self, ad_id: str):
        await self.store.ensure_loaded()
        existing = self.store.get_ad(ad_id)
        if existing is None:
            return error_response("广告不存在", status_code=404)
        payload = await request.json(default={})
        fields, err = self._validate_ad_payload(payload, existing)
        if err:
            return error_response(err, status_code=400)
        async with self._class_settings_lock:
            ad = await self.store.update_ad(ad_id, **fields)
            if ad is None:
                return error_response("广告不存在", status_code=404)
            return json_response({"ad": self._ad_json(ad)})

    async def _api_delete_ad(self, ad_id: str):
        await self.store.ensure_loaded()
        async with self._class_settings_lock:
            ok = await self.store.remove_ad(ad_id)
            if not ok:
                return error_response("广告不存在", status_code=404)
            return json_response({"deleted": True})

    async def _api_report_ad(self, ad_id: str):
        await self.store.ensure_loaded()
        async with self._class_settings_lock:
            ad = await self.store.report_ad(ad_id)
            if ad is None:
                return error_response("广告不存在", status_code=404)
            return json_response({"ad": self._ad_json(ad), "paused": ad.status == "paused"})

    async def _api_preview_ads(self):
        """预览指定日期（默认今天推送）各班级将展示的广告，不写任何曝光记录。"""
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        day = self._local_now().date()
        raw_date = str(payload.get("date", "") or "").strip()
        if raw_date:
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw_date):
                    raise ValueError
                day = date.fromisoformat(raw_date)
            except ValueError:
                return error_response("日期格式应为 YYYY-MM-DD", status_code=400)
        class_id = str(payload.get("class_id", "") or "").strip()
        classes = self.store.list_classes()
        if class_id:
            sc = self.store.get_class(class_id)
            if sc is None:
                return error_response("班级不存在", status_code=404)
            classes = [sc]
        global_enabled = bool(self.config.get("enable_ads", True))
        items = []
        for sc in classes:
            entry = {
                "class_id": sc.class_id,
                "class_name": sc.display_name,
                "ad_id": "",
                "content": "",
                "advertiser": "",
                "line": "",
                "reason": "",
            }
            if not global_enabled:
                entry["reason"] = "全局广告开关已关闭"
            elif not getattr(sc, "show_ads", True):
                entry["reason"] = "该班级已关闭广告"
            else:
                ad = self.store.pick_ad_for_class(sc, day)
                if ad is None:
                    entry["reason"] = "暂无可用广告（广告库为空 / 已暂停 / 不在投放期 / 不在投放范围）"
                else:
                    entry["ad_id"] = ad.ad_id
                    entry["content"] = ad.content
                    entry["advertiser"] = ad.advertiser
                    entry["line"] = self._ad_line(ad)
            items.append(entry)
        return json_response({"date": day.isoformat(), "items": items})

    async def _api_recognize_schedule(self):
        """识别课表图片（body: {class_id, image_base64}），返回识别到的课程列表。"""
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        class_id = str(payload.get("class_id", "") or "")
        image_base64 = str(payload.get("image_base64", "") or "")
        if not class_id:
            return error_response("缺少 class_id", status_code=400)
        sc = self.store.get_class(class_id)
        if sc is None:
            return error_response("班级不存在", status_code=404)
        if not image_base64:
            return error_response("缺少图片数据", status_code=400)

        image_url = _base64_to_url(image_base64)
        try:
            text = await recognizer.recognize_image_urls(
                self.context, [image_url], recognizer.SCHEDULE_IMAGE_PROMPT
            )
            lessons = recognizer.parse_schedule_result(text)
        except recognizer.RecognitionError as e:
            return error_response(str(e), status_code=422)
        return json_response({"lessons": lessons, "class_id": class_id})

    async def _api_recognize_section_times(self):
        """识别作息表图片，返回节次时间映射。"""
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        image_base64 = str(payload.get("image_base64", "") or "")
        if not image_base64:
            return error_response("缺少图片数据", status_code=400)
        image_url = _base64_to_url(image_base64)
        try:
            text = await recognizer.recognize_image_urls(
                self.context, [image_url], recognizer.SECTION_TIMES_IMAGE_PROMPT
            )
            times = recognizer.parse_section_times_result(text)
        except recognizer.RecognitionError as e:
            return error_response(str(e), status_code=422)
        return json_response({"section_times": times})

    async def _api_recognize_calendar(self):
        """识别校历图片，返回校历信息。"""
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        image_base64 = str(payload.get("image_base64", "") or "")
        if not image_base64:
            return error_response("缺少图片数据", status_code=400)
        image_url = _base64_to_url(image_base64)
        try:
            text = await recognizer.recognize_image_urls(
                self.context, [image_url], recognizer.CALENDAR_IMAGE_PROMPT
            )
            calendar = recognizer.parse_calendar_result(text)
        except recognizer.RecognitionError as e:
            return error_response(str(e), status_code=422)
        return json_response({"calendar": calendar})


def _base64_to_url(image_base64: str) -> str:
    """把 base64 数据转成 llm_generate 可识别的 base64:// 格式。"""
    s = image_base64.strip()
    if s.startswith("base64://"):
        return s
    if s.startswith("data:"):
        # 形如 data:image/png;base64,xxxx
        return "base64://" + s.split(",", 1)[-1]
    return "base64://" + s


def asdict_l(lesson: Lesson) -> dict:
    return {
        "name": lesson.name,
        "start_section": lesson.start_section,
        "end_section": lesson.end_section,
        "teacher": lesson.teacher,
        "location": lesson.location,
        "weeks": lesson.weeks,
        "note": lesson.note,
    }
