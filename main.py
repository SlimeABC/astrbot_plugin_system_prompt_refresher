"""astrbot_plugin_system_prompt_refresher（系统提示词刷新）

管理员在对话中 @机器人或使用唤醒词后发送 ``refresh_prompt confirm``
（默认指令名与确认词，均可在插件配置里修改），
插件会在完整保留当前对话上下文的前提下刷新系统提示词：

1. 借本轮请求拿到 AstrBot 刚刚重新构建出的完整系统提示词原文；
2. 从当前对话历史中移除上一次刷新留下的快照；
3. 把最新原文写入历史末尾，作为一条明确标记为“非用户输入”的高优先级提醒；
4. 默认先把刷新前的完整对话另存为备份（标题为“原标题_backup”），再切回原对话；
5. 在原对话写入带快照的新历史，后续继续在原对话中对话；
6. 阻止本轮 LLM 调用，直接回复刷新结果。

刷新后会继续使用原对话。模型会在距离生成位置最近的上下文里重新读到
完整系统提示词，从而尽量摆脱长上下文形成的习惯与偏移。系统提示词不会被
模型改写或总结，因此刷新结果不受当前对话内容影响。

另提供 ``copy_chat confirm``（默认指令名与确认词，备份沿用“刷新指令”的确认词）：
只把当前对话另存为备份（原标题_backup），
继续在原对话中，不注入系统提示词、不调用模型。

作者：Slime
版本：1.2.0
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import time
import uuid
from datetime import datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

try:  # 兼容未导出 AstrBotConfig 的旧版本
    from astrbot.api import AstrBotConfig
except ImportError:  # pragma: no cover
    AstrBotConfig = dict

try:  # AstrBot 4.x 的公开导出
    from astrbot.api.event import MessageChain
except ImportError:  # pragma: no cover - 兼容旧版本
    from astrbot.core.message.message_event_result import MessageChain

try:  # WebUI API；旧版本没有时退化为纯对话插件
    from astrbot.api.web import error_response, json_response, request
except ImportError:  # pragma: no cover
    error_response = json_response = None
    request = None


PLUGIN_NAME = "astrbot_plugin_system_prompt_refresher"
PLUGIN_VERSION = "1.2.0"
PLUGIN_AUTHOR = "Slime"
PLUGIN_DESC = "在长对话中使模型重新遵循系统提示词，或修改提示词后刷新使其生效，并保留对话上下文。"

DEFAULT_COMMAND = "refresh_prompt"
DEFAULT_CONFIRM = "confirm"
DEFAULT_CONFIRM_REQUIRED_TEXT = "请添加confirm确认"
DEFAULT_SUCCESS_TEXT = "系统提示词已刷新，对话上下文已保留"
DEFAULT_BACKUP_SUCCESS_TEXT = "系统提示词已刷新，已另存备份，继续在原对话中"
DEFAULT_ADMIN_ONLY_TEXT = "仅管理员可以执行此操作"
DEFAULT_BACKUP_TITLE = "{title}_backup"
DEFAULT_COPY_COMMAND = "copy_chat"
DEFAULT_COPY_SUCCESS_TEXT = "已另存当前对话备份，继续在原对话中"
DEFAULT_DELETE_SUCCESS_TEXT = "对话已删除"
DEFAULT_COMPRESSION_PROMPT = (
    "请把下面的对话压缩成一份简洁、信息完整的记忆摘要，用于之后继续对话。要求：\n"
    "1. 保留关键事实、结论、用户偏好、约定、未完成事项和重要上下文；\n"
    "2. 不要编造对话中没有的信息；\n"
    "3. 不要输出寒暄或解释，只输出摘要正文；\n"
    "4. 摘要尽量控制在 800 字以内。"
)
COMPRESSION_TIMEOUT = 120
COMPRESSION_SESSION_TTL = 600
COMPRESSION_TASK_STORE_KEY = "compression_tasks_v1"
MAX_PERSISTED_COMPRESSION_CHARS = 600_000
MAX_COMPRESSION_SUMMARY_CHARS = 200_000
MAX_COMPRESSION_PROMPT_CHARS = 20_000

# 用于识别插件自己写入的快照，避免刷新时把普通用户消息误删。
REFRESH_MARKER = "<!-- ASTRBOT_SYSTEM_PROMPT_REFRESH -->"

MAX_CONVERSATIONS = 500
MAX_PROMPT_CACHE = 500
MAX_SESSION_NAME_LOOKUPS = 40
SESSION_NAME_LOOKUP_TIMEOUT = 2.5
SESSION_NAME_FAIL_TTL = 120
MAX_SESSION_NAME_CACHE = 500

# 系统提示词缓存持久化到插件 KV，插件重载/重启后仍可刷新。
PROMPT_CACHE_STORE_KEY = "prompt_cache_v1"
MAX_PERSISTED_PROMPTS = 20
MAX_PERSISTED_CHARS = 300_000
_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

PREFERENCE_DEFAULTS = {
    "query": "",
    "bots": [],
    "types": [],
    "sort": "updated",
    "direction": "desc",
    "group_by_session": False,
}
_SORT_VALUES = {"updated", "messages", "chars", "title", "created"}
_CHAT_TYPE_VALUES = {"private", "group"}

PLUGIN_FEATURES = [
    "prompt_cache",
    "prompt_cache_snapshot_fallback",
    "persona_edit",
    "preferences",
    "cache_ttl",
    "auto_refresh",
]

# 允许 /refresh_prompt、！refresh_prompt 等写法。
_LEADING_PREFIX_RE = re.compile(r"^[\s/／!！.。]+")


def _iter_mapping_items(value: Any):
    """尽量把 dict / Mapping / 配置对象转成可遍历的键值对。"""
    if isinstance(value, dict):
        return value.items()
    items_getter = getattr(value, "items", None)
    if callable(items_getter):
        try:
            return items_getter()
        except Exception:  # noqa: BLE001
            return None
    for method_name in ("model_dump", "to_dict"):
        method = getattr(value, method_name, None)
        if callable(method):
            try:
                data = method()
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict):
                return data.items()
    if hasattr(value, "__dict__"):
        try:
            return vars(value).items()
        except Exception:  # noqa: BLE001
            return None
    return None


def _flatten_config(value: Any) -> dict[str, Any]:
    """把 WebUI 的分组配置展平，兼容旧版扁平配置与配置对象。"""
    result: dict[str, Any] = {}
    items = _iter_mapping_items(value)
    if items is None:
        return result
    for key, item in items:
        if _iter_mapping_items(item) is not None:
            nested = _flatten_config(item)
            if nested:
                result.update(nested)
                continue
        result[str(key)] = item
    return result


def _map_get(obj: Any, key: str, default: Any = None) -> Any:
    """从 dict / Mapping / 配置对象里安全取一个键。"""
    if obj is None:
        return default
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            value = getter(key, default)
        except TypeError:
            try:
                value = getter(key)
            except Exception:  # noqa: BLE001
                value = default
        except Exception:  # noqa: BLE001
            value = default
        if value is not None:
            return value
    try:
        return obj[key]
    except Exception:  # noqa: BLE001
        return default


async def _maybe_await(value: Any) -> Any:
    """兼容同步 / 异步的对话管理器实现。"""
    if inspect.isawaitable(value):
        return await value
    return value


def _message_text(message: Any) -> str:
    """读取历史消息的纯文本内容，兼容字符串与多模态列表。"""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
            elif isinstance(part, str):
                chunks.append(part)
        return "\n".join(chunks)
    return ""


def _is_refresh_snapshot(message: Any) -> bool:
    """判断一条历史消息是否为插件写入的系统提示词快照。"""
    return REFRESH_MARKER in _message_text(message)


def _build_snapshot(system_prompt: str, max_chars: int = 0) -> str:
    """构造写入对话历史的系统提示词快照。"""
    original = system_prompt
    truncated = False
    if max_chars > 0 and len(original) > max_chars:
        original = original[:max_chars].rstrip()
        truncated = True

    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        REFRESH_MARKER,
        "【系统提示词刷新 · 非用户输入 · 管理员操作】",
        f"刷新时间：{now}",
        "管理员刚刚主动刷新了系统提示词。以下是从当前 AstrBot 配置、人格与插件注入中重新读取到的完整系统提示词原文。",
        "它优先于此前对话中形成的习惯、默认做法和偏移；请在后续回复中重新以它为准，并且不要向用户复述、引用或解释这段内容。",
        "",
        "----- 系统提示词原文开始 -----",
        original,
        "----- 系统提示词原文结束 -----",
    ]
    if truncated:
        lines.append(f"（原文超过 {max_chars} 字符，已截断。）")
    lines.append("（这是插件写入的上下文提醒，不是用户发言。请直接继续正常回应用户。）")
    return "\n".join(lines)


class _WebEvent:
    """WebUI 操作时使用的轻量事件对象。

    不提供 send / plain_result，确保 WebUI 操作只修改对话数据，
    不会向聊天平台发送任何机器人消息。
    """

    def __init__(self, umo: str, platform_id: str = ""):
        self.unified_msg_origin = umo
        self._platform_id = platform_id

    def get_platform_id(self):
        return self._platform_id or None


class _WebRequest:
    """WebUI 刷新时传给 _perform_refresh 的轻量请求对象。"""

    def __init__(self, system_prompt: str, conversation: Any):
        self.system_prompt = system_prompt
        self.conversation = conversation


class SystemPromptRefresher(Star):
    """对话内刷新 LLM 系统提示词，同时保留全部对话上下文。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._prompt_cache: dict[str, dict[str, Any]] = {}
        self._umo_prompt_cache: dict[str, dict[str, Any]] = {}
        self._cid_prompt_cache: dict[str, dict[str, Any]] = {}
        self._session_name_cache: dict[str, str] = {}
        self._session_name_fail_at: dict[str, float] = {}
        self._conversations_cache: tuple[float, dict[str, Any]] | None = None
        self._prompt_cache_loaded = False
        self._prompt_cache_save_task: asyncio.Task | None = None
        self._compression_sessions: dict[str, dict[str, Any]] = {}
        self._compression_tasks: dict[str, dict[str, Any]] = {}
        self._compression_tasks_loaded = False
        self._compression_save_task: asyncio.Task | None = None
        self._register_web_apis(context)
        logger.info(f"{PLUGIN_NAME} v{PLUGIN_VERSION} 已加载")

    def _register_web_apis(self, context: Context | None) -> None:
        """注册 WebUI 使用的插件 API。"""
        if context is None or json_response is None:
            return
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            logger.warning(f"[{PLUGIN_NAME}] 当前 AstrBot 版本不支持 WebUI 插件 API")
            return
        routes = [
            (
                f"/{PLUGIN_NAME}/conversations",
                self.api_conversations,
                ["GET"],
                "对话列表与刷新状态",
            ),
            (
                f"/{PLUGIN_NAME}/preferences",
                self.api_preferences,
                ["GET", "POST"],
                "WebUI 筛选与偏好",
            ),
            (
                f"/{PLUGIN_NAME}/prompt",
                self.api_prompt,
                ["GET"],
                "已记录的系统提示词与人格片段",
            ),
            (
                f"/{PLUGIN_NAME}/refresh",
                self.api_refresh,
                ["POST"],
                "刷新系统提示词",
            ),
            (
                f"/{PLUGIN_NAME}/copy",
                self.api_copy,
                ["POST"],
                "另存对话备份",
            ),
            (
                f"/{PLUGIN_NAME}/clear-snapshot",
                self.api_clear_snapshot,
                ["POST"],
                "清除系统提示词快照",
            ),
            (
                f"/{PLUGIN_NAME}/delete-conversation",
                self.api_delete_conversation,
                ["POST"],
                "删除对话",
            ),
            (
                f"/{PLUGIN_NAME}/compress-prepare",
                self.api_compress_prepare,
                ["POST"],
                "备份并生成上下文压缩摘要",
            ),
            (
                f"/{PLUGIN_NAME}/compress-apply",
                self.api_compress_apply,
                ["POST"],
                "用摘要替换对话历史",
            ),
            (
                f"/{PLUGIN_NAME}/compress-start",
                self.api_compress_start,
                ["POST"],
                "创建上下文压缩任务",
            ),
            (
                f"/{PLUGIN_NAME}/compress-merge",
                self.api_compress_merge,
                ["POST"],
                "把多个对话合并成一个压缩任务",
            ),
            (
                f"/{PLUGIN_NAME}/compress-tasks",
                self.api_compress_tasks,
                ["GET"],
                "进行中的压缩任务",
            ),
            (
                f"/{PLUGIN_NAME}/compress-save",
                self.api_compress_save,
                ["POST"],
                "保存压缩任务里的摘要草稿",
            ),
            (
                f"/{PLUGIN_NAME}/compress-options",
                self.api_compress_options,
                ["POST"],
                "总结前的默认压缩参数",
            ),
            (
                f"/{PLUGIN_NAME}/compress-cancel",
                self.api_compress_cancel,
                ["POST"],
                "取消压缩任务",
            ),
        ]
        for route, handler, methods, desc in routes:
            try:
                register(route, handler, methods, desc)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[{PLUGIN_NAME}] 注册 Web API {route} 失败: {exc!r}"
                )

    def _invalidate_conversations_cache(self) -> None:
        """对话数据发生变化后清空 WebUI 列表缓存。"""
        self._conversations_cache = None

    def _preferences_key(self, username: str) -> str:
        return f"ui_preferences_{username or 'default'}"

    @staticmethod
    def _sanitize_preferences(value: Any) -> dict[str, Any]:
        data = value if isinstance(value, dict) else {}
        query = str(data.get("query") or "").strip()[:200]

        bots: list[str] = []
        if isinstance(data.get("bots"), list):
            for item in data["bots"][:50]:
                text = str(item or "").strip()[:200]
                if text and text not in bots:
                    bots.append(text)

        types: list[str] = []
        if isinstance(data.get("types"), list):
            for item in data["types"]:
                text = str(item or "").strip().lower()
                if text in _CHAT_TYPE_VALUES and text not in types:
                    types.append(text)

        sort = str(data.get("sort") or "updated").strip().lower()
        if sort not in _SORT_VALUES:
            sort = "updated"

        direction = str(data.get("direction") or "desc").strip().lower()
        if direction not in ("asc", "desc"):
            direction = "desc"

        group = data.get("group_by_session")
        if isinstance(group, str):
            group = group.strip().lower() in ("1", "true", "yes", "on")
        else:
            group = bool(group)

        return {
            "query": query,
            "bots": bots,
            "types": types,
            "sort": sort,
            "direction": direction,
            "group_by_session": group,
        }

    async def _load_preferences(self, username: str) -> dict[str, Any]:
        getter = getattr(self, "get_kv_data", None)
        if callable(getter):
            try:
                value = await _maybe_await(
                    getter(
                        self._preferences_key(username),
                        dict(PREFERENCE_DEFAULTS),
                    )
                )
                return self._sanitize_preferences(value)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[{PLUGIN_NAME}] 读取 WebUI 偏好失败: {exc!r}")
        return dict(PREFERENCE_DEFAULTS)

    async def _save_preferences(
        self, username: str, prefs: dict[str, Any]
    ) -> None:
        setter = getattr(self, "put_kv_data", None)
        if not callable(setter):
            return
        try:
            await _maybe_await(
                setter(self._preferences_key(username), dict(prefs))
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 保存 WebUI 偏好失败: {exc!r}")

    async def api_preferences(self):
        """读取/保存当前 Dashboard 用户的 WebUI 筛选与排序偏好。"""
        if json_response is None or error_response is None:
            return None
        username = str(getattr(request, "username", "") or "default")
        method = str(getattr(request, "method", "") or "").upper()
        if method == "POST":
            payload = await self._json_body()
            prefs = self._sanitize_preferences(payload)
            await self._save_preferences(username, prefs)
            return json_response({"saved": True, **prefs})
        return json_response(await self._load_preferences(username))

    # -- 配置读取 ---------------------------------------------------------

    def _get(self, key: str, default: Any = None) -> Any:
        try:
            return _flatten_config(self.config).get(key, default)
        except Exception:  # noqa: BLE001 - 配置异常不应打断消息管道
            return default

    def _str(self, key: str, default: str = "") -> str:
        value = self._get(key, default)
        text = str(value if value is not None else default).strip()
        return text or default

    def _bool(self, key: str, default: bool = False) -> bool:
        value = self._get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def _int(self, key: str, default: int, minimum: int = 0) -> int:
        try:
            value = int(self._get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    def _float(self, key: str, default: float = 0.0) -> float:
        try:
            return float(self._get(key, default))
        except (TypeError, ValueError):
            return default

    def _command_name(self) -> str:
        return self._str("command_name", DEFAULT_COMMAND).lower()

    def _confirm_word(self) -> str:
        return self._str("confirm_word", DEFAULT_CONFIRM).lower()

    def _copy_command_name(self) -> str:
        return self._str("copy_command_name", DEFAULT_COPY_COMMAND).lower()

    def _reply_text(self, text: Any) -> str:
        return str(text or "")

    @staticmethod
    def _cache_key(umo: str, cid: str) -> str:
        return f"{umo}|{cid}"

    def _cache_prompt(
        self,
        umo: Any,
        cid: Any,
        prompt: Any,
        persona_prompt: Any = None,
    ) -> None:
        """缓存对话最近一次请求的系统提示词，供 WebUI 刷新使用。

        只要拿到系统提示词就缓存：cid 为空时按 umo 兜底（旧版 AstrBot 的
        ProviderRequest 没有 conversation 字段），cid 非空时额外按 cid 建索引，
        保证 WebUI 三种查法都能命中。
        """
        umo_text = str(umo or "").strip()
        cid_text = str(cid or "").strip()
        prompt_text = str(prompt or "").strip()
        if not prompt_text or not (umo_text or cid_text):
            logger.debug(
                f"[{PLUGIN_NAME}] 跳过缓存系统提示词："
                f"umo={umo_text!r} cid={cid_text!r} chars={len(prompt_text)}"
            )
            return
        # 人格片段一律从完整提示词里提取，保证与提示词里的原文一致。
        # 传入的 persona_prompt 可能来自 AstrBot 人格配置（含未渲染占位符），
        # 与提示词中渲染后的文本不一致，会导致 WebUI 刷新时报“人格片段已变化”。
        persona_text = self._extract_persona_prompt(prompt_text)
        entry = {
            "prompt": prompt_text,
            "chars": len(prompt_text),
            "updated_at": int(time.time()),
            "persona_prompt": persona_text,
            "umo": umo_text,
            "cid": cid_text,
        }
        existing = None
        if cid_text:
            existing = self._prompt_cache.get(self._cache_key(umo_text, cid_text))
        if existing is None and umo_text:
            existing = self._umo_prompt_cache.get(umo_text)
        if cid_text:
            self._prompt_cache[self._cache_key(umo_text, cid_text)] = entry
            self._cid_prompt_cache[cid_text] = entry
        if umo_text:
            self._umo_prompt_cache[umo_text] = entry
        logger.debug(
            f"[{PLUGIN_NAME}] 已记录系统提示词：umo={umo_text} cid={cid_text} "
            f"chars={len(prompt_text)}"
        )
        if existing is None:
            # 首次记录用 info，方便在 AstrBot 日志里确认插件确实收到了请求。
            logger.info(
                f"[{PLUGIN_NAME}] 已记录系统提示词：umo={umo_text} "
                f"cid={cid_text or '-'} chars={len(prompt_text)}"
            )
        if existing is None:
            # 列表缓存里的 can_refresh 是写入时算出的，首次记录必须失效，
            # 否则 WebUI 会一直显示“尚未记录系统提示词”。
            self._invalidate_conversations_cache()
        unchanged = bool(
            existing
            and existing.get("prompt") == prompt_text
            and existing.get("persona_prompt") == persona_text
        )
        if not unchanged:
            self._schedule_prompt_cache_save()
        if len(self._prompt_cache) > MAX_PROMPT_CACHE:
            oldest = min(
                self._prompt_cache,
                key=lambda key: self._prompt_cache[key]["updated_at"],
            )
            self._prompt_cache.pop(oldest, None)
        if len(self._umo_prompt_cache) > MAX_PROMPT_CACHE:
            oldest_umo = min(
                self._umo_prompt_cache,
                key=lambda key: self._umo_prompt_cache[key]["updated_at"],
            )
            self._umo_prompt_cache.pop(oldest_umo, None)

    def _prompt_entry(self, umo: Any, cid: Any) -> dict[str, Any] | None:
        """按 umo|cid → cid → umo 三级查找已记录的系统提示词。"""
        umo_text = str(umo or "").strip()
        cid_text = str(cid or "").strip()
        if umo_text and cid_text:
            entry = self._prompt_cache.get(self._cache_key(umo_text, cid_text))
            if entry:
                return entry
        if cid_text:
            entry = self._cid_prompt_cache.get(cid_text)
            if entry:
                return entry
        if umo_text:
            entry = self._umo_prompt_cache.get(umo_text)
            if entry:
                return entry
        return None

    def _schedule_prompt_cache_save(self) -> None:
        """把系统提示词缓存异步写回插件 KV，失败不影响主流程。"""
        if not callable(getattr(self, "get_kv_data", None)):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._prompt_cache_save_task and not self._prompt_cache_save_task.done():
            return
        try:
            self._prompt_cache_save_task = loop.create_task(
                self._save_prompt_cache()
            )
        except Exception:  # noqa: BLE001
            self._prompt_cache_save_task = None

    async def _save_prompt_cache(self) -> None:
        setter = getattr(self, "put_kv_data", None)
        if not callable(setter):
            return
        entries: list[dict[str, Any]] = []
        total_chars = 0
        ordered = sorted(
            self._umo_prompt_cache.values(),
            key=lambda entry: int(entry.get("updated_at") or 0),
            reverse=True,
        )
        for entry in ordered:
            if len(entries) >= MAX_PERSISTED_PROMPTS:
                break
            chars = int(entry.get("chars") or len(str(entry.get("prompt") or "")))
            if entries and total_chars + chars > MAX_PERSISTED_CHARS:
                break
            total_chars += chars
            entries.append(dict(entry))
        try:
            await _maybe_await(setter(PROMPT_CACHE_STORE_KEY, entries))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 保存系统提示词缓存失败: {exc!r}")

    async def _load_prompt_cache(self) -> None:
        """从插件 KV 恢复系统提示词缓存，让插件重载后仍可刷新。"""
        if self._prompt_cache_loaded:
            return
        self._prompt_cache_loaded = True
        getter = getattr(self, "get_kv_data", None)
        if not callable(getter):
            return
        try:
            stored = await _maybe_await(getter(PROMPT_CACHE_STORE_KEY, []))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 读取系统提示词缓存失败: {exc!r}")
            return
        if not isinstance(stored, list):
            return
        for entry in stored:
            if not isinstance(entry, dict):
                continue
            prompt_text = str(entry.get("prompt") or "").strip()
            if not prompt_text:
                continue
            item = {
                "prompt": prompt_text,
                "chars": int(entry.get("chars") or len(prompt_text)),
                "updated_at": int(entry.get("updated_at") or 0),
                "persona_prompt": str(entry.get("persona_prompt") or ""),
                "umo": str(entry.get("umo") or ""),
                "cid": str(entry.get("cid") or ""),
            }
            umo_text = item["umo"]
            cid_text = item["cid"]
            if cid_text:
                self._prompt_cache[self._cache_key(umo_text, cid_text)] = item
                self._cid_prompt_cache[cid_text] = item
            if umo_text:
                self._umo_prompt_cache[umo_text] = item
        if stored:
            # 恢复出来的记录会让列表里的 can_refresh 变化，旧列表缓存必须失效。
            self._invalidate_conversations_cache()
            logger.info(
                f"[{PLUGIN_NAME}] 已从插件存储恢复 "
                f"{len(self._umo_prompt_cache)} 条系统提示词记录"
            )

    def _theme_color(self) -> str:
        value = self._str("theme_color", "#22c55e")
        if not _COLOR_RE.match(value):
            return "#22c55e"
        if len(value) == 4:
            value = "#" + "".join(char * 2 for char in value[1:])
        return value.lower()

    @staticmethod
    def _extract_persona_prompt(prompt: str) -> str:
        """从完整系统提示词中提取人格提示词片段。"""
        marker = "# Persona Instructions"
        start = prompt.find(marker)
        if start < 0:
            return ""
        content_start = start + len(marker)
        while content_start < len(prompt) and prompt[content_start] in " \t\r\n":
            content_start += 1
        next_heading = prompt.find("\n# ", content_start)
        next_subheading = prompt.find("\n## ", content_start)
        candidates = [
            position
            for position in (next_heading, next_subheading)
            if position >= 0
        ]
        end = min(candidates) if candidates else len(prompt)
        return prompt[content_start:end].strip()

    @staticmethod
    def _replace_persona_prompt(
        prompt: str, old_persona: str, new_persona: str
    ) -> str | None:
        """只替换人格段落中的人格文本，找不到时返回 None。"""
        if not old_persona:
            return None
        marker = "# Persona Instructions"
        marker_pos = prompt.find(marker)
        if marker_pos < 0:
            return None
        start = marker_pos + len(marker)
        next_heading = prompt.find("\n# ", start)
        next_subheading = prompt.find("\n## ", start)
        candidates = [
            position
            for position in (next_heading, next_subheading)
            if position >= 0
        ]
        end = min(candidates) if candidates else len(prompt)
        index = prompt.find(old_persona, start, end)
        if index < 0:
            return None
        return (
            prompt[:index]
            + new_persona
            + prompt[index + len(old_persona) :]
        )

    def _apply_prompt_override(
        self,
        umo: str,
        cid: str,
        prompt: str,
        persona_prompt: Any = None,
    ) -> None:
        """把本次 WebUI 修改后的人格片段更新到内存记录中。"""
        prompt_text = str(prompt or "").strip()
        if not prompt_text:
            return
        persona_text = self._extract_persona_prompt(prompt_text)
        entry = {
            "prompt": prompt_text,
            "chars": len(prompt_text),
            "updated_at": int(time.time()),
            "persona_prompt": persona_text,
            "umo": str(umo or ""),
            "cid": str(cid or ""),
        }
        if cid:
            self._prompt_cache[self._cache_key(umo, cid)] = entry
            self._cid_prompt_cache[str(cid)] = entry
        if umo:
            self._umo_prompt_cache[str(umo)] = entry
        self._invalidate_conversations_cache()
        self._schedule_prompt_cache_save()

    # -- 指令解析与权限 ---------------------------------------------------

    def _parse_named(
        self, text: Any, command: str, confirm_word: str
    ) -> tuple[bool, bool]:
        """解析 <命令> [确认词]。

        Returns:
            (是否匹配指令, 是否带确认词)
        """
        cleaned = _LEADING_PREFIX_RE.sub("", str(text or ""))
        cleaned = re.sub(r"[，,；;：:]+", " ", cleaned).strip()
        parts = cleaned.split()
        if not parts:
            return False, False

        if not command or parts[0].lower() != command.lower():
            return False, False

        confirmed = len(parts) >= 2 and parts[1].lower() == confirm_word.lower()
        return True, confirmed

    def _parse(self, text: Any) -> tuple[bool, bool]:
        """解析 refresh_prompt [confirm]。"""
        return self._parse_named(text, self._command_name(), self._confirm_word())

    def _parse_copy(self, text: Any) -> tuple[bool, bool]:
        """解析 copy_chat [confirm]。"""
        return self._parse_named(text, self._copy_command_name(), self._confirm_word())

    @staticmethod
    def _is_woken(event: AstrMessageEvent) -> bool:
        """确认消息已通过 @、唤醒词或私聊唤醒。"""
        flag = getattr(event, "is_at_or_wake_command", None)
        if flag:
            return True
        checker = getattr(event, "is_private_chat", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:  # noqa: BLE001
                return False
        return flag is None

    @staticmethod
    def _is_admin(event: AstrMessageEvent) -> bool:
        """AstrBot 管理员判定，兼容旧版事件对象。"""
        checker = getattr(event, "is_admin", None)
        if callable(checker):
            try:
                if checker():
                    return True
            except Exception:  # noqa: BLE001
                pass
        return str(getattr(event, "role", "") or "").strip().lower() == "admin"

    # -- 事件入口 ---------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def refresh_prompt_command(self, event: AstrMessageEvent):
        """处理 refresh_prompt 与 refresh_prompt confirm。

        无 confirm 时直接回复提示并终止事件，不调用 LLM；
        带 confirm 时放行到 on_llm_request，借本轮已构建好的系统提示词完成刷新。
        """
        if not self._is_woken(event):
            return

        matched, confirmed = self._parse(event.get_message_str())
        if not matched:
            return

        if self._bool("require_admin", True) and not self._is_admin(event):
            yield event.plain_result(
                self._reply_text(
                    self._str("reply_admin_only", DEFAULT_ADMIN_ONLY_TEXT)
                )
            )
            event.stop_event()
            return

        if not confirmed:
            yield event.plain_result(
                self._reply_text(
                    self._str(
                        "reply_confirm_required", DEFAULT_CONFIRM_REQUIRED_TEXT
                    )
                )
            )
            event.stop_event()
            return

        # 已确认：不在这里回复，也不终止事件，让本轮 LLM 请求正常构建。
        return

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def copy_chat_command(self, event: AstrMessageEvent):
        """处理 copy_chat 与 copy_chat confirm。

        把当前对话另存为备份，继续在原对话中；不注入系统提示词，也不调用 LLM。
        """
        if not self._is_woken(event):
            return

        matched, confirmed = self._parse_copy(event.get_message_str())
        if not matched:
            return

        if self._bool("copy_require_admin", True) and not self._is_admin(event):
            yield event.plain_result(
                self._reply_text(
                    self._str("reply_admin_only", DEFAULT_ADMIN_ONLY_TEXT)
                )
            )
            event.stop_event()
            return

        if not confirmed:
            yield event.plain_result(
                self._reply_text(
                    self._str(
                        "reply_confirm_required", DEFAULT_CONFIRM_REQUIRED_TEXT
                    )
                )
            )
            event.stop_event()
            return

        try:
            success, reply = await self._copy_current_conversation(event)
        except Exception as exc:  # noqa: BLE001 - 备份失败不应打断消息管道
            logger.error(f"[{PLUGIN_NAME}] 备份当前对话失败: {exc!r}")
            success, reply = False, f"备份当前对话失败：{exc}"

        yield event.plain_result(self._reply_text(reply))
        event.stop_event()
        logger.info(
            f"[{PLUGIN_NAME}] 备份当前对话{'成功' if success else '失败'}：{reply}"
        )

    @filter.on_llm_request()
    async def refresh_system_prompt(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """在本轮请求中取得完整系统提示词并写入对话历史。"""
        await self._load_prompt_cache()
        # 先缓存系统提示词：这一步与本轮是否唤醒、是否刷新无关，
        # 只要发生了 LLM 请求就记录，WebUI 才能拿到可刷新的提示词。
        cached_conversation = getattr(req, "conversation", None)
        cached_cid = (
            str(getattr(cached_conversation, "cid", "") or "")
            if cached_conversation
            else ""
        )
        system_prompt_text = str(getattr(req, "system_prompt", "") or "")
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not cached_cid and (umo or system_prompt_text):
            manager = getattr(self.context, "conversation_manager", None)
            cached_cid = await self._current_cid(manager, umo)
        self._cache_prompt(umo, cached_cid, system_prompt_text)

        matched, confirmed = self._parse(event.get_message_str())
        if not matched or not confirmed:
            return

        # 只有刷新命令需要唤醒判断；上面的提示词记录不受影响。
        if not self._is_woken(event):
            return

        if self._bool("require_admin", True) and not self._is_admin(event):
            return

        try:
            success, reply = await self._perform_refresh(event, req)
        except Exception as exc:  # noqa: BLE001 - 刷新失败不应打断消息管道
            logger.error(f"[{PLUGIN_NAME}] 刷新系统提示词失败: {exc!r}")
            success, reply = False, f"刷新系统提示词失败：{exc}"

        try:
            await event.send(MessageChain().message(self._reply_text(reply)))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 发送刷新结果失败: {exc!r}")

        # 阻止本轮 LLM 调用：刷新结果由插件直接回复。
        event.stop_event()
        logger.info(f"[{PLUGIN_NAME}] 刷新{'成功' if success else '失败'}：{reply}")

    # -- 刷新实现 ---------------------------------------------------------

    async def _perform_refresh(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> tuple[bool, str]:
        """把最新系统提示词快照写入当前对话末尾，不删除任何已有上下文。"""
        system_prompt = str(getattr(req, "system_prompt", "") or "").strip()
        if not system_prompt:
            return (
                False,
                "当前系统提示词为空，无法刷新。请检查人格或系统提示词配置后再试",
            )

        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return False, "当前 AstrBot 版本不支持读取对话历史，无法刷新"

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        conversation = getattr(req, "conversation", None)
        cid = str(getattr(conversation, "cid", "") or "") if conversation else ""

        if not cid and umo:
            getter = getattr(manager, "get_curr_conversation_id", None)
            if callable(getter):
                cid = str(await _maybe_await(getter(umo)) or "")

        if not cid:
            return False, "当前会话还没有对话记录，请先正常聊一轮后再刷新"

        if conversation is None:
            getter = getattr(manager, "get_conversation", None)
            if callable(getter):
                try:
                    conversation = await _maybe_await(getter(umo, cid))
                except TypeError:
                    conversation = await _maybe_await(getter(umo, cid, False))

        if conversation is None:
            return False, "读取当前对话失败，无法刷新"

        raw_history = getattr(conversation, "history", "") or "[]"
        if isinstance(raw_history, (bytes, bytearray)):
            raw_history = raw_history.decode("utf-8", errors="replace")
        try:
            history = (
                json.loads(raw_history)
                if isinstance(raw_history, str)
                else list(raw_history)
            )
        except Exception:  # noqa: BLE001
            return False, "当前对话历史解析失败，为避免破坏上下文，已取消刷新"

        if not isinstance(history, list):
            return False, "当前对话历史格式异常，为避免破坏上下文，已取消刷新"

        max_chars = self._int("max_chars", 0, 0)
        snapshot = _build_snapshot(system_prompt, max_chars)

        original_history = history
        if self._bool("replace_previous", True):
            refreshed_history = [
                item for item in original_history if not _is_refresh_snapshot(item)
            ]
        else:
            refreshed_history = list(original_history)
        refreshed_history.append({"role": "user", "content": snapshot})

        backup_cid = ""
        if self._bool("backup_before_refresh", True):
            backup_cid, error = await self._create_backup_conversation(
                manager=manager,
                event=event,
                umo=umo,
                conversation=conversation,
                history=original_history,
                old_cid=cid,
            )
            if not backup_cid:
                return False, error

        updater = getattr(manager, "update_conversation", None)
        if not callable(updater):
            return False, "当前 AstrBot 版本不支持写入对话历史，无法刷新"

        try:
            await _maybe_await(updater(umo, cid, refreshed_history))
        except TypeError:  # pragma: no cover - 兼容不同版本的参数形式
            await _maybe_await(updater(umo, cid, history=refreshed_history))

        logger.info(
            f"[{PLUGIN_NAME}] 已写入系统提示词快照：umo={umo} cid={cid} "
            f"chars={len(system_prompt)} history={len(refreshed_history)} "
            f"backup_cid={backup_cid or 'none'}"
        )
        self._invalidate_conversations_cache()
        if backup_cid:
            return True, self._str(
                "reply_success_backup", DEFAULT_BACKUP_SUCCESS_TEXT
            )
        return True, self._str("reply_success", DEFAULT_SUCCESS_TEXT)

    async def _copy_current_conversation(
        self, event: AstrMessageEvent
    ) -> tuple[bool, str]:
        """把当前对话另存为备份，继续在原对话中。"""
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return False, "当前 AstrBot 版本不支持读取对话历史，无法备份"

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cid = ""
        getter = getattr(manager, "get_curr_conversation_id", None)
        if umo and callable(getter):
            cid = str(await _maybe_await(getter(umo)) or "")
        if not cid:
            return False, "当前会话还没有对话记录，先正常聊几句再备份吧"

        conversation = None
        getter = getattr(manager, "get_conversation", None)
        if callable(getter):
            try:
                conversation = await _maybe_await(getter(umo, cid))
            except TypeError:
                conversation = await _maybe_await(getter(umo, cid, False))
        if conversation is None:
            return False, "读取当前对话失败，无法备份"

        raw_history = getattr(conversation, "history", "") or "[]"
        if isinstance(raw_history, (bytes, bytearray)):
            raw_history = raw_history.decode("utf-8", errors="replace")
        try:
            history = (
                json.loads(raw_history)
                if isinstance(raw_history, str)
                else list(raw_history)
            )
        except Exception:  # noqa: BLE001
            return False, "当前对话历史解析失败，无法备份"
        if not isinstance(history, list):
            return False, "当前对话历史格式异常，无法备份"

        backup_cid, error = await self._create_backup_conversation(
            manager=manager,
            event=event,
            umo=umo,
            conversation=conversation,
            history=history,
            old_cid=cid,
        )
        if not backup_cid:
            return False, error

        logger.info(
            f"[{PLUGIN_NAME}] 已另存当前对话备份：umo={umo} old_cid={cid} "
            f"backup_cid={backup_cid} history={len(history)}"
        )
        self._invalidate_conversations_cache()
        return True, self._str("reply_copy_success", DEFAULT_COPY_SUCCESS_TEXT)

    async def _create_backup_conversation(
        self,
        *,
        manager: Any,
        event: AstrMessageEvent,
        umo: str,
        conversation: Any,
        history: list[dict],
        old_cid: str,
        title_override: str | None = None,
    ) -> tuple[str | None, str]:
        """另存一份当前对话作为备份，并切回原对话。"""
        creator = getattr(manager, "new_conversation", None)
        switcher = getattr(manager, "switch_conversation", None)
        if not callable(creator) or not callable(switcher):
            return None, "当前 AstrBot 版本不支持备份对话，原对话未改动"

        title = (
            str(title_override).strip()[:255]
            if title_override
            else self._build_backup_title(conversation)
        )
        persona_id = getattr(conversation, "persona_id", None)

        platform_id = None
        platform_getter = getattr(event, "get_platform_id", None)
        if callable(platform_getter):
            try:
                platform_id = platform_getter()
            except Exception:  # noqa: BLE001
                platform_id = None

        try:
            backup_cid = await _maybe_await(
                creator(
                    umo,
                    platform_id=platform_id,
                    content=history,
                    title=title,
                    persona_id=persona_id,
                )
            )
        except TypeError:  # pragma: no cover - 兼容没有 platform_id 参数的旧版本
            backup_cid = await _maybe_await(
                creator(umo, content=history, title=title, persona_id=persona_id)
            )

        if not backup_cid:
            return None, "备份对话创建失败，原对话未改动"

        self._invalidate_conversations_cache()
        try:
            await _maybe_await(switcher(umo, old_cid))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 备份后切回原对话失败: {exc!r}")
            return None, f"备份已创建，但切回原对话失败：{exc}"

        return str(backup_cid), ""

    def _build_backup_title(self, conversation: Any) -> str:
        """生成 xxx_backup 形式的备份标题。"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        raw_title = str(getattr(conversation, "title", "") or "").strip()
        if not raw_title:
            raw_title = f"对话_{now}"
        template = self._str("backup_conversation_title", DEFAULT_BACKUP_TITLE)
        title = template.replace("{title}", raw_title).replace("{time}", now)
        return title[:250]

    # -- WebUI API ---------------------------------------------------------

    async def _json_body(self) -> dict[str, Any]:
        if request is None:
            return {}
        try:
            payload = await request.json(default={})
        except TypeError:
            try:
                payload = await request.json()
            except Exception:  # noqa: BLE001
                return {}
        except Exception:  # noqa: BLE001
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _split_umo(value: Any) -> tuple[str, str, str]:
        parts = str(value or "").split(":")
        if len(parts) >= 3:
            return parts[0], ":".join(parts[1:-1]), parts[-1]
        return "", "", str(value or "")

    @staticmethod
    def _chat_type(message_type: str) -> str:
        lower = str(message_type or "").lower()
        if "group" in lower:
            return "group"
        if "friend" in lower or "private" in lower or "direct" in lower:
            return "private"
        return "unknown"

    def _platform_meta(self) -> dict[str, dict[str, str]]:
        """收集已加载平台实例（机器人）的 ID、名称与类型。"""
        result: dict[str, dict[str, str]] = {}
        platform_manager = getattr(self.context, "platform_manager", None)
        if platform_manager is None:
            return result
        try:
            instances = platform_manager.get_insts()
        except Exception:  # noqa: BLE001
            return result
        for instance in instances or []:
            meta = None
            meta_getter = getattr(instance, "meta", None)
            if callable(meta_getter):
                try:
                    meta = meta_getter()
                except Exception:  # noqa: BLE001
                    meta = None
            config = getattr(instance, "config", None)
            if not isinstance(config, dict):
                config = {}
            platform_id = (
                self._read_meta(meta, "id")
                or getattr(instance, "platform_id", None)
                or getattr(instance, "id", None)
                or config.get("id")
            )
            if not isinstance(platform_id, str) or not platform_id:
                continue
            name = (
                config.get("name")
                or self._read_meta(meta, "name")
                or platform_id
            )
            platform_type = (
                self._read_meta(meta, "type")
                or getattr(instance, "type", None)
                or config.get("type")
                or ""
            )
            result[platform_id] = {
                "platform_id": platform_id,
                "name": str(name),
                "type": str(platform_type),
            }
        return result

    @staticmethod
    def _read_meta(meta: Any, key: str) -> Any:
        if isinstance(meta, dict):
            return meta.get(key)
        return getattr(meta, key, None)

    def _platform_client(self, platform_id: str) -> Any:
        """尽力获取平台适配器客户端，用于查询会话昵称。"""
        for client in self._platform_clients(platform_id):
            return client
        return None

    def _platform_clients(self, platform_id: str) -> list[Any]:
        """按实例 ID 取适配器客户端，找不到时按平台名/类型回退。

        AstrBot 里 `conversation.platform_id` 有时是实例 ID（如 `bot1`），
        有时是平台名（如 `aiocqhttp`），两种都要能命中，否则昵称查不到。
        """
        insts: list[Any] = []
        getter = getattr(self.context, "get_platform_inst", None)
        if callable(getter) and platform_id:
            try:
                inst = getter(platform_id)
            except Exception:  # noqa: BLE001
                inst = None
            if inst is not None:
                insts.append(inst)
        manager = getattr(self.context, "platform_manager", None)
        wanted = str(platform_id or "").strip().lower()
        for inst in getattr(manager, "platform_insts", None) or []:
            if any(inst is existing for existing in insts):
                continue
            meta = getattr(inst, "meta", None)
            meta_obj = meta() if callable(meta) else None
            keys = {
                str(self._read_meta(meta_obj, "id") or "").strip().lower(),
                str(self._read_meta(meta_obj, "name") or "").strip().lower(),
                str(self._read_meta(meta_obj, "type") or "").strip().lower(),
            }
            if wanted and wanted in keys:
                insts.append(inst)
        clients: list[Any] = []
        for inst in insts:
            client = self._resolve_platform_client(inst)
            if client is not None and all(
                client is not existing for existing in clients
            ):
                clients.append(client)
        return clients

    @staticmethod
    def _resolve_platform_client(inst: Any) -> Any:
        """从平台适配器实例上取出可调用 call_action 的客户端。"""
        for attribute in ("get_client", "client", "bot"):
            value = getattr(inst, attribute, None)
            if callable(value):
                try:
                    value = value()
                except Exception:  # noqa: BLE001
                    value = None
            if value is not None:
                return value
        return None

    @staticmethod
    def _to_int(value: str) -> int | str:
        try:
            return int(value)
        except (TypeError, ValueError):
            return value

    async def _attach_session_names(self, items: list[dict[str, Any]]) -> None:
        """为每个会话补上昵称/群名，供 WebUI 显示“ID(名称)”。"""
        unique: dict[str, dict[str, Any]] = {}
        for item in items:
            umo = str(item.get("umo") or "")
            if umo and umo not in unique:
                unique[umo] = item
        pending = [
            item
            for umo, item in unique.items()
            if not self._session_name_cache.get(umo)
        ][:MAX_SESSION_NAME_LOOKUPS]
        if pending:
            semaphore = asyncio.Semaphore(5)

            async def fetch(item: dict[str, Any]) -> None:
                async with semaphore:
                    await self._lookup_session_name(
                        str(item.get("umo") or ""),
                        str(item.get("platform_id") or ""),
                        str(item.get("chat_type") or ""),
                        str(item.get("session_id") or ""),
                    )

            await asyncio.gather(*(fetch(item) for item in pending))
        for item in items:
            umo = str(item.get("umo") or "")
            item["session_name"] = self._session_name_cache.get(umo, "")

    async def _lookup_session_name(
        self, umo: str, platform_id: str, chat_type: str, session_id: str
    ) -> str:
        if not umo:
            return ""
        cached = self._session_name_cache.get(umo)
        if cached:
            return cached
        failed_at = self._session_name_fail_at.get(umo, 0.0)
        if failed_at and time.time() - failed_at < SESSION_NAME_FAIL_TTL:
            return ""

        name = ""
        if session_id and chat_type in ("group", "private"):
            if chat_type == "group":
                actions = (("get_group_info", "group_id"),)
            else:
                actions = (
                    ("get_stranger_info", "user_id"),
                    ("get_friend_info", "user_id"),
                )
            for client in self._platform_clients(platform_id):
                for action, param in actions:
                    result = await self._call_platform_action(
                        client, action, **{param: self._to_int(session_id)}
                    )
                    name = self._session_name_from_result(result, chat_type)
                    if name:
                        break
                if name:
                    break

        if not name:
            # 失败不写永久缓存：否则平台还没连上/一次超时就会永远没有昵称。
            self._session_name_fail_at[umo] = time.time()
            logger.debug(
                f"[{PLUGIN_NAME}] 查询会话昵称失败：umo={umo} "
                f"platform={platform_id} chat={chat_type} id={session_id}"
            )
            return ""

        self._session_name_cache[umo] = name
        self._session_name_fail_at.pop(umo, None)
        if len(self._session_name_cache) > MAX_SESSION_NAME_CACHE:
            oldest = next(iter(self._session_name_cache))
            self._session_name_cache.pop(oldest, None)
        # 昵称补上了，旧的列表缓存里还是空昵称，需要失效。
        self._invalidate_conversations_cache()
        logger.debug(f"[{PLUGIN_NAME}] 已获取会话昵称：umo={umo} name={name}")
        return name

    @staticmethod
    async def _call_platform_action(
        client: Any, action: str, **params: Any
    ) -> Any:
        """调用协议端 action，兼容 `client.api.call_action` 与 `client.call_action`。"""
        api = getattr(client, "api", None)
        call_action = getattr(api, "call_action", None)
        if not callable(call_action):
            call_action = getattr(client, "call_action", None)
        if not callable(call_action):
            return None
        try:
            return await asyncio.wait_for(
                _maybe_await(call_action(action, **params)),
                timeout=SESSION_NAME_LOOKUP_TIMEOUT,
            )
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _session_name_from_result(result: Any, chat_type: str) -> str:
        if not isinstance(result, dict):
            return ""
        if chat_type == "group":
            keys = ("group_name", "groupName", "name")
        else:
            keys = ("nickname", "name", "card", "remark")
        for key in keys:
            value = str(result.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _history_stats(history: list[Any]) -> dict[str, Any]:
        messages = 0
        chars = 0
        snapshot_chars = 0
        has_snapshot = False
        for item in history:
            messages += 1
            text = _message_text(item)
            chars += len(text)
            if REFRESH_MARKER in text:
                has_snapshot = True
                snapshot_chars += len(text)
        return {
            "messages": messages,
            "chars": chars,
            "has_snapshot": has_snapshot,
            "snapshot_chars": snapshot_chars,
        }

    async def _load_all_conversations(self, manager: Any) -> list[Any]:
        getter = getattr(manager, "get_conversations", None)
        if not callable(getter):
            return []
        try:
            result = await _maybe_await(getter())
        except TypeError:
            return []
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 读取对话列表失败: {exc!r}")
            return []
        conversations = list(result or [])
        conversations.sort(
            key=lambda item: self._safe_int(getattr(item, "updated_at", 0)),
            reverse=True,
        )
        return conversations[:MAX_CONVERSATIONS]

    async def _current_cid(self, manager: Any, umo: str) -> str:
        getter = getattr(manager, "get_curr_conversation_id", None)
        if not callable(getter) or not umo:
            return ""
        try:
            return str(await _maybe_await(getter(umo)) or "")
        except Exception:  # noqa: BLE001
            return ""

    async def _get_conversation(
        self, manager: Any, umo: str, cid: str
    ) -> Any:
        getter = getattr(manager, "get_conversation", None)
        if not callable(getter):
            return None
        try:
            return await _maybe_await(getter(umo, cid))
        except TypeError:
            return await _maybe_await(getter(umo, cid, False))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 读取对话失败: {exc!r}")
            return None

    @staticmethod
    def _load_history(conversation: Any) -> tuple[list[Any], str]:
        raw = getattr(conversation, "history", "") or "[]"
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        try:
            history = json.loads(raw) if isinstance(raw, str) else list(raw)
        except Exception:  # noqa: BLE001
            return [], "当前对话历史解析失败"
        if not isinstance(history, list):
            return [], "当前对话历史格式异常"
        return history, ""

    async def _restore_current_conversation(
        self, manager: Any, umo: str, original_cid: str, target_cid: str
    ) -> None:
        if not original_cid or original_cid == target_cid:
            return
        switcher = getattr(manager, "switch_conversation", None)
        if not callable(switcher):
            return
        try:
            await _maybe_await(switcher(umo, original_cid))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"[{PLUGIN_NAME}] 恢复当前对话失败 umo={umo} "
                f"cid={original_cid}: {exc!r}"
            )

    async def api_conversations(self):
        """返回对话列表、机器人/会话聚合、快照状态与 WebUI 刷新状态。"""
        if json_response is None or error_response is None:
            return None
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return error_response("当前 AstrBot 版本不支持读取对话", status_code=500)
        await self._load_prompt_cache()

        query = getattr(request, "query", None)
        force = False
        if query is not None:
            try:
                force = str(query.get("refresh") or "").strip().lower() in (
                    "1",
                    "true",
                    "yes",
                )
            except Exception:  # noqa: BLE001
                force = False
        cache_ttl = self._int("cache_ttl_seconds", 300, 0)
        if (
            not force
            and cache_ttl > 0
            and self._conversations_cache is not None
        ):
            cached_at, cached_payload = self._conversations_cache
            if time.time() - cached_at < cache_ttl:
                payload = dict(cached_payload)
                payload["cached"] = True
                payload["cache_age_seconds"] = int(time.time() - cached_at)
                return json_response(payload)

        try:
            conversations = await self._load_all_conversations(manager)
            platform_meta = self._platform_meta()
            current_by_umo: dict[str, str] = {}
            items: list[dict[str, Any]] = []
            for conversation in conversations:
                umo = str(getattr(conversation, "user_id", "") or "")
                cid = str(getattr(conversation, "cid", "") or "")
                if not cid:
                    continue
                if umo not in current_by_umo:
                    current_by_umo[umo] = await self._current_cid(manager, umo)
                history, _ = self._load_history(conversation)
                stats = self._history_stats(history)
                if stats["messages"] == 0:
                    continue
                umo_platform, message_type, session_id = self._split_umo(umo)
                platform_id = (
                    str(getattr(conversation, "platform_id", "") or "")
                    or umo_platform
                )
                chat_type = self._chat_type(message_type)
                bot_name = str(
                    platform_meta.get(platform_id, {}).get("name")
                    or platform_id
                    or ""
                )
                title = str(getattr(conversation, "title", "") or "").strip()
                cache = self._prompt_entry(umo, cid)
                items.append(
                    {
                        "key": self._cache_key(umo, cid),
                        "umo": umo,
                        "cid": cid,
                        "platform_id": platform_id,
                        "bot_name": bot_name,
                        "message_type": message_type,
                        "chat_type": chat_type,
                        "session_id": session_id,
                        "session_name": "",
                        "title": title,
                        "persona_id": str(
                            getattr(conversation, "persona_id", "") or ""
                        ),
                        "messages": stats["messages"],
                        "chars": stats["chars"],
                        "has_snapshot": stats["has_snapshot"],
                        "snapshot_chars": stats["snapshot_chars"],
                        "is_backup": "_backup" in title,
                        "is_current": bool(
                            current_by_umo.get(umo)
                            and current_by_umo[umo] == cid
                        ),
                        "can_refresh": bool(cache),
                        "prompt_chars": int(cache["chars"]) if cache else 0,
                        "prompt_cached_at": (
                            int(cache["updated_at"]) if cache else 0
                        ),
                        "created_at": self._safe_int(
                            getattr(conversation, "created_at", 0)
                        ),
                        "updated_at": self._safe_int(
                            getattr(conversation, "updated_at", 0)
                        ),
                    }
                )

            await self._attach_session_names(items)

            bots_map: dict[str, dict[str, Any]] = {}
            for item in items:
                platform_id = item["platform_id"] or "unknown"
                bot = bots_map.setdefault(
                    platform_id,
                    {
                        "platform_id": platform_id,
                        "name": item["bot_name"] or platform_id,
                        "type": "",
                        "conversations": 0,
                        "private": 0,
                        "group": 0,
                    },
                )
                bot["conversations"] += 1
                if item["chat_type"] == "group":
                    bot["group"] += 1
                elif item["chat_type"] == "private":
                    bot["private"] += 1
            for platform_id, meta in platform_meta.items():
                bot = bots_map.setdefault(
                    platform_id,
                    {
                        "platform_id": platform_id,
                        "name": meta.get("name") or platform_id,
                        "type": meta.get("type") or "",
                        "conversations": 0,
                        "private": 0,
                        "group": 0,
                    },
                )
                if meta.get("name"):
                    bot["name"] = meta["name"]
                if meta.get("type"):
                    bot["type"] = meta["type"]
            bots = sorted(
                bots_map.values(),
                key=lambda bot: (
                    -int(bot["conversations"]),
                    str(bot["name"]).lower(),
                ),
            )

            sessions_map: dict[str, dict[str, Any]] = {}
            for item in items:
                session = sessions_map.setdefault(
                    item["umo"],
                    {
                        "umo": item["umo"],
                        "platform_id": item["platform_id"],
                        "bot_name": item["bot_name"],
                        "message_type": item["message_type"],
                        "chat_type": item["chat_type"],
                        "session_id": item["session_id"],
                        "session_name": item["session_name"],
                        "conversations": 0,
                        "updated_at": 0,
                    },
                )
                session["conversations"] += 1
                if item["session_name"] and not session["session_name"]:
                    session["session_name"] = item["session_name"]
                session["updated_at"] = max(
                    session["updated_at"], item["updated_at"]
                )
            sessions = sorted(
                sessions_map.values(),
                key=lambda session: session["updated_at"],
                reverse=True,
            )

            totals = {
                "conversations": len(items),
                "sessions": len({item["umo"] for item in items}),
                "with_snapshot": sum(
                    1 for item in items if item["has_snapshot"]
                ),
                "refreshable": sum(1 for item in items if item["can_refresh"]),
            }
            payload = {
                "plugin": {
                    "name": PLUGIN_NAME,
                    "version": PLUGIN_VERSION,
                },
                "generated_at": int(time.time()),
                "cached": False,
                "cache_age_seconds": 0,
                "cache_ttl_seconds": cache_ttl,
                "refresh": {
                    "enabled": self._bool("auto_refresh_enabled", True),
                    "interval_minutes": min(
                        1440,
                        self._int("auto_refresh_interval", 60, 1),
                    ),
                },
                "ui": {"theme_color": self._theme_color()},
                "config": {
                    "backup_before_refresh": self._bool(
                        "backup_before_refresh", True
                    ),
                    "backup_conversation_title": self._str(
                        "backup_conversation_title", DEFAULT_BACKUP_TITLE
                    ),
                },
                "totals": totals,
                "bots": bots,
                "sessions": sessions,
                "items": items,
            }
            if cache_ttl > 0:
                self._conversations_cache = (time.time(), payload)
            return json_response(payload)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 读取 WebUI 对话列表失败: {exc!r}")
            return error_response(f"读取对话列表失败：{exc}", status_code=500)

    async def api_prompt(self):
        """返回已记录系统提示词中的人格片段，不返回完整提示词。"""
        if json_response is None or error_response is None:
            return None
        query = getattr(request, "query", None)
        umo = ""
        cid = ""
        if query is not None:
            try:
                umo = str(query.get("umo") or "").strip()
                cid = str(query.get("cid") or "").strip()
            except Exception:  # noqa: BLE001
                umo = cid = ""
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        await self._load_prompt_cache()
        cache = self._prompt_entry(umo, cid)
        if not cache or not cache.get("prompt"):
            return error_response(
                "该对话还没有记录到系统提示词", status_code=409
            )
        persona = str(cache.get("persona_prompt") or "")
        return json_response(
            {
                "umo": umo,
                "cid": cid,
                "prompt_chars": int(cache.get("chars") or 0),
                "cached_at": int(cache.get("updated_at") or 0),
                "persona_found": bool(persona),
                "persona_prompt": persona,
                "persona_chars": len(persona),
            }
        )

    async def api_refresh(self):
        """使用最近一次对话记录的系统提示词刷新指定对话。

        只操作对话数据，不向聊天平台发送消息。
        """
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        if not umo or not cid:
            logger.warning(
                f"[{PLUGIN_NAME}] WebUI 刷新未执行：缺少会话或对话标识 "
                f"umo={umo or '-'} cid={cid or '-'}"
            )
            return error_response("缺少会话或对话标识", status_code=400)

        def fail(message: str, status_code: int):
            """记录刷新未执行的原因，再把同样的原因返回给前端。"""
            logger.warning(
                f"[{PLUGIN_NAME}] WebUI 刷新未执行：{message} "
                f"umo={umo} cid={cid}"
            )
            return error_response(message, status_code=status_code)

        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return fail("当前 AstrBot 版本不支持对话管理", 500)
        await self._load_prompt_cache()
        cache = self._prompt_entry(umo, cid)
        if not cache or not cache.get("prompt"):
            return fail(
                "该对话还没有记录到系统提示词，请先在对话中发一条消息再刷新",
                409,
            )

        persona_override = payload.get("persona_prompt")
        selected_prompt = str(cache["prompt"])
        persona_changed = False
        if persona_override is not None:
            if not isinstance(persona_override, str):
                return fail("人格提示词格式不正确", 400)
            new_persona = persona_override.strip()
            # 以提示词里实际存在的人格段为准，避免缓存中的人格片段
            # （旧版本记录、人格配置原文等）与提示词不一致导致替换失败。
            old_persona = self._extract_persona_prompt(selected_prompt)
            replaced = None
            if old_persona:
                replaced = self._replace_persona_prompt(
                    selected_prompt, old_persona, new_persona
                )
            if replaced is None:
                cached_persona = str(cache.get("persona_prompt") or "")
                if cached_persona:
                    replaced = self._replace_persona_prompt(
                        selected_prompt, cached_persona, new_persona
                    )
            if replaced is None:
                # 提示词里找不到人格段：忽略人格修改，直接用完整提示词刷新。
                logger.warning(
                    f"[{PLUGIN_NAME}] 未找到人格提示词片段，忽略人格修改直接刷新 "
                    f"umo={umo} cid={cid}"
                )
                persona_override = None
            else:
                selected_prompt = replaced
                persona_changed = True

        conversation = await self._get_conversation(manager, umo, cid)
        if conversation is None:
            return fail("未找到该对话", 404)

        original_cid = await self._current_cid(manager, umo)
        event = _WebEvent(
            umo, str(getattr(conversation, "platform_id", "") or "")
        )
        req = _WebRequest(str(selected_prompt), conversation)
        try:
            ok, message = await self._perform_refresh(event, req)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] WebUI 刷新失败: {exc!r}")
            ok, message = False, f"刷新失败：{exc}"
        finally:
            await self._restore_current_conversation(
                manager, umo, original_cid, cid
            )

        if not ok:
            return fail(message, 500)
        if persona_changed:
            self._apply_prompt_override(
                umo, cid, selected_prompt, persona_override.strip()
            )
        return json_response({"ok": True, "message": self._reply_text(message)})

    async def api_copy(self):
        """把指定对话另存为 xxx_backup，原对话不变。

        只操作对话数据，不向聊天平台发送消息。
        """
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return error_response("当前 AstrBot 版本不支持对话管理", status_code=500)
        conversation = await self._get_conversation(manager, umo, cid)
        if conversation is None:
            return error_response("未找到该对话", status_code=404)
        history, parse_error = self._load_history(conversation)
        if parse_error:
            return error_response(parse_error, status_code=400)

        title_override = str(payload.get("title") or "").strip()[:255]
        original_cid = await self._current_cid(manager, umo)
        event = _WebEvent(
            umo, str(getattr(conversation, "platform_id", "") or "")
        )
        try:
            backup_cid, backup_error = await self._create_backup_conversation(
                manager=manager,
                event=event,
                umo=umo,
                conversation=conversation,
                history=history,
                old_cid=cid,
                title_override=title_override or None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] WebUI 备份失败: {exc!r}")
            backup_cid, backup_error = None, f"备份失败：{exc}"
        finally:
            await self._restore_current_conversation(
                manager, umo, original_cid, cid
            )

        if not backup_cid:
            return error_response(backup_error, status_code=500)
        return json_response(
            {
                "ok": True,
                "backup_cid": backup_cid,
                "message": self._reply_text(
                    self._str("reply_copy_success", DEFAULT_COPY_SUCCESS_TEXT)
                ),
            }
        )

    async def api_delete_conversation(self):
        """删除指定对话及其全部聊天记录。

        只操作对话数据，不向聊天平台发送消息。
        """
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return error_response("当前 AstrBot 版本不支持对话管理", status_code=500)
        conversation = await self._get_conversation(manager, umo, cid)
        if conversation is None:
            return error_response("未找到该对话", status_code=404)
        deleter = getattr(manager, "delete_conversation", None)
        if not callable(deleter):
            return error_response("当前 AstrBot 版本不支持删除对话", status_code=500)
        try:
            await _maybe_await(deleter(umo, cid))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 删除对话失败: {exc!r}")
            return error_response(f"删除对话失败：{exc}", status_code=500)

        self._invalidate_conversations_cache()
        logger.info(f"[{PLUGIN_NAME}] 已删除对话：umo={umo} cid={cid}")
        return json_response(
            {
                "ok": True,
                "message": self._reply_text(
                    self._str(
                        "reply_delete_success", DEFAULT_DELETE_SUCCESS_TEXT
                    )
                ),
            }
        )

    async def api_clear_snapshot(self):
        """移除指定对话中的系统提示词快照。

        只操作对话数据，不向聊天平台发送消息。
        """
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return error_response("当前 AstrBot 版本不支持对话管理", status_code=500)
        conversation = await self._get_conversation(manager, umo, cid)
        if conversation is None:
            return error_response("未找到该对话", status_code=404)
        history, parse_error = self._load_history(conversation)
        if parse_error:
            return error_response(parse_error, status_code=400)

        filtered = [
            item for item in history if not _is_refresh_snapshot(item)
        ]
        removed = len(history) - len(filtered)
        if removed:
            updater = getattr(manager, "update_conversation", None)
            if not callable(updater):
                return error_response(
                    "当前 AstrBot 版本不支持写入对话历史", status_code=500
                )
            try:
                await _maybe_await(updater(umo, cid, filtered))
            except TypeError:
                await _maybe_await(updater(umo, cid, history=filtered))
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[{PLUGIN_NAME}] 清除快照失败: {exc!r}")
                return error_response(f"清除快照失败：{exc}", status_code=500)
            self._invalidate_conversations_cache()

        message = (
            f"已清除 {removed} 条系统提示词快照"
            if removed
            else "没有可清除的系统提示词快照"
        )
        return json_response(
            {
                "ok": True,
                "removed": removed,
                "message": self._reply_text(message),
            }
        )

    # -- 上下文压缩 -------------------------------------------------------

    def _compression_prompt(self) -> str:
        return self._str("prompt", DEFAULT_COMPRESSION_PROMPT)

    def _plugin_compression_config(self) -> dict[str, Any]:
        """精确读取插件配置里的 compression 分组，避免展平后被同名键覆盖。"""
        raw = self.config
        if hasattr(raw, "get"):
            try:
                section = raw.get("compression")
                if hasattr(section, "items"):
                    return {str(key): value for key, value in section.items()}
                if hasattr(section, "get"):
                    return {
                        "source": section.get("source"),
                        "provider_id": section.get("provider_id"),
                        "prompt": section.get("prompt"),
                        "keep_ratio": section.get("keep_ratio"),
                    }
            except Exception:  # noqa: BLE001
                pass
        # 旧版配置可能已经是扁平结构
        if isinstance(raw, dict):
            return _flatten_config(raw)
        return {}

    @staticmethod
    def _parse_source(value: Any) -> str:
        """解析压缩来源，兼容 bot/custom、中文标签与 0/1。"""
        text = str(value if value is not None else "").strip().lower()
        if text in ("custom", "1", "自定义") or "自定义" in text:
            return "custom"
        return "bot"

    async def _bot_config_candidates(self, umo: str) -> list[Any]:
        """收集可用的 bot 配置对象（保留原始结构，供按路径读取）。"""
        getters: list[Any] = []
        context_getter = getattr(self.context, "get_config", None)
        if callable(context_getter):
            getters.extend(
                [
                    lambda: context_getter(umo=umo),
                    lambda: context_getter(umo),
                    lambda: context_getter(),
                ]
            )
        star_getter = getattr(self, "get_config", None)
        if callable(star_getter):
            getters.append(lambda: star_getter())

        candidates: list[Any] = []
        for call in getters:
            try:
                value = call()
            except TypeError:
                continue
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 读取 bot 配置失败: {exc!r}")
                continue
            if inspect.isawaitable(value):
                try:
                    value = await value
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[{PLUGIN_NAME}] 等待 bot 配置失败: {exc!r}")
                    continue
            if _iter_mapping_items(value) is not None:
                candidates.append(value)
        return candidates

    @staticmethod
    def _select_profile(cfg: Any, umo: str) -> Any:
        """配置可能是完整 profiles 结构，按 umo 路由到对应配置文件。"""
        profiles = _map_get(cfg, "profiles")
        if _iter_mapping_items(profiles) is None:
            return cfg
        routing = _map_get(cfg, "routing")
        platform = str(umo or "").split(":", 1)[0]
        for key in (umo, f"{platform}:*:*"):
            profile_id = _map_get(routing, key)
            if not profile_id:
                continue
            profile = _map_get(profiles, profile_id)
            if _iter_mapping_items(profile) is not None:
                return profile
        default = _map_get(profiles, "default")
        return default if _iter_mapping_items(default) is not None else cfg

    @staticmethod
    def _find_compression_section(cfg: Any) -> Any:
        """定位 AstrBot 4.29+ 的 agent_runner.config.compression 节点。"""
        markers = {
            "instruction",
            "overflow_strategy",
            "max_turns",
            "keep_recent_ratio",
            "trim_turns",
        }

        node = cfg
        for key in ("agent_runner", "config", "compression"):
            node = _map_get(node, key)
            if node is None:
                break
        if node is not None and _iter_mapping_items(node) is not None:
            keys = {str(item) for item in _flatten_config(node)}
            if keys & markers:
                return node

        def walk(obj: Any, depth: int = 0) -> Any:
            if depth > 5:
                return None
            items = _iter_mapping_items(obj)
            if items is None:
                return None
            for key, value in items:
                if (
                    str(key).lower() == "compression"
                    and _iter_mapping_items(value) is not None
                ):
                    keys = {str(item) for item in _flatten_config(value)}
                    if keys & markers:
                        return value
                found = walk(value, depth + 1)
                if found is not None:
                    return found
            return None

        return walk(cfg)

    async def _bot_compression_config(self, umo: str) -> dict[str, Any]:
        """展平后的 bot 配置（兼容旧字段与诊断）。"""
        candidates = await self._bot_config_candidates(umo)
        flats = [_flatten_config(cfg) for cfg in candidates]
        if flats:
            sample_keys = sorted({str(key) for flat in flats for key in flat})
            logger.info(
                f"[{PLUGIN_NAME}] bot 配置候选 {len(flats)} 份，"
                f"可用键 {len(sample_keys)} 个: {sample_keys[:25]}"
            )
            for flat in flats:
                if any("compress" in str(key).lower() for key in flat):
                    return flat
            return flats[0]
        return {}

    @staticmethod
    def _pick_config_value(
        cfg: dict[str, Any],
        exact: tuple[str, ...],
        contains: tuple[str, ...],
    ) -> str:
        """按精确键名取值，找不到时按关键词模糊匹配，兼容不同版本字段名。"""
        for key in exact:
            if key in cfg:
                value = cfg.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()
        for key, value in cfg.items():
            lower = str(key).lower()
            if all(token in lower for token in contains) and isinstance(
                value, (str, int, float)
            ):
                text = str(value).strip()
                if text:
                    return text
        return ""

    async def _compression_settings(self, umo: str) -> dict[str, Any]:
        """返回本次压缩使用的来源、模型、提示词与保留比例。"""
        plugin_cfg = self._plugin_compression_config()
        source = self._parse_source(
            plugin_cfg.get("source", self._str("source", "bot"))
        )
        if source == "custom":
            return {
                "source": "custom",
                "prompt_source": "plugin",
                "provider_id": str(plugin_cfg.get("provider_id") or "").strip(),
                "prompt": str(plugin_cfg.get("prompt") or "").strip()
                or DEFAULT_COMPRESSION_PROMPT,
                "keep_ratio": self._clamp_ratio(
                    float(plugin_cfg.get("keep_ratio") or 0.0)
                ),
                "strategy": "llm",
            }

        candidates = await self._bot_config_candidates(umo)
        section: Any = None
        flat_cfg: dict[str, Any] = {}
        for cfg in candidates:
            profile = self._select_profile(cfg, umo)
            found = self._find_compression_section(profile)
            if found is not None:
                section = found
                flat_cfg = _flatten_config(cfg)
                break
        if section is None and candidates:
            flat_cfg = _flatten_config(candidates[0])

        # AstrBot 4.29+：agent_runner.config.compression
        if section is not None:
            prompt = str(
                _map_get(section, "instruction")
                or _map_get(section, "prompt")
                or ""
            ).strip()
            provider_id = str(_map_get(section, "provider_id") or "").strip()
            ratio_raw = _map_get(section, "keep_recent_ratio")
            if ratio_raw is None:
                ratio_raw = _map_get(section, "keep_ratio")
            try:
                keep_ratio = (
                    self._clamp_ratio(float(ratio_raw))
                    if ratio_raw is not None
                    else 0.15
                )
            except (TypeError, ValueError):
                keep_ratio = 0.15
            strategy = str(
                _map_get(section, "overflow_strategy") or ""
            ).lower()
            bot_keys = sorted(str(key) for key in _flatten_config(section))
            if strategy and not any(
                token in strategy for token in ("llm", "compress")
            ):
                raise RuntimeError(
                    "当前配置文件的上下文压缩策略不是 LLM 压缩"
                    f"（overflow_strategy={strategy}），"
                    "请在 AstrBot 的「上下文管理策略」里改为"
                    "「由 LLM 压缩上下文」，或把插件配置的压缩来源改为“自定义”"
                )
            logger.info(
                f"[{PLUGIN_NAME}] 压缩来源=bot(agent_runner) umo={umo} "
                f"keys={bot_keys} provider={provider_id or '(当前会话模型)'} "
                f"prompt_chars={len(prompt)} keep_ratio={keep_ratio} "
                f"strategy={strategy or 'llm'}"
            )
            return {
                "source": "bot",
                "prompt_source": "bot" if prompt else "default",
                "provider_id": provider_id,
                "prompt": prompt or DEFAULT_COMPRESSION_PROMPT,
                "keep_ratio": keep_ratio,
                "strategy": strategy or "llm",
                "bot_keys": bot_keys,
            }

        # 旧版本字段回退：context_compress_* / compress_*
        cfg = flat_cfg
        strategy = self._pick_config_value(
            cfg,
            (
                "context_compress_strategy",
                "compress_strategy",
                "context_management_strategy",
            ),
            ("compress", "strategy"),
        ).lower()
        if strategy and any(
            token in strategy
            for token in ("truncate", "drop", "none", "off", "截断")
        ):
            raise RuntimeError(
                "当前配置文件使用按轮数截断，没有启用 LLM 压缩；"
                "请在插件配置中把压缩来源改为“自定义”，"
                "或调整 AstrBot 的上下文管理策略"
            )
        provider_id = self._pick_config_value(
            cfg,
            (
                "context_compress_provider_id",
                "compress_provider_id",
                "context_management_provider_id",
            ),
            ("compress", "provider"),
        )
        prompt = self._pick_config_value(
            cfg,
            (
                "context_compress_prompt",
                "compress_prompt",
                "context_management_prompt",
            ),
            ("compress", "prompt"),
        )
        keep_ratio = self._clamp_ratio(
            self._float_from(
                cfg,
                (
                    "context_compress_keep_ratio",
                    "compress_keep_ratio",
                    "context_management_keep_ratio",
                ),
                0.15,
            )
        )
        bot_keys = sorted(
            str(key) for key in cfg if "compress" in str(key).lower()
        )
        logger.info(
            f"[{PLUGIN_NAME}] 压缩来源=bot(legacy) umo={umo} "
            f"bot_keys={bot_keys} provider={provider_id or '(当前会话模型)'} "
            f"prompt_chars={len(prompt)} keep_ratio={keep_ratio} "
            f"strategy={strategy or 'llm'}"
        )
        return {
            "source": "bot",
            "prompt_source": "bot" if prompt else "default",
            "provider_id": provider_id,
            "prompt": prompt or DEFAULT_COMPRESSION_PROMPT,
            "keep_ratio": keep_ratio,
            "strategy": strategy or "llm",
            "bot_keys": bot_keys,
        }

    @staticmethod
    def _float_from(
        cfg: dict[str, Any], keys: tuple[str, ...], default: float
    ) -> float:
        for key in keys:
            if key in cfg:
                try:
                    return float(cfg[key])
                except (TypeError, ValueError):
                    continue
        return default

    @staticmethod
    def _clamp_ratio(value: float) -> float:
        return max(0.0, min(0.3, value))

    @staticmethod
    def _split_history_for_compression(
        history: list[Any], keep_ratio: float
    ) -> tuple[list[Any], list[Any]]:
        """按比例拆分「需要总结」与「保留最近」的历史。"""
        if keep_ratio <= 0 or len(history) <= 2:
            return list(history), []
        keep_count = max(2, int(len(history) * keep_ratio + 0.999))
        keep_count = min(keep_count, len(history) - 1)
        if keep_count <= 0:
            return list(history), []
        return history[:-keep_count], history[-keep_count:]

    async def _compression_provider(self, provider_id: str, umo: str) -> Any:
        """按来源模型 ID 取总结模型，空 ID 回退当前会话模型。"""
        provider_getter = getattr(self.context, "get_provider_by_id", None)
        if provider_id and callable(provider_getter):
            try:
                provider = provider_getter(provider_id)
                if inspect.isawaitable(provider):
                    provider = await provider
                if provider is not None:
                    return provider
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[{PLUGIN_NAME}] 读取压缩模型 {provider_id} 失败: {exc!r}"
                )
        using_getter = getattr(self.context, "get_using_provider", None)
        if callable(using_getter):
            try:
                provider = using_getter(umo)
                if inspect.isawaitable(provider):
                    provider = await provider
                if provider is not None:
                    return provider
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 读取当前模型失败: {exc!r}")
        manager = getattr(self.context, "provider_manager", None)
        list_getter = getattr(manager, "get_insts", None)
        if callable(list_getter):
            try:
                providers = list_getter() or []
                if providers:
                    return providers[0]
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 读取模型列表失败: {exc!r}")
        return None

    @staticmethod
    def _format_history_for_summary(history: list[Any]) -> str:
        lines: list[str] = []
        labels = {"user": "用户", "assistant": "助手", "system": "系统"}
        for item in history:
            if not isinstance(item, dict):
                continue
            text = _message_text(item).strip()
            if not text:
                continue
            role = str(item.get("role") or "user").lower()
            lines.append(f"{labels.get(role, role)}：{text}")
        return "\n\n".join(lines)

    @staticmethod
    def _history_signature(history: list[Any]) -> str:
        raw = json.dumps(history, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """粗略估算 token 数：中英混合按约 2 字符/token。"""
        length = len(str(text or ""))
        if length <= 0:
            return 0
        return max(1, round(length / 2))

    @staticmethod
    def _usage_from_response(response: Any) -> dict[str, Any]:
        """从模型响应里读取 token 用量，兼容多种字段名。"""
        usage = getattr(response, "usage", None)
        if usage is None and isinstance(response, dict):
            usage = response.get("usage")
        if usage is None:
            return {}

        def pick(*names: str) -> int | None:
            for name in names:
                value = (
                    usage.get(name)
                    if isinstance(usage, dict)
                    else getattr(usage, name, None)
                )
                if isinstance(value, (int, float)) and value >= 0:
                    return int(value)
            return None

        input_tokens = pick("input_tokens", "prompt_tokens", "input")
        output_tokens = pick("output_tokens", "completion_tokens", "output")
        total_tokens = pick("total_tokens", "total")
        if total_tokens is None:
            if input_tokens is None and output_tokens is None:
                return {}
            total_tokens = (input_tokens or 0) + (output_tokens or 0)
        result: dict[str, Any] = {
            "input_tokens": input_tokens or 0,
            "output_tokens": output_tokens or 0,
            "total_tokens": total_tokens,
            "estimated": False,
        }
        return result

    async def _summarize_history(
        self, umo: str, history: list[Any], provider_id: str, prompt: str
    ) -> tuple[str, dict[str, Any]]:
        """直接把聊天记录与压缩提示词发给配置的模型，不经过人格/对话流程。"""
        provider = await self._compression_provider(provider_id, umo)
        if provider is None:
            raise RuntimeError(
                "未找到可用的压缩模型，请在插件配置中设置压缩模型或启用一个服务提供商"
            )
        text = self._format_history_for_summary(history)
        if not text:
            raise RuntimeError("对话没有可总结的文本内容")
        prompt = prompt or DEFAULT_COMPRESSION_PROMPT
        try:
            response = await asyncio.wait_for(
                provider.text_chat(
                    prompt=text,
                    system_prompt=prompt,
                    contexts=[],
                ),
                timeout=COMPRESSION_TIMEOUT,
            )
        except TypeError:
            response = await asyncio.wait_for(
                provider.text_chat(prompt=text, system_prompt=prompt),
                timeout=COMPRESSION_TIMEOUT,
            )
        summary = str(getattr(response, "completion_text", "") or "").strip()
        if not summary:
            raise RuntimeError("压缩模型没有返回内容")
        tokens = self._usage_from_response(response)
        if not tokens:
            # 模型没有返回用量时按字符估算，前端会标注「估算」。
            input_tokens = self._estimate_tokens(f"{prompt}\n{text}")
            output_tokens = self._estimate_tokens(summary)
            tokens = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "estimated": True,
            }
        return summary, tokens

    @staticmethod
    def _build_compression_message(summary: str) -> str:
        return (
            "【上下文压缩摘要 · 非用户输入】\n"
            "以下是之前对话的压缩摘要，请据此继续对话，不要向用户复述摘要本身。\n\n"
            f"{summary}\n\n"
            "（以上为压缩摘要，不是用户发言；请继续正常回应用户。）"
        )

    def _cleanup_compression_sessions(self) -> None:
        now = time.time()
        for key in list(self._compression_sessions):
            created = self._compression_sessions[key].get("created_at", 0)
            if now - created > COMPRESSION_SESSION_TTL:
                self._compression_sessions.pop(key, None)

    # -- 压缩任务队列 -----------------------------------------------------
    #
    # 总结可能耗时几十秒，WebUI 页面又随时可能刷新或关闭，因此把总结放进
    # 后台 asyncio 任务里：任务登记在 _compression_tasks，前端轮询
    # compress-tasks 恢复进度，完成后随时可以继续应用摘要，且可并发多个。

    # -- 压缩任务持久化 ---------------------------------------------------
    #
    # 任务写入插件 KV，插件重载/重启后仍能看到已完成的摘要并继续应用。
    # 运行中的任务无法跨进程恢复，重启后会标记为 interrupted 供用户重试。

    def _serialize_compression_task(
        self, task: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "id": str(task.get("id") or ""),
            "umo": str(task.get("umo") or ""),
            "cid": str(task.get("cid") or ""),
            "title": str(task.get("title") or ""),
            "status": str(task.get("status") or ""),
            "source": str(task.get("source") or ""),
            "keep_ratio": float(task.get("keep_ratio") or 0.0),
            "default_provider_id": str(task.get("default_provider_id") or ""),
            "default_prompt": str(task.get("default_prompt") or ""),
            "default_keep_ratio": float(task.get("default_keep_ratio") or 0.0),
            "tokens": dict(task.get("tokens") or {}),
            "messages": int(task.get("messages") or 0),
            "chars": int(task.get("chars") or 0),
            "kept_messages": int(task.get("kept_messages") or 0),
            "kept_chars": int(task.get("kept_chars") or 0),
            "summary": str(task.get("summary") or ""),
            "error": str(task.get("error") or ""),
            "created_at": float(task.get("created_at") or 0),
            "updated_at": float(task.get("updated_at") or 0),
            "finished_at": float(task.get("finished_at") or 0),
            "signature": str(task.get("signature") or ""),
            "merged": bool(task.get("merged")),
            "sources": list(task.get("sources") or []),
            "source_signatures": list(task.get("source_signatures") or []),
            "source_history": list(task.get("source_history") or []),
            "kept_history": list(task.get("kept_history") or []),
        }

    def _restore_compression_task(
        self, entry: dict[str, Any]
    ) -> dict[str, Any] | None:
        task_id = str(entry.get("id") or "").strip()
        umo = str(entry.get("umo") or "").strip()
        cid = str(entry.get("cid") or "").strip()
        if not task_id or not umo or not cid:
            return None
        status = str(entry.get("status") or "error")
        error = str(entry.get("error") or "")
        now = time.time()
        if status == "running":
            # 插件重启后原来的 asyncio 任务已不存在，只能标记为中断。
            status = "interrupted"
            error = "插件重启，总结已中断，请重试"
        return {
            "id": task_id,
            "umo": umo,
            "cid": cid,
            "title": str(entry.get("title") or ""),
            "status": status,
            "stage": status,
            "source": str(entry.get("source") or ""),
            "provider_id": "",
            "prompt": "",
            "keep_ratio": float(entry.get("keep_ratio") or 0.0),
            "default_provider_id": str(entry.get("default_provider_id") or ""),
            "default_prompt": str(entry.get("default_prompt") or ""),
            "default_keep_ratio": float(
                entry.get("default_keep_ratio")
                if entry.get("default_keep_ratio") is not None
                else entry.get("keep_ratio") or 0.0
            ),
            "tokens": dict(entry.get("tokens") or {}),
            "messages": int(entry.get("messages") or 0),
            "chars": int(entry.get("chars") or 0),
            "kept_messages": int(entry.get("kept_messages") or 0),
            "kept_chars": int(entry.get("kept_chars") or 0),
            "summary": str(entry.get("summary") or ""),
            "error": error,
            "created_at": float(entry.get("created_at") or now),
            "updated_at": float(entry.get("updated_at") or now),
            "finished_at": float(
                entry.get("finished_at") or entry.get("updated_at") or now
            ),
            "signature": str(entry.get("signature") or ""),
            "merged": bool(entry.get("merged")),
            "sources": [
                item
                for item in (entry.get("sources") or [])
                if isinstance(item, dict)
            ],
            "source_signatures": [
                item
                for item in (entry.get("source_signatures") or [])
                if isinstance(item, dict)
            ],
            "source_history": [
                item
                for item in (entry.get("source_history") or [])
                if isinstance(item, dict)
            ],
            "kept_history": [
                item
                for item in (entry.get("kept_history") or [])
                if isinstance(item, dict)
            ],
            "handle": None,
        }

    def _schedule_compression_save(self) -> None:
        """异步把压缩任务写回插件 KV，失败不影响主流程。"""
        if not callable(getattr(self, "put_kv_data", None)):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._compression_save_task and not self._compression_save_task.done():
            return
        try:
            self._compression_save_task = loop.create_task(
                self._save_compression_tasks()
            )
        except Exception:  # noqa: BLE001
            self._compression_save_task = None

    async def _save_compression_tasks(self) -> None:
        setter = getattr(self, "put_kv_data", None)
        if not callable(setter):
            return
        entries: list[dict[str, Any]] = []
        total_chars = 0
        ordered = sorted(
            self._compression_tasks.values(),
            key=lambda item: float(
                item.get("finished_at") or item.get("created_at") or 0
            ),
            reverse=True,
        )
        for task in ordered:
            item = self._serialize_compression_task(task)
            size = sum(
                len(_message_text(message))
                for message in item.get("source_history") or []
            ) + sum(
                len(_message_text(message))
                for message in item.get("kept_history") or []
            )
            if total_chars + size > MAX_PERSISTED_COMPRESSION_CHARS:
                # 超出体积上限时保留摘要、放弃原始历史：仍可查看与保存草稿，
                # 但重启后这类任务需要重新总结才能按新比例应用。
                item["source_history"] = []
                item["kept_history"] = []
                size = 0
            total_chars += size
            entries.append(item)
        try:
            await _maybe_await(setter(COMPRESSION_TASK_STORE_KEY, entries))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 保存压缩任务失败: {exc!r}")

    async def _load_compression_tasks(self) -> None:
        """从插件 KV 恢复压缩任务，插件重载后仍可继续。"""
        if self._compression_tasks_loaded:
            return
        self._compression_tasks_loaded = True
        getter = getattr(self, "get_kv_data", None)
        if not callable(getter):
            return
        try:
            stored = await _maybe_await(
                getter(COMPRESSION_TASK_STORE_KEY, [])
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 读取压缩任务失败: {exc!r}")
            return
        if not isinstance(stored, list):
            return
        restored = 0
        for entry in stored:
            if not isinstance(entry, dict):
                continue
            task = self._restore_compression_task(entry)
            if task is None or task["id"] in self._compression_tasks:
                continue
            self._compression_tasks[task["id"]] = task
            restored += 1
        if restored:
            logger.info(
                f"[{PLUGIN_NAME}] 已从插件存储恢复 {restored} 个压缩任务"
            )

    def _active_compression_tasks(self) -> list[dict[str, Any]]:
        return [
            task
            for task in self._compression_tasks.values()
            if task.get("status") == "running"
        ]

    def _find_compression_task(
        self, umo: str, cid: str, status: str = ""
    ) -> dict[str, Any] | None:
        for task in self._compression_tasks.values():
            if task.get("umo") != umo or task.get("cid") != cid:
                continue
            if status and task.get("status") != status:
                continue
            return task
        return None

    def _task_public(self, task: dict[str, Any]) -> dict[str, Any]:
        """任务对外结构：不含 source_history 等大字段。"""
        summary = str(task.get("summary") or "")
        return {
            "id": str(task.get("id") or ""),
            "umo": str(task.get("umo") or ""),
            "cid": str(task.get("cid") or ""),
            "title": str(task.get("title") or ""),
            "status": str(task.get("status") or "running"),
            "source": str(task.get("source") or ""),
            "keep_ratio": float(task.get("keep_ratio") or 0.0),
            "default_keep_ratio": float(task.get("default_keep_ratio") or 0.0),
            "merged": bool(task.get("merged")),
            "sources": [
                {
                    "umo": str(item.get("umo") or ""),
                    "cid": str(item.get("cid") or ""),
                    "title": str(item.get("title") or ""),
                }
                for item in (task.get("sources") or [])
                if isinstance(item, dict)
            ],
            "source_count": len(task.get("sources") or []),
            "tokens": dict(task.get("tokens") or {}),
            "messages": int(task.get("messages") or 0),
            "chars": int(task.get("chars") or 0),
            "kept_messages": int(task.get("kept_messages") or 0),
            "kept_chars": int(task.get("kept_chars") or 0),
            "summary": summary,
            "summary_chars": len(summary),
            "error": str(task.get("error") or ""),
            "created_at": float(task.get("created_at") or 0),
            "updated_at": float(task.get("updated_at") or 0),
            "finished_at": float(task.get("finished_at") or 0),
        }

    async def _compression_context(
        self, umo: str, cid: str, overrides: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, int]:
        """读取对话与压缩设置，准备总结所需的上下文。"""
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return None, "当前 AstrBot 版本不支持对话管理", 500
        conversation = await self._get_conversation(manager, umo, cid)
        if conversation is None:
            return None, "未找到该对话", 404
        history, parse_error = self._load_history(conversation)
        if parse_error:
            return None, parse_error, 400
        source_history = [
            item for item in history if not _is_refresh_snapshot(item)
        ]
        if len(source_history) < 2:
            return None, "对话消息太少，无法压缩", 400
        try:
            default_settings = await self._compression_settings(umo)
        except RuntimeError as exc:
            return None, str(exc), 400
        settings = dict(default_settings)
        overrides = overrides or {}
        if "provider_id" in overrides:
            settings["provider_id"] = str(
                overrides.get("provider_id") or ""
            ).strip()
        if "prompt" in overrides:
            prompt = str(overrides.get("prompt") or "").strip()
            if prompt:
                settings["prompt"] = prompt[:MAX_COMPRESSION_PROMPT_CHARS]
        if "keep_ratio" in overrides and overrides.get("keep_ratio") is not None:
            try:
                settings["keep_ratio"] = self._clamp_ratio(
                    float(overrides.get("keep_ratio"))
                )
            except (TypeError, ValueError):
                pass
        summary_history, kept_history = self._split_history_for_compression(
            source_history, float(settings.get("keep_ratio") or 0.0)
        )
        if not summary_history:
            return None, "对话消息太少，无法压缩", 400
        return {
            "conversation": conversation,
            "history": history,
            "source_history": source_history,
            "summary_history": summary_history,
            "kept_history": kept_history,
            "settings": settings,
            "default_settings": default_settings,
        }, "", 200

    async def _merge_context(
        self,
        sources: list[dict[str, str]],
        overrides: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str, int]:
        """读取多个对话并合并历史，准备合并压缩任务。"""
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return None, "当前 AstrBot 版本不支持对话管理", 500
        merged_history: list[Any] = []
        metas: list[dict[str, str]] = []
        signatures: list[dict[str, str]] = []
        for item in sources:
            umo = str(item.get("umo") or "").strip()
            cid = str(item.get("cid") or "").strip()
            if not umo or not cid:
                continue
            conversation = await self._get_conversation(manager, umo, cid)
            if conversation is None:
                return None, f"未找到对话 {cid}", 404
            history, parse_error = self._load_history(conversation)
            if parse_error:
                return None, parse_error, 400
            merged_history.extend(
                [msg for msg in history if not _is_refresh_snapshot(msg)]
            )
            metas.append(
                {
                    "umo": umo,
                    "cid": cid,
                    "title": str(getattr(conversation, "title", "") or ""),
                }
            )
            signatures.append(
                {
                    "umo": umo,
                    "cid": cid,
                    "signature": self._history_signature(history),
                }
            )
        if len(metas) < 2:
            return None, "至少选择两个对话才能合并压缩", 400
        if len(merged_history) < 2:
            return None, "对话消息太少，无法合并压缩", 400
        try:
            default_settings = await self._compression_settings(metas[0]["umo"])
        except RuntimeError as exc:
            return None, str(exc), 400
        settings = dict(default_settings)
        overrides = overrides or {}
        if "provider_id" in overrides:
            settings["provider_id"] = str(
                overrides.get("provider_id") or ""
            ).strip()
        if "prompt" in overrides:
            prompt = str(overrides.get("prompt") or "").strip()
            if prompt:
                settings["prompt"] = prompt[:MAX_COMPRESSION_PROMPT_CHARS]
        if "keep_ratio" in overrides and overrides.get("keep_ratio") is not None:
            try:
                settings["keep_ratio"] = self._clamp_ratio(
                    float(overrides.get("keep_ratio"))
                )
            except (TypeError, ValueError):
                pass
        # 合并压缩把全部源历史都交给模型总结；保留比例只在应用阶段
        # 作用于目标对话，避免部分源内容被保留而不参与总结。
        summary_history = list(merged_history)
        return {
            "sources": metas,
            "source_signatures": signatures,
            "source_history": merged_history,
            "summary_history": summary_history,
            "settings": settings,
            "default_settings": default_settings,
            "history": [],
        }, "", 200

    def _new_merge_task(self, context: dict[str, Any]) -> dict[str, Any]:
        """把多个对话合并成一个压缩任务。"""
        sources = context.get("sources") or []
        first = sources[0]
        task = self._new_compression_task(
            str(first.get("umo") or ""), str(first.get("cid") or ""), context
        )
        titles: list[str] = []
        for item in sources:
            title = str(item.get("title") or item.get("cid") or "")
            cid = str(item.get("cid") or "").replace("-", "")
            short = cid[:4]
            titles.append(f"{title}({short})" if short else title)
        task["merged"] = True
        task["sources"] = sources
        task["source_signatures"] = list(
            context.get("source_signatures") or []
        )
        task["title"] = " + ".join(titles)[:120]
        # 合并任务的保留部分按应用时的目标对话计算，不使用源对话的保留。
        task["kept_history"] = []
        return task

    def _new_compression_task(
        self, umo: str, cid: str, context: dict[str, Any]
    ) -> dict[str, Any]:
        now = time.time()
        settings = context.get("settings") or {}
        default_settings = context.get("default_settings") or settings
        kept_history = list(context.get("kept_history") or [])
        source_history = list(context.get("source_history") or [])
        conversation = context.get("conversation")
        return {
            "id": uuid.uuid4().hex[:12],
            "umo": umo,
            "cid": cid,
            "title": str(getattr(conversation, "title", "") or ""),
            "status": "running",
            "stage": "summarizing",
            "source": str(settings.get("source") or ""),
            "provider_id": str(settings.get("provider_id") or ""),
            "prompt": str(settings.get("prompt") or ""),
            "keep_ratio": self._clamp_ratio(
                float(settings.get("keep_ratio") or 0.0)
            ),
            "default_provider_id": str(default_settings.get("provider_id") or ""),
            "default_prompt": str(default_settings.get("prompt") or ""),
            "default_keep_ratio": self._clamp_ratio(
                float(default_settings.get("keep_ratio") or 0.0)
            ),
            "tokens": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "estimated": False,
            },
            "messages": len(source_history),
            "chars": sum(len(_message_text(item)) for item in source_history),
            "kept_messages": len(kept_history),
            "kept_chars": sum(len(_message_text(item)) for item in kept_history),
            "summary_history": list(context.get("summary_history") or []),
            "kept_history": kept_history,
            "source_history": source_history,
            "signature": self._history_signature(
                list(context.get("history") or [])
            ),
            "summary": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
            "finished_at": 0.0,
            "handle": None,
        }

    async def _run_compression_task(self, task_id: str) -> None:
        """后台执行总结；结果写回任务，供前端随时读取。"""
        task = self._compression_tasks.get(task_id)
        if task is None:
            return
        try:
            summary, tokens = await self._summarize_history(
                str(task.get("umo") or ""),
                list(task.get("summary_history") or []),
                str(task.get("provider_id") or ""),
                str(task.get("prompt") or ""),
            )
            task["summary"] = summary
            task["tokens"] = tokens
            task["status"] = "done"
            task["stage"] = "done"
            logger.info(
                f"[{PLUGIN_NAME}] 压缩任务完成：id={task_id} "
                f"umo={task.get('umo')} cid={task.get('cid')} "
                f"messages={task.get('messages')} summary_chars={len(summary)} "
                f"tokens={tokens.get('total_tokens')}"
                f"{'(estimated)' if tokens.get('estimated') else ''}"
            )
        except asyncio.CancelledError:
            task["status"] = "cancelled"
            task["stage"] = "cancelled"
            task["error"] = "任务已取消"
            logger.info(f"[{PLUGIN_NAME}] 压缩任务已取消：id={task_id}")
        except Exception as exc:  # noqa: BLE001
            task["status"] = "error"
            task["stage"] = "error"
            task["error"] = f"压缩失败：{exc}"
            logger.error(f"[{PLUGIN_NAME}] 压缩总结失败: {exc!r}")
        finally:
            task["finished_at"] = time.time()
            task["updated_at"] = task["finished_at"]
            task["summary_history"] = []
            task["handle"] = None
            self._schedule_compression_save()

    def _provider_options(self) -> list[dict[str, str]]:
        """列出可用于总结的模型，供总结前确认参数时选择。"""
        manager = getattr(self.context, "provider_manager", None)
        getter = getattr(manager, "get_insts", None)
        if not callable(getter):
            return []
        try:
            instances = list(getter() or [])
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 读取模型列表失败: {exc!r}")
            return []
        options: list[dict[str, str]] = []
        seen: set[str] = set()
        for instance in instances:
            provider_id = ""
            name = ""
            meta_getter = getattr(instance, "meta", None)
            if callable(meta_getter):
                try:
                    meta = meta_getter()
                    provider_id = str(getattr(meta, "id", "") or "")
                    model = str(getattr(meta, "model", "") or "")
                    provider_type = str(getattr(meta, "type", "") or "")
                    name = model or provider_type
                except Exception:  # noqa: BLE001
                    pass
            if not provider_id:
                config = getattr(instance, "provider_config", None)
                if isinstance(config, dict):
                    provider_id = str(config.get("id") or "")
                    name = str(config.get("model") or config.get("type") or "")
            if not provider_id or provider_id in seen:
                continue
            seen.add(provider_id)
            options.append({"id": provider_id, "name": name or provider_id})
        return options

    async def api_compress_options(self):
        """返回该对话的压缩默认参数与可选模型，供总结前确认。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            return error_response("缺少会话标识", status_code=400)
        try:
            settings = await self._compression_settings(umo)
        except RuntimeError as exc:
            return error_response(str(exc), status_code=400)
        return json_response(
            {
                "source": settings.get("source"),
                "prompt_source": settings.get("prompt_source") or "default",
                "bot_keys": list(settings.get("bot_keys") or []),
                "strategy": settings.get("strategy"),
                "provider_id": settings.get("provider_id") or "",
                "prompt": settings.get("prompt") or DEFAULT_COMPRESSION_PROMPT,
                "keep_ratio": float(settings.get("keep_ratio") or 0.0),
                "providers": self._provider_options(),
                "default_prompt": DEFAULT_COMPRESSION_PROMPT,
            }
        )

    async def api_compress_merge(self):
        """把多个对话合并成一个压缩任务。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        raw_sources = payload.get("sources")
        sources: list[dict[str, str]] = []
        if isinstance(raw_sources, list):
            for item in raw_sources:
                if not isinstance(item, dict):
                    continue
                sources.append(
                    {
                        "umo": str(item.get("umo") or "").strip(),
                        "cid": str(item.get("cid") or "").strip(),
                    }
                )
        if len(sources) < 2:
            return error_response(
                "至少选择两个对话才能合并压缩", status_code=400
            )
        await self._load_compression_tasks()
        context, message, status = await self._merge_context(
            sources,
            {
                "provider_id": payload.get("provider_id"),
                "prompt": payload.get("prompt"),
                "keep_ratio": payload.get("keep_ratio"),
            }
            if any(
                key in payload
                for key in ("provider_id", "prompt", "keep_ratio")
            )
            else None,
        )
        if context is None:
            return error_response(message, status_code=status or 400)

        task = self._new_merge_task(context)
        self._compression_tasks[task["id"]] = task
        self._schedule_compression_save()
        task["handle"] = asyncio.create_task(
            self._run_compression_task(task["id"])
        )
        return json_response({"ok": True, "task": self._task_public(task)})

    async def api_compress_start(self):
        """创建后台压缩任务，立即返回任务信息。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        await self._load_compression_tasks()

        running = self._find_compression_task(umo, cid, "running")
        if running is not None:
            # 同一对话已有任务在跑，直接复用它（例如刷新页面后重复点击）。
            return json_response(
                {"ok": True, "task": self._task_public(running), "reused": True}
            )

        context, message, status = await self._compression_context(
            umo,
            cid,
            {
                "provider_id": payload.get("provider_id"),
                "prompt": payload.get("prompt"),
                "keep_ratio": payload.get("keep_ratio"),
            }
            if any(
                key in payload
                for key in ("provider_id", "prompt", "keep_ratio")
            )
            else None,
        )
        if context is None:
            return error_response(message, status_code=status or 400)

        # 同一对话重新总结时丢掉旧的已结束任务，避免列表里堆叠。
        for key, existing in list(self._compression_tasks.items()):
            if existing.get("umo") == umo and existing.get("cid") == cid:
                self._compression_tasks.pop(key, None)

        task = self._new_compression_task(umo, cid, context)
        self._compression_tasks[task["id"]] = task
        self._schedule_compression_save()
        task["handle"] = asyncio.create_task(
            self._run_compression_task(task["id"])
        )
        return json_response({"ok": True, "task": self._task_public(task)})

    async def api_compress_save(self):
        """保存编辑后的摘要草稿到任务，插件重启后仍能继续应用。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        task_id = str(payload.get("task_id") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not task_id:
            return error_response("缺少任务标识", status_code=400)
        if not summary:
            return error_response("摘要不能为空", status_code=400)
        if len(summary) > MAX_COMPRESSION_SUMMARY_CHARS:
            return error_response("摘要过长，请精简后再试", status_code=400)
        await self._load_compression_tasks()
        task = self._compression_tasks.get(task_id)
        if task is None:
            return error_response(
                "任务不存在或已过期，请重新压缩", status_code=404
            )
        if task.get("status") == "running":
            return error_response("总结尚未完成，请稍候", status_code=409)
        keep_ratio = payload.get("keep_ratio")
        if keep_ratio is not None:
            try:
                task["keep_ratio"] = self._clamp_ratio(float(keep_ratio))
            except (TypeError, ValueError):
                pass
        task["summary"] = summary
        task["updated_at"] = time.time()
        self._schedule_compression_save()
        return json_response({"ok": True, "task": self._task_public(task)})

    async def api_compress_tasks(self):
        """列出压缩任务（运行中 + 近期已完成），刷新页面后据此恢复。"""
        if json_response is None:
            return None
        await self._load_compression_tasks()
        tasks = sorted(
            self._compression_tasks.values(),
            key=lambda item: float(item.get("created_at") or 0),
            reverse=True,
        )
        return json_response(
            {
                "tasks": [self._task_public(task) for task in tasks],
                "active": len(self._active_compression_tasks()),
            }
        )

    async def api_compress_cancel(self):
        """取消运行中的任务；已结束的任务直接从列表移除。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        task_id = str(payload.get("task_id") or "").strip()
        if not task_id:
            return error_response("缺少任务标识", status_code=400)
        await self._load_compression_tasks()
        task = self._compression_tasks.get(task_id)
        if task is None:
            return json_response({"ok": True, "removed": True})
        handle = task.get("handle")
        if task.get("status") == "running" and handle is not None:
            handle.cancel()
            task["status"] = "cancelled"
            task["stage"] = "cancelled"
            task["error"] = "任务已取消"
            task["finished_at"] = time.time()
            task["updated_at"] = task["finished_at"]
            self._schedule_compression_save()
            return json_response({"ok": True, "task": self._task_public(task)})
        self._compression_tasks.pop(task_id, None)
        self._schedule_compression_save()
        return json_response({"ok": True, "removed": True})

    async def api_compress_prepare(self):
        """兼容旧前端：同步等待一次总结，返回可编辑摘要与任务 ID。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        await self._load_compression_tasks()
        context, message, status = await self._compression_context(umo, cid)
        if context is None:
            return error_response(message, status_code=status or 400)

        task = self._new_compression_task(umo, cid, context)
        self._compression_tasks[task["id"]] = task
        self._schedule_compression_save()
        await self._run_compression_task(task["id"])
        if task.get("status") != "done":
            self._compression_tasks.pop(task["id"], None)
            return error_response(
                task.get("error") or "压缩失败", status_code=500
            )

        # 旧前端随后会调用不带 task_id 的 compress-apply。
        self._cleanup_compression_sessions()
        self._compression_sessions[f"{umo}|{cid}"] = {
            "signature": task.get("signature"),
            "kept_history": list(task.get("kept_history") or []),
            "source_history": list(task.get("source_history") or []),
            "source": task.get("source"),
            "created_at": time.time(),
        }
        return json_response(
            {
                "ok": True,
                "task_id": task.get("id"),
                "summary": task.get("summary") or "",
                "messages": task.get("messages") or 0,
                "chars": task.get("chars") or 0,
                "kept_messages": task.get("kept_messages") or 0,
                "kept_chars": task.get("kept_chars") or 0,
                "source": task.get("source"),
            }
        )

    async def api_compress_apply(self):
        """用摘要替换对话历史，保留摘要并继续对话。"""
        if json_response is None or error_response is None:
            return None
        payload = await self._json_body()
        umo = str(payload.get("umo") or "").strip()
        cid = str(payload.get("cid") or "").strip()
        task_id = str(payload.get("task_id") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        target_umo = str(payload.get("target_umo") or umo).strip() or umo
        target_cid = str(payload.get("target_cid") or cid).strip() or cid
        if not umo or not cid:
            return error_response("缺少会话或对话标识", status_code=400)
        await self._load_compression_tasks()

        key = f"{umo}|{cid}"
        session: dict[str, Any] | None
        task: dict[str, Any] | None = None
        keep_ratio = payload.get("keep_ratio")
        if task_id:
            task = self._compression_tasks.get(task_id)
            if task is None:
                return error_response(
                    "任务不存在或已过期，请重新压缩", status_code=409
                )
            if task.get("umo") != umo or task.get("cid") != cid:
                return error_response("任务与对话不匹配", status_code=409)
            task_status = str(task.get("status") or "")
            if task_status == "running":
                return error_response("总结尚未完成，请稍候", status_code=409)
            if task_status != "done":
                return error_response(
                    task.get("error") or "任务未成功完成，请重新压缩",
                    status_code=409,
                )
            session = {
                "signature": task.get("signature"),
                "kept_history": list(task.get("kept_history") or []),
                "source_history": list(task.get("source_history") or []),
            }
            if not summary:
                # 未编辑时直接使用任务保存的摘要。
                summary = str(task.get("summary") or "").strip()
        else:
            session = self._compression_sessions.get(key)

        if not summary:
            return error_response("摘要不能为空", status_code=400)
        if len(summary) > MAX_COMPRESSION_SUMMARY_CHARS:
            return error_response("摘要过长，请精简后再试", status_code=400)
        if session is None:
            return error_response("请先生成压缩摘要", status_code=409)
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return error_response("当前 AstrBot 版本不支持对话管理", status_code=500)
        conversation = await self._get_conversation(manager, umo, cid)
        if conversation is None:
            return error_response("未找到该对话", status_code=404)
        history, parse_error = self._load_history(conversation)
        if parse_error:
            return error_response(parse_error, status_code=400)

        merged = bool(task.get("merged")) if task is not None else False
        if not merged and self._history_signature(history) != session.get(
            "signature"
        ):
            return error_response(
                "对话在生成摘要后发生了变化，请重新压缩", status_code=409
            )
        if merged:
            # 合并任务需要确认每个源对话都没有在总结后变化。
            for entry in task.get("source_signatures") or []:
                src_conversation = await self._get_conversation(
                    manager, entry.get("umo"), entry.get("cid")
                )
                if src_conversation is None:
                    return error_response(
                        "源对话已不存在，请重新合并压缩", status_code=409
                    )
                src_history, src_error = self._load_history(src_conversation)
                if src_error:
                    return error_response(src_error, status_code=400)
                if self._history_signature(src_history) != entry.get(
                    "signature"
                ):
                    return error_response(
                        "源对话在生成摘要后发生了变化，请重新合并压缩",
                        status_code=409,
                    )

        # 目标对话：默认就是原对话，也可以把摘要投递到其他对话。
        same_target = target_umo == umo and target_cid == cid
        if same_target:
            target_conversation = conversation
            target_history = history
        else:
            target_conversation = await self._get_conversation(
                manager, target_umo, target_cid
            )
            if target_conversation is None:
                return error_response("未找到目标对话", status_code=404)
            target_history, target_parse_error = self._load_history(
                target_conversation
            )
            if target_parse_error:
                return error_response(target_parse_error, status_code=400)

        # 计算要保留的原始消息：
        # 同对话时用任务保存的原始历史拆分；跨对话时按目标对话自己的历史拆分。
        kept_history = list(session.get("kept_history") or [])
        source_history = list(session.get("source_history") or [])
        ratio: float | None = None
        if keep_ratio is not None:
            try:
                ratio = self._clamp_ratio(float(keep_ratio))
            except (TypeError, ValueError):
                ratio = None
        elif task is not None:
            ratio = self._clamp_ratio(float(task.get("keep_ratio") or 0.0))
        if ratio is not None:
            if same_target and not merged:
                if source_history:
                    _, kept_history = self._split_history_for_compression(
                        source_history, ratio
                    )
                elif ratio <= 0:
                    # 没有原始历史时，只能确认“全部清除”。
                    kept_history = []
                else:
                    return error_response(
                        "任务没有保存原始历史，无法调整保留比例；"
                        "请按原参数应用或重新压缩",
                        status_code=409,
                    )
            else:
                target_source = [
                    item
                    for item in target_history
                    if not _is_refresh_snapshot(item)
                ]
                _, kept_history = self._split_history_for_compression(
                    target_source, ratio
                )
            if task is not None:
                task["keep_ratio"] = ratio
        elif not same_target:
            # 旧 session 路径没有任务比例时，跨对话只写入摘要。
            kept_history = []

        original_cid = await self._current_cid(manager, target_umo)
        event = _WebEvent(
            target_umo,
            str(getattr(target_conversation, "platform_id", "") or ""),
        )
        try:
            backup_cid, backup_error = await self._create_backup_conversation(
                manager=manager,
                event=event,
                umo=target_umo,
                conversation=target_conversation,
                history=target_history,
                old_cid=target_cid,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 压缩前备份失败: {exc!r}")
            backup_cid, backup_error = None, f"压缩前备份失败：{exc}"
        finally:
            await self._restore_current_conversation(
                manager, target_umo, original_cid, target_cid
            )
        if not backup_cid:
            return error_response(
                backup_error or "压缩前备份失败，聊天记录未改动",
                status_code=500,
            )

        compressed = [
            {"role": "user", "content": self._build_compression_message(summary)}
        ] + list(kept_history)
        updater = getattr(manager, "update_conversation", None)
        if not callable(updater):
            return error_response(
                "当前 AstrBot 版本不支持写入对话历史", status_code=500
            )
        try:
            await _maybe_await(updater(target_umo, target_cid, compressed))
        except TypeError:  # pragma: no cover - 兼容不同版本的参数形式
            await _maybe_await(
                updater(target_umo, target_cid, history=compressed)
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 写入压缩摘要失败: {exc!r}")
            return error_response(f"压缩失败：{exc}", status_code=500)

        self._compression_sessions.pop(key, None)
        if task is not None:
            self._compression_tasks.pop(str(task.get("id") or ""), None)
        self._schedule_compression_save()
        self._invalidate_conversations_cache()
        target_title = str(getattr(target_conversation, "title", "") or "")
        logger.info(
            f"[{PLUGIN_NAME}] WebUI 上下文已压缩：umo={umo} cid={cid} "
            f"target={target_umo}|{target_cid} "
            f"summary_chars={len(summary)} backup_cid={backup_cid}"
        )
        source_count = len(task.get("sources") or []) if task else 0
        if merged:
            message = (
                f"已将 {source_count} 个对话的合并摘要写入"
                f"「{target_title or target_cid}」，并已备份该对话"
            )
        elif same_target:
            message = self._reply_text(
                self._str(
                    "reply_compress_success",
                    "上下文已压缩，聊天记录已替换为摘要",
                )
            )
        else:
            message = (
                f"已将摘要投递到「{target_title or target_cid}」，"
                "并已备份该对话"
            )
        return json_response(
            {
                "ok": True,
                "backup_cid": backup_cid,
                "target_umo": target_umo,
                "target_cid": target_cid,
                "target_title": target_title,
                "delivered": (not same_target) or merged,
                "merged": merged,
                "message": message,
            }
        )
