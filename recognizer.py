"""图片识别模块：课表图、作息表图、校历图的视觉识别与结构化解析。

本模块负责：
1. 从消息事件中提取图片（``Image`` 组件的 url / file / 本地路径）。
2. 调用 AstrBot 已配置的多模态 LLM（``context.llm_generate``）识别图片内容。
3. 把 LLM 返回的 JSON 解析成结构化数据（课程列表 / 节次时间映射 / 校历信息）。

要求 LLM 返回**严格 JSON**，本模块对返回结果做容错解析（剥离代码块、
提取最外层 JSON 对象），解析失败时抛 ``RecognitionError``。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import date
from typing import Any, Dict, List, Optional

logger = logging.getLogger("astrbot_plugin_schedule")


class RecognitionError(Exception):
    """图片识别或解析失败。"""


# ----------------------------------------------------------------------
# 图片提取
# ----------------------------------------------------------------------


def extract_images(event) -> List[str]:
    """从消息事件中提取图片，返回可用于 LLM 识别的 url / 本地路径列表。

    优先取 ``Image.url``（http/https），其次 ``Image.file``，最后尝试
    ``convert_to_file_path()`` 得到本地路径。
    """
    images: List[str] = []
    try:
        components = event.get_messages()
    except Exception:  # noqa: BLE001
        components = []
    if not components:
        try:
            components = getattr(event.message_obj, "message", []) or []
        except Exception:  # noqa: BLE001
            components = []

    for comp in components:
        if isinstance(comp, dict):
            if str(comp.get("type", "")).lower() != "image":
                continue
            data = comp.get("data", {}) or {}
            url = data.get("url") or data.get("file")
        else:
            # Image 组件对象
            cls_name = comp.__class__.__name__.lower()
            if "image" not in cls_name:
                continue
            url = getattr(comp, "url", None) or getattr(comp, "file", None)
            if not url:
                try:
                    url = comp.convert_to_file_path()
                except Exception:  # noqa: BLE001
                    url = None
        if url:
            images.append(str(url))
    return images


# ----------------------------------------------------------------------
# 识别 Prompt（要求 LLM 输出严格 JSON）
# ----------------------------------------------------------------------

SCHEDULE_IMAGE_PROMPT = """你是一名课表识别助手。请识别这张**课表图片**，提取所有课程信息。

课表图片通常是表格形式：行是「第几节课/时间段」，列是「周一~周日」，交叉处是课程。请识别出每一节课，包括：课程名称、星期几、起始节次、结束节次、上课地点、任课教师、上课周次（如果有标注单双周或周次范围）。

请**只输出一个 JSON 数组**，不要输出任何解释文字、不要用 markdown 代码块包裹。格式如下：

[
  {"name": "高等数学", "weekday": 0, "start_section": 1, "end_section": 2, "location": "一教301", "teacher": "张三", "weeks": [1,2,3,4]},
  {"name": "大学英语", "weekday": 1, "start_section": 3, "end_section": 4, "location": "二教202", "teacher": "李四", "weeks": []}
]

字段说明：
- name：课程名称（字符串，必填）
- weekday：星期几，0=周一，1=周二，2=周三，3=周四，4=周五，5=周六，6=周日（整数）
- start_section：起始节次（整数）
- end_section：结束节次（整数）
- location：上课地点（字符串，可空）
- teacher：任课教师（字符串，可空）
- weeks：上课周次（整数数组，如 [1,2,3,4]；如果整学期每周都上，用空数组 []；单周用 [1,3,5,7...]，双周用 [2,4,6,8...]）

如果某节课缺少地点或教师，对应字段填空字符串。请尽可能完整地识别所有课程。"""


SECTION_TIMES_IMAGE_PROMPT = """你是一名作息表识别助手。请识别这张**作息表图片**，提取每节课（第几节）对应的上课时间段。

作息表通常列出「第1节 08:00-08:45」「第2节 08:55-09:40」这样的对应关系。

请**只输出一个 JSON 对象**，不要输出任何解释文字、不要用 markdown 代码块包裹。格式如下：

{"1": "08:00-08:45", "2": "08:55-09:40", "3": "10:00-10:45", "4": "10:55-11:40"}

键是节次（字符串数字），值是时间段（HH:MM-HH:MM 格式）。请尽可能完整地识别所有节次的时间。"""


CALENDAR_IMAGE_PROMPT = """你是一名校历识别助手。请识别这张**校历图片**，提取本学期的关键日期信息。

