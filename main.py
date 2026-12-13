"""DeepSeek 服务端联网搜索插件。

两条路
------
A. **注入（默认开）**：请求本身带 ``{"type": "deepseek_web_search"}`` 时，
   由模型自己决定搜不搜。零额外延迟，但过程不可见；且 DeepSeek 不允许它
   和客户端 function 工具在非思考模式下共存（会 400），所以本轮只要挂了
   客户端工具就跳过。

B. **预检索（默认关，``presearch_enabled``）**：当 A 被跳过、而这句话看着
   又需要实时信息时，插件先单独发一次不带任何客户端工具的请求（只带
   ``deepseek_web_search``），拿到带来源的要点，再作为一条 user 补充消息
   插到本轮对话末尾，然后照常请求。代价是多一次往返（约 2~6 秒）。

不改任何核心文件，只在 ``ProviderOpenAIOfficial._open_chat_request``
（astrbot/core/provider/sources/openai_source.py）外面包一层。
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from astrbot.api import logger
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_deepseek_websearch"

_TARGET_HOST = "api.deepseek.com"
_WEB_SEARCH_TOOL = {"type": "deepseek_web_search"}

_PATCHED_FLAG = "_deepseek_websearch_wrapped"
_ORIG_ATTR = "_deepseek_websearch_orig"
_OWNER_ATTR = "_deepseek_websearch_owner"
_TOKEN = object()

_STATE: dict[str, Any] = {
    "config": None,
    "enabled": False,
    "cache": {},          # 问题 -> (时间戳, 结果)
    "stats": {"inject": 0, "presearch": 0, "hit": 0},
}

_DEFAULT_KEYWORDS = [
    "天气", "气温", "下雨", "台风", "新闻", "最新", "今天", "今日", "现在", "刚刚",
    "实时", "股价", "汇率", "比分", "赛果", "价格", "油价", "机票", "热搜", "新品",
    "上映", "发售", "发布会", "几号", "哪天", "什么时候", "多少号",
    "weather", "news", "latest", "price", "released", "today", "now",
]


# --------------------------------------------------------------------------- 配置


def _cfg(key: str, default: Any) -> Any:
    config = _STATE.get("config")
    if config is None:
        return default
    try:
        value = config.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def _debug_enabled() -> bool:
    return bool(_cfg("debug", False))


def _server_tool_specs() -> list[dict]:
    specs: list[dict] = [dict(_WEB_SEARCH_TOOL)]
    extra = _cfg("extra_tools", [])
    if isinstance(extra, str):
        extra = [extra]
    if isinstance(extra, (list, tuple)):
        for item in extra:
            if isinstance(item, str) and item.strip():
                specs.append({"type": item.strip()})
            elif isinstance(item, dict) and item.get("type"):
                specs.append(dict(item))
    unique: list[dict] = []
    for spec in specs:
        if spec not in unique:
            unique.append(spec)
    return unique


# --------------------------------------------------------------------------- 通用


def _provider_base_url(provider: Any) -> str:
    base = ""
    try:
        config = getattr(provider, "provider_config", None) or {}
        if isinstance(config, dict):
            base = str(config.get("api_base") or "")
    except Exception:
        base = ""
    if not base:
        try:
            base = str(getattr(getattr(provider, "client", None), "base_url", "") or "")
        except Exception:
            base = ""
    return base.rstrip("/")


def _is_target_provider(provider: Any) -> bool:
    return _TARGET_HOST in _provider_base_url(provider)


def _endpoint_from_base(base: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _provider_key(provider: Any) -> str:
    try:
        config = getattr(provider, "provider_config", None) or {}
        key = config.get("key") if isinstance(config, dict) else None
        if isinstance(key, (list, tuple)) and key:
            key = key[0]
        return str(key or "")
    except Exception:
        return ""


def _client_tool_count(tools: Any) -> int:
    if not isinstance(tools, list):
        return 0
    return sum(1 for item in tools if isinstance(item, dict) and item.get("type") == "function")


def _last_user_text(payloads: dict) -> str:
    messages = payloads.get("messages")
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") in ("text", "input_text")
            ]
            return "\n".join(p for p in parts if p).strip()
    return ""


def _never_mentions_anything(text: str) -> bool:
    """明显不需要联网的：空、太短、纯符号。"""
    stripped = text.strip()
    if len(stripped) < 5:
        return True
    if stripped in ("好", "嗯", "哦", "在吗", "人呢"):
        return True
    return False


def _looks_needy(text: str) -> bool:
    if _never_mentions_anything(text):
        return False
    words = _cfg("presearch_keywords", _DEFAULT_KEYWORDS)
    if not isinstance(words, (list, tuple)):
        words = _DEFAULT_KEYWORDS
    lowered = text.lower()
    hit = [str(word) for word in words if str(word).strip() and str(word).lower() in lowered]
    if _debug_enabled():
        logger.info("[deepseek_websearch] 判定「%s」→ %s", text[:40], hit or "未命中关键词")
    return bool(hit)


# --------------------------------------------------------------------------- A：注入


def _inject_server_tools(provider: Any, payloads: Any, extra_body: Any) -> int:
    """把服务端工具塞进本次请求（幂等）。返回注入的服务端工具个数。"""
    if not _STATE.get("enabled") or not _cfg("enabled", True):
        return 0
    if not isinstance(payloads, dict) or not isinstance(extra_body, dict):
        return 0
    if not _is_target_provider(provider):
        return 0

    target = extra_body if isinstance(extra_body.get("tools"), list) else payloads
    tools = target.get("tools")
    if tools is None:
        tools = []
    elif not isinstance(tools, list):
        return 0

    client_count = _client_tool_count(tools)
    if client_count and not _cfg("inject_with_client_tools", False):
        if _debug_enabled():
            logger.info(
                "[deepseek_websearch] 跳过注入：本轮带 %d 个客户端工具", client_count
            )
        return 0

    added = 0
    for spec in _server_tool_specs():
        if spec not in tools:
            tools.append(spec)
            added += 1
    if not added:
        return 0

    target["tools"] = tools
    if client_count:
        extra_body.setdefault("thinking", {"type": "enabled"})
    _STATE["stats"]["inject"] += 1
    if _debug_enabled():
        logger.info(
            "[deepseek_websearch] 已注入 %d 个服务端工具（tools 共 %d 项）", added, len(tools)
        )
    return added


# --------------------------------------------------------------------------- B：预检索


async def _run_search(provider: Any, question: str) -> str:
    base = _provider_base_url(provider)
    url = _endpoint_from_base(base)
    key = _provider_key(provider)
    if not key:
        return ""
    timeout = float(_cfg("presearch_timeout", 20) or 20)
    body = {
        "model": _cfg("presearch_model", "deepseek-chat"),
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是检索助手。请用联网搜索工具核实后再回答，"
                    "只输出要点，每条一行，不超过五条，"
                    "每条末尾用【站点 日期】标注来源。查不到就直说查不到。"
                ),
            },
            {"role": "user", "content": question},
        ],
        "tools": [dict(_WEB_SEARCH_TOOL)],
        "temperature": 0,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        if _debug_enabled():
            logger.info("[deepseek_websearch] 预检索失败：%r", exc)
        return ""

    try:
        message = data["choices"][0]["message"]
        text = str(message.get("content") or "").strip()
    except Exception:
        return ""
    if not text:
        return ""
    limit = int(_cfg("presearch_max_chars", 1200) or 1200)
    if len(text) > limit:
        text = text[:limit] + "…"
    _STATE["stats"]["presearch"] += 1
    return text


def _read_cache(question: str) -> str:
    seconds = int(_cfg("presearch_cache_seconds", 300) or 0)
    if seconds <= 0:
        return ""
    hit = _STATE["cache"].get(question)
    if not hit:
        return ""
    stamp, text = hit
    if time.time() - stamp > seconds:
        _STATE["cache"].pop(question, None)
        return ""
    _STATE["stats"]["hit"] += 1
    return text


def _write_cache(question: str, text: str) -> None:
    cache = _STATE["cache"]
    if len(cache) > 64:
        cache.clear()
    cache[question] = (time.time(), text)


async def _presearch_and_attach(provider: Any, payloads: Any, extra_body: Any) -> None:
    """需要就检索，把结果作为一条补充 user 消息挂到本轮末尾。"""
    if not _STATE.get("enabled") or not _cfg("presearch_enabled", False):
        return
    if not _is_target_provider(provider):
        return

    tools = extra_body.get("tools") if isinstance(extra_body.get("tools"), list) else payloads.get("tools")
    client_count = _client_tool_count(tools)
    if client_count == 0 and not _cfg("presearch_always", False):
        # 没挂客户端工具时，走注入那条路就够了，不额外花一次往返。
        return

    messages = payloads.get("messages")
    if not isinstance(messages, list):
        return
    question = _last_user_text(payloads)
    if not _looks_needy(question):
        return

    text = _read_cache(question)
    if not text:
        text = await _run_search(provider, question)
        if not text:
            return
        _write_cache(question, text)

    # 关键：绝不动原列表。那个 list 可能就是会话历史本身，
    # 原地 append 会把补充资料当成一条真实的用户消息存进去。
    payloads["messages"] = list(messages) + [
        {
            "role": "user",
            "content": (
                "（系统补充：以下是刚刚联网检索到的资料，可能不完整或有时效误差，"
                "回答时请据此核实，并保留来源。）\n" + text
            ),
        }
    ]
    if _debug_enabled():
        logger.info("[deepseek_websearch] 预检索结果已附加（%d 字）", len(text))


# --------------------------------------------------------------------------- patch


def _install_patch() -> bool:
    from contextlib import asynccontextmanager

    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    cls = ProviderOpenAIOfficial
    current = getattr(cls, "_open_chat_request", None)
    if current is None:
        logger.warning("[deepseek_websearch] 找不到 _open_chat_request，跳过 patch")
        return False
    if getattr(current, _OWNER_ATTR, None) is _TOKEN:
        return True

    original = getattr(current, _ORIG_ATTR, None) or current

    @asynccontextmanager
    async def _open_chat_request_wrapper(self, payloads, extra_body, **kwargs):
        try:
            await _presearch_and_attach(self, payloads, extra_body)
        except Exception as exc:
            logger.warning("[deepseek_websearch] 预检索异常（已忽略）：%r", exc)
        try:
            _inject_server_tools(self, payloads, extra_body)
        except Exception as exc:
            logger.warning("[deepseek_websearch] 注入异常（已忽略）：%r", exc)
        async with original(self, payloads, extra_body, **kwargs) as result:
            yield result

    setattr(_open_chat_request_wrapper, _PATCHED_FLAG, True)
    setattr(_open_chat_request_wrapper, _ORIG_ATTR, original)
    setattr(_open_chat_request_wrapper, _OWNER_ATTR, _TOKEN)

    cls._open_chat_request = _open_chat_request_wrapper
    return True


def _remove_patch() -> None:
    try:
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    except Exception:
        return
    cls = ProviderOpenAIOfficial
    current = getattr(cls, "_open_chat_request", None)
    if current is None or getattr(current, _OWNER_ATTR, None) is not _TOKEN:
        return
    original = getattr(current, _ORIG_ATTR, None)
    if original is not None:
        cls._open_chat_request = original


# --------------------------------------------------------------------------- 插件


@register(
    name=PLUGIN_NAME,
    author="Jade",
    desc="给 api.deepseek.com 渠道提供联网搜索：注入服务端工具，或在带工具的对话里先检索再回答。",
    version="v1.1.0",
)
class DeepSeekWebSearchPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config
        self._patched = False

        _STATE["config"] = config
        _STATE["enabled"] = bool(_cfg("enabled", True))
        _STATE["cache"] = {}

        try:
            self._patched = _install_patch()
        except Exception as exc:
            self._patched = False
            logger.warning("[deepseek_websearch] 安装 patch 失败（插件不生效）：%r", exc)
            return

        if self._patched:
            logger.info(
                "[deepseek_websearch] 已启用 v1.1.0｜注入=%s｜预检索=%s",
                "开" if _cfg("enabled", True) else "关",
                "开" if _cfg("presearch_enabled", False) else "关",
            )

    async def terminate(self) -> None:
        _STATE["enabled"] = False
        _STATE["config"] = None
        if self._patched:
            try:
                _remove_patch()
            except Exception as exc:
                logger.warning("[deepseek_websearch] 还原 patch 失败：%r", exc)
        self._patched = False
        logger.info("[deepseek_websearch] 已停用，patch 已还原")
