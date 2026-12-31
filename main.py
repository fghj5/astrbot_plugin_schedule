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

import re
from datetime import datetime, timedelta

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request

from .schedule_store import WEEKDAY_NAMES, Lesson, SchoolClass, ScheduleStore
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
            if sc.enable_push and sc.group_umo:
                await self._register_class_cron(sc)

    async def _register_class_cron(self, sc: SchoolClass):
        cron = self.context.cron_manager
        if cron is None:
            return
        job_name = JOB_PREFIX + sc.class_id
        # 幂等
        try:
            jobs = await cron.list_jobs()
            for j in jobs:
                if getattr(j, "name", None) == job_name:
                    self._jobs[j.job_id] = sc.class_id
                    return
        except Exception:  # noqa: BLE001
            pass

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
        """绑定/解绑群聊后重建该班级的定时任务（先删旧 job 再按需注册）。"""
        cron = self.context.cron_manager
        if cron is None:
            return
        # 删除该班级已注册的旧 job
        job_name = JOB_PREFIX + sc.class_id
        for job_id, cid in list(self._jobs.items()):
            if cid != sc.class_id:
                continue
            try:
                await cron.delete_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            self._jobs.pop(job_id, None)

        # 若全局推送开启、班级启用推送且已绑定群聊，则重新注册
        if self.config.get("enable_push", True) and sc.enable_push and sc.group_umo:
            await self._register_class_cron(sc)
        await self._resync_class_reminders(sc)

    async def _push_class(self, class_id: str):
        """推送指定班级的课表到其绑定的群聊。"""
        await self.store.ensure_loaded()
        sc = self.store.get_class(class_id)
        if sc is None:
            return

        if not sc.group_umo:
            logger.warning(f"[课表助手] 班级 {sc.display_name} 未绑定群聊，跳过推送。")
            return

        advance = sc.advance_days if sc.advance_days is not None else int(self.config.get("advance_days", 1))
        target_date = datetime.now() + timedelta(days=advance)
        text = self._render_for_class_date(sc, target_date, advance)

        try:
            await self.context.send_message(sc.group_umo, [Plain(text=text)])
            logger.info(f"[课表助手] 已推送 {sc.display_name} 课表到群 {sc.bound_group}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"[课表助手] 推送 {sc.display_name} 失败（{sc.group_umo}）: {e}")

    # ------------------------------------------------------------------
    # 上课前提醒（每节课开课前 N 分钟）
    # ------------------------------------------------------------------

    async def _register_all_reminders(self):
        """为所有启用推送且绑定群聊的班级注册上课前提醒任务。"""
        if not self.config.get("enable_class_reminder", True):
            logger.info("[课表助手] 上课前提醒已关闭。")
            return
        if not self.config.get("enable_push", True):
            return
        for sc in self.store.list_classes():
            if sc.enable_push and sc.group_umo:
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
                    exists = any(getattr(j, "name", None) == job_name for j in jobs)
                except Exception:  # noqa: BLE001
                    exists = False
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
        if sc is None:
            return
        if not sc.group_umo:
            return

        now = datetime.now()
        week = self._current_teaching_week(now)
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
        try:
            await self.context.send_message(sc.group_umo, [Plain(text=text)])
        except Exception as e:  # noqa: BLE001
            logger.error(f"[课表助手] 上课前提醒 {sc.display_name} 失败: {e}")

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

        # 若开启提醒、班级启用推送且已绑定群聊，则重新注册
        if (
            self.config.get("enable_class_reminder", True)
            and self.config.get("enable_push", True)
            and sc.enable_push
            and sc.group_umo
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

        week = self._current_teaching_week(target_date)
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

    def _current_teaching_week(self, target_date: datetime) -> int:
        semester_start = self.config.get("semester_start", "")
        if semester_start:
            try:
                start = datetime.strptime(semester_start, "%Y-%m-%d")
            except ValueError:
                return 1
            monday = start - timedelta(days=start.weekday())
            target_monday = target_date - timedelta(days=target_date.weekday())
            return max((target_monday - monday).days // 7 + 1, 1)
        return 1

    def _render_week_all(self, sc: SchoolClass) -> str:
        section_times = self.store.get_section_times(sc.class_id)
        lines = [f"📅 {sc.display_name} 本周课表", "━━━━━━━━━━━━━━━━━━"]
        for i, name in enumerate(WEEKDAY_NAMES):
            lessons = self.store.get_day(sc.class_id, i)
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
        """查看课表。用法：/课表 [班级] [今天|明天|周一|全部]"""
        await self.store.ensure_loaded()
        yield event.plain_result(self._handle_query(event.message_str))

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
        # 解析参数：/课表 [班级] [星期/今天/明天/全部]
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
        now = datetime.now()
        return self._render_for_class_date(sc, now, 0)

    def _query_class(self, sc, arg: str) -> str:
        sc = sc or self._default_class()
        if sc is None:
            return "还没有班级，请先在 WebUI 管理页面中添加班级。"

        if arg == "全部":
            return self._render_week_all(sc)

        now = datetime.now()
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
        """识别作息表图片并预览。用法：/识别作息 [班级名] + 发送作息表图片"""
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
            "times": times,
        }

        lines = [f"🔍 识别到「{sc.display_name}」作息时间 {len(times)} 个节次，请确认：", ""]
        for section in sorted(times):
            lines.append(f"  第 {section} 节：{times[section]}")
        lines.append("")
        lines.append("确认无误请回复 /确认导入；取消请回复 /取消导入。")
        yield event.plain_result("\n".join(lines))

    @filter.command("识别校历")
    async def cmd_recognize_calendar(self, event: AstrMessageEvent):
        """识别校历图片并预览。用法：/识别校历 + 发送校历图片"""
        await self.store.ensure_loaded()

        try:
            text = await recognizer.recognize_image(self.context, event, recognizer.CALENDAR_IMAGE_PROMPT)
            calendar = recognizer.parse_calendar_result(text)
        except recognizer.RecognitionError as e:
            yield event.plain_result(f"❌ 识别失败：{e}")
            return

        self._pending[event.unified_msg_origin] = {
            "kind": "calendar",
            "calendar": calendar,
        }

        lines = ["🔍 识别到校历信息，请确认：", ""]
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
            class_id = pending["class_id"]
            sc = self.store.get_class(class_id)
            if sc is None:
                yield event.plain_result("班级不存在，可能已被删除。")
                return
            for section, time_range in pending["times"].items():
                self.store.set_section_time(class_id, section, time_range)
            await self.store.save_section_times(class_id)
            yield event.plain_result(f"✅ 已更新「{sc.display_name}」的节次时间。")

        elif kind == "calendar":
            calendar = pending["calendar"]
            semester_start = calendar.get("semester_start", "")
            if semester_start and re.fullmatch(r"\d{4}-\d{2}-\d{2}", semester_start):
                self.config["semester_start"] = semester_start
            yield event.plain_result(
                "✅ 已更新校历信息。\n"
                + (f"开学日期：{semester_start}" if semester_start else "")
            )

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
        """设置节次时间。用法：/设置节次时间 <班级> <节次> <时间段>"""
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
        try:
            section = int(args[1])
        except ValueError:
            yield event.plain_result("节次必须是数字。")
            return
        time_range = args[2]
        if not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", time_range):
            yield event.plain_result("时间段格式应为 08:00-08:45。")
            return
        self.store.set_section_time(sc.class_id, section, time_range)
        await self.store.save_section_times(sc.class_id)
        yield event.plain_result(f"已设置 {sc.display_name} 第 {section} 节时间为 {time_range}。")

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
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes", self._api_list_classes, ["GET"], "列出所有班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/create", self._api_create_class, ["POST"], "创建班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/update", self._api_update_class, ["POST"], "更新班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/delete", self._api_delete_class, ["POST"], "删除班级")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/schedule", self._api_get_schedule, ["GET"], "获取班级课表")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/schedule", self._api_save_schedule, ["POST"], "保存班级课表")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/section_times", self._api_get_section_times, ["GET"], "获取节次时间")
        self.context.register_web_api(f"/{PLUGIN_NAME}/classes/<class_id>/section_times", self._api_save_section_times, ["POST"], "保存节次时间")
        self.context.register_web_api(f"/{PLUGIN_NAME}/recognize/schedule", self._api_recognize_schedule, ["POST"], "识别课表图片")
        self.context.register_web_api(f"/{PLUGIN_NAME}/recognize/section_times", self._api_recognize_section_times, ["POST"], "识别作息表图片")
        self.context.register_web_api(f"/{PLUGIN_NAME}/recognize/calendar", self._api_recognize_calendar, ["POST"], "识别校历图片")

    async def _api_list_classes(self):
        await self.store.ensure_loaded()
        return json_response({"classes": [c.to_dict() for c in self.store.list_classes()]})

    async def _api_create_class(self):
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        school = str(payload.get("school", "")).strip()
        class_name = str(payload.get("class_name", "")).strip()
        if not school and not class_name:
            return error_response("学校名和班级名不能同时为空", status_code=400)
        sc = await self.store.add_class(school, class_name)
        return json_response({"class": sc.to_dict()})

    async def _api_update_class(self, class_id: str):
        await self.store.ensure_loaded()
        payload = await request.json(default={})
        fields = {}
        for k in ("school", "class_name", "group_umo", "group_id", "push_hour", "push_minute", "advance_days", "class_reminder_minutes", "enable_push"):
            if k in payload:
                fields[k] = payload[k]
        sc = await self.store.update_class(class_id, **fields)
        if sc is None:
            return error_response("班级不存在", status_code=404)
        await self._resync_class_cron(sc)
        return json_response({"class": sc.to_dict()})

    async def _api_delete_class(self, class_id: str):
        await self.store.ensure_loaded()
        # 先清理该班级的定时任务
        cron = self.context.cron_manager
        if cron is not None:
            for job_id, cid in list(self._jobs.items()):
                if cid == class_id:
                    try:
                        await cron.delete_job(job_id)
                    except Exception:  # noqa: BLE001
                        pass
                    self._jobs.pop(job_id, None)
            for job_id, (cid, _wd) in list(self._reminder_jobs.items()):
                if cid == class_id:
                    try:
                        await cron.delete_job(job_id)
                    except Exception:  # noqa: BLE001
                        pass
                    self._reminder_jobs.pop(job_id, None)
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

    async def _api_get_section_times(self, class_id: str):
        await self.store.ensure_loaded()
        if self.store.get_class(class_id) is None:
            return error_response("班级不存在", status_code=404)
        return json_response({"section_times": self.store.get_section_times(class_id)})

    async def _api_save_section_times(self, class_id: str):
        await self.store.ensure_loaded()
        if self.store.get_class(class_id) is None:
            return error_response("班级不存在", status_code=404)
        payload = await request.json(default={})
        times = payload.get("section_times")
        if not isinstance(times, dict):
            return error_response("section_times 必须是对象", status_code=400)
        for k, v in times.items():
            try:
                section = int(k)
            except (TypeError, ValueError):
                continue
            if 1 <= section <= 30:
                self.store.set_section_time(class_id, section, str(v))
        await self.store.save_section_times(class_id)
        # 节次时间变更后重建上课前提醒任务
        sc = self.store.get_class(class_id)
        if sc is not None:
            await self._resync_class_reminders(sc)
        return json_response({"saved": True})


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
        # 若识别出开学日期，直接更新全局配置
        semester_start = calendar.get("semester_start", "")
        if semester_start and re.fullmatch(r"\d{4}-\d{2}-\d{2}", semester_start):
            self.config["semester_start"] = semester_start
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