请**只输出一个 JSON 对象**，不要输出任何解释文字、不要用 markdown 代码块包裹。格式如下：

{"semester_start": "2026-02-23", "semester_end": "2026-07-05", "notes": ["2月24日正式上课", "5月1日-5月5日劳动节放假"]}

字段说明：
- semester_start：本学期第 1 教学周的正式开课日期，格式 YYYY-MM-DD（字符串）。有报到或返校日期时，优先取正式上课日期。年份须从图片中确认。
- semester_end：本学期结束日期，格式 YYYY-MM-DD（字符串，可空）
- notes：其他关键信息（如放假安排、调休日期等），字符串数组，可空

如果图片中没有明确标注日期，相应字段填空字符串。"""


# ----------------------------------------------------------------------
# 结果解析
# ----------------------------------------------------------------------


def _extract_json(text: str) -> Any:
    """从 LLM 返回文本中容错地提取 JSON 对象/数组。

    依次尝试：整体解析 -> 剥离 markdown 代码块 -> 正则提取最外层 JSON。
    """
    if not text:
        raise RecognitionError("识别结果为空")
    text = text.strip()

    # 1. 直接解析
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        pass

    # 2. 剥离 markdown 代码块
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except Exception:  # noqa: BLE001
            pass

    # 3. 提取最外层 JSON 数组或对象
    for start, end in (("[", "]"), ("{", "}")):
        si = text.find(start)
        if si == -1:
            continue
        ei = text.rfind(end)
        if ei > si:
            try:
                return json.loads(text[si : ei + 1])
            except Exception:  # noqa: BLE001
                continue

    raise RecognitionError("无法解析识别结果中的 JSON")


def parse_schedule_result(text: str) -> List[Dict[str, Any]]:
    """解析课表识别结果，返回课程 dict 列表。"""
    data = _extract_json(text)
    if isinstance(data, dict):
        # 容错：有些模型可能返回 {"courses": [...]} 或 {"lessons": [...]}
        for key in ("courses", "lessons", "schedule", "data", "result"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise RecognitionError("课表识别结果不是列表")

    lessons: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        try:
            weekday = int(item.get("weekday", 0))
            if not (0 <= weekday <= 6):
                continue
            lessons.append({
                "name": str(item["name"]).strip(),
                "weekday": weekday,
                "start_section": int(item.get("start_section", 1) or 1),
                "end_section": int(item.get("end_section", 1) or 1),
                "location": str(item.get("location", "") or "").strip(),
                "teacher": str(item.get("teacher", "") or "").strip(),
                "weeks": [int(w) for w in (item.get("weeks") or []) if isinstance(w, (int, float))],
            })
        except (TypeError, ValueError):
            continue

    if not lessons:
        raise RecognitionError("未能从图片中识别出任何课程")
    return lessons


def parse_section_times_result(text: str) -> Dict[int, str]:
    """解析作息表识别结果，返回 {节次: 时间段} 映射。"""
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise RecognitionError("作息表识别结果不是对象")

    times: Dict[int, str] = {}
    for k, v in data.items():
        try:
            section = int(k)
        except (TypeError, ValueError):
            continue
        time_str = str(v).strip()
        if re.fullmatch(r"\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}", time_str):
            times[section] = time_str.replace(" ", "")
    if not times:
        raise RecognitionError("未能从图片中识别出有效的作息时间")
    return times


def parse_calendar_result(text: str) -> Dict[str, Any]:
    """解析校历识别结果，返回 {semester_start, semester_end, notes}。"""
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise RecognitionError("校历识别结果不是对象")
    raw_start = str(data.get("semester_start") or "").strip()
    semester_start = _normalize_calendar_date(raw_start)
    return {
        "semester_start": semester_start,
        "unverified_semester_start": raw_start if not semester_start else "",
        "semester_end": _normalize_calendar_date(str(data.get("semester_end") or "")),
        "notes": [str(n).strip() for n in (data.get("notes") or []) if str(n).strip()],
    }


def _normalize_calendar_date(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip()
    # 容许明确的年、月、日和附带的星期，保留对模糊日期的人工确认。
    value = re.sub(r"\s*\(?(?:星期|周)[一二三四五六日天]\)?\s*$", "", value)
    match = re.fullmatch(r"([0-9]{4})\s*([-/.年])\s*([0-9]{1,2})\s*([-/.月])\s*([0-9]{1,2})\s*([日号]?)", value)
    if not match:
        return ""
    year, first_separator, month, second_separator, day, suffix = match.groups()
    if (first_separator, second_separator) != ("年", "月") and (first_separator != second_separator or suffix):
        return ""
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return ""


# ----------------------------------------------------------------------
# 识别入口
# ----------------------------------------------------------------------


async def _resolve_provider_id(context, event=None) -> str:
    """获取可用的 chat provider id。优先取事件会话的模型，否则取默认模型。"""
    if event is not None:
        try:
            return await context.get_current_chat_provider_id(umo=event.unified_msg_origin)
        except Exception:  # noqa: BLE001
            pass

    # 无 event（如 Web API 场景）：按多种方式取默认 CHAT_COMPLETION provider
    # 方式 1：get_using_provider_async(ProviderType.CHAT_COMPLETION)
    try:
        from astrbot.core.provider import ProviderType
    except Exception:  # noqa: BLE001
        ProviderType = None
    if ProviderType is not None:
        try:
            prov = await context.get_using_provider_async(ProviderType.CHAT_COMPLETION)
            if prov is not None:
                meta = prov.meta()
                if meta is not None and getattr(meta, "id", None):
                    return str(meta.id)
        except Exception:  # noqa: BLE001
            pass

    # 方式 2：provider_manager.provider_insts（第一个已加载的聊天 provider）
    try:
        pm = getattr(context, "provider_manager", None)
        insts = getattr(pm, "provider_insts", None)
        if insts:
            meta = insts[0].meta()
            if meta is not None and getattr(meta, "id", None):
                return str(meta.id)
    except Exception:  # noqa: BLE001
        pass

    # 方式 3：get_all_providers()（返回所有文本生成 provider）
    try:
        provs = context.get_all_providers()
        if provs:
            meta = provs[0].meta()
            if meta is not None and getattr(meta, "id", None):
                return str(meta.id)
    except Exception:  # noqa: BLE001
        pass

    raise RecognitionError("未找到可用的对话模型，请先在「模型提供商」中配置。")


async def recognize_image(context, event, prompt: str, system_prompt: str = "") -> str:
    """调用 AstrBot 已配置的多模态 LLM 识别图片，返回识别文本。

    Args:
        context: Star 的 context（提供 get_current_chat_provider_id / llm_generate）。
        event: AstrMessageEvent，用于提取图片和当前会话 provider。
        prompt: 识别提示词。
        system_prompt: 系统提示词（可选）。

    Raises:
        RecognitionError: 无图片 / 无可用模型 / 调用失败。
    """
    images = extract_images(event)
    if not images:
        raise RecognitionError("没有在消息中找到图片，请发送图片后重试。")

    provider_id = await _resolve_provider_id(context, event)

    try:
        llm_resp = await context.llm_generate(
            chat_provider_id=provider_id,
            prompt=prompt,
            image_urls=images,
            system_prompt=system_prompt or "你是一名准确、严谨的表格识别助手。",
        )
    except Exception as e:  # noqa: BLE001
        raise RecognitionError(f"识别调用失败：{e}")

    text = getattr(llm_resp, "completion_text", None)
    if not text:
        raise RecognitionError("模型未返回识别结果")
    return text


async def recognize_image_urls(context, image_urls: list, prompt: str, system_prompt: str = "") -> str:
    """直接按图片 url/base64 列表调用 LLM 识别（供 Web API 使用，无需 event）。

    Args:
        context: Star 的 context。
        image_urls: 图片列表，支持 http/https、base64://、本地路径。
        prompt / system_prompt: 识别提示词。

    Raises:
        RecognitionError: 无图片 / 无可用模型 / 调用失败。
    """
    image_urls = [u for u in (image_urls or []) if u]
    if not image_urls:
        raise RecognitionError("没有收到图片数据。")

    provider_id = await _resolve_provider_id(context)

    try:
        llm_resp = await context.llm_generate(
            chat_provider_id=provider_id,
            prompt=prompt,
            image_urls=image_urls,
            system_prompt=system_prompt or "你是一名准确、严谨的表格识别助手。",
        )
    except Exception as e:  # noqa: BLE001
        raise RecognitionError(f"识别调用失败：{e}")

    text = getattr(llm_resp, "completion_text", None)
    if not text:
        raise RecognitionError("模型未返回识别结果")
    return text
