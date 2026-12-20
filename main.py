"""DeepSeek 服务端联网搜索插件。

三条路
------
A. **注入（默认开）**：请求本身带 ``{"type": "deepseek_web_search"}`` 时，
   由模型自己决定搜不搜。零额外延迟，但过程不可见；且 DeepSeek 不允许它
   和客户端 function 工具在非思考模式下共存（会 400），所以本轮只要挂了
   客户端工具就跳过。

B. **预检索（默认关，``presearch_enabled``）**：当 A 被跳过、而这句话看着
   又需要实时信息时，插件先单独发一次不带任何客户端工具的请求（只带
   ``deepseek_web_search``），拿到带来源的要点，再作为一条 user 补充消息
   插到本轮对话末尾，然后照常请求。代价是多一次往返（约 2~6 秒）。

C. **本地 LLM 工具（默认开，``tool_enabled``）**：注册一个属于本插件的
   FunctionTool ``deepseek_web_search``，模型想搜时手动调用。工具执行时
   插件内部单独发一次请求——不带任何 AstrBot 客户端工具，只带服务端
   ``deepseek_web_search``，把带来源的要点作为工具返回值交回模型。
   这是「聊天里挂了 59 个客户端工具」时唯一还能用的联网路子。

不改任何核心文件，只在 ``ProviderOpenAIOfficial._open_chat_request``
（astrbot/core/provider/sources/openai_source.py）外面包一层。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from astrbot.api import FunctionTool, logger
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_deepseek_websearch"

_TARGET_HOST = "api.deepseek.com"
_WEB_SEARCH_TOOL = {"type": "deepseek_web_search"}
TOOL_NAME = "deepseek_web_search"

_PATCHED_FLAG = "_deepseek_websearch_wrapped"
_ORIG_ATTR = "_deepseek_websearch_orig"
_OWNER_ATTR = "_deepseek_websearch_owner"
_TOKEN = object()

# 2026-12-20 配置项精简：以下 8 项已从 _conf_schema.json 移除，
# 行为按原先的默认值写死，不再读配置（改这些值需要改代码）。
_INJECT_WITH_CLIENT_TOOLS = False   # 原 inject_with_client_tools
_EXTRA_TOOLS: list = []             # 原 extra_tools
_TOOL_PROVIDER_ID = ""              # 原 tool_provider_id
_PRESEARCH_ALWAYS = False           # 原 presearch_always
_PRESEARCH_MODEL = "deepseek-chat"  # 原 presearch_model
_PRESEARCH_TIMEOUT = 20             # 原 presearch_timeout
_PRESEARCH_MAX_CHARS = 1200         # 原 presearch_max_chars
_PRESEARCH_CACHE_SECONDS = 300      # 原 presearch_cache_seconds

_STATE: dict[str, Any] = {
    "config": None,
    "enabled": False,
    "cache": {},          # 问题 -> (时间戳, 结果)
    "stats": {"inject": 0, "presearch": 0, "hit": 0, "tool": 0},
}

# 2026-12-20：去掉一聊就触发的高频词（今天/今日/现在/刚刚/几号/哪天/什么时候/
# 多少号/today/now/latest），只留「天气/新闻/汇率/股价/上映」这类硬词。
_DEFAULT_KEYWORDS = [
    "天气", "气温", "下雨", "台风", "新闻", "最新", "实时",
    "股价", "汇率", "比分", "赛果", "价格", "油价", "机票", "热搜", "新品",
    "上映", "发售", "发布会",
    "weather", "news", "price", "released",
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
    extra = _EXTRA_TOOLS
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
        if key:
            return str(key)
    except Exception:
        pass
    # 2026-12-20：provider_config 里没 key 时退回 AstrBot 运行期选择的 key，
    # 否则预检索会因为这个空 key 直接 return，还不报错。
    for attr in ("chosen_api_key", "api_key"):
        try:
            value = getattr(provider, attr, None)
            if isinstance(value, str) and value:
                return value
        except Exception:
            continue
    try:
        keys = getattr(provider, "api_keys", None)
        if isinstance(keys, (list, tuple)) and keys and keys[0]:
            return str(keys[0])
    except Exception:
        pass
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


def _inject_server_tools(provider: Any, payloads: Any, extra_body: Any) -> dict:
    """把服务端工具塞进本次请求（幂等）。

    返回回滚信息：{"added": [...], "target": "extra_body"|"payloads",
    "thinking_added": bool}，供 400 fail-open 时精确剥离本次注入的东西。
    """
    none = {"added": [], "target": None, "thinking_added": False}
    if not _STATE.get("enabled") or not _cfg("enabled", True):
        return none
    if not isinstance(payloads, dict) or not isinstance(extra_body, dict):
        return none
    if not _is_target_provider(provider):
        return none

    use_extra = isinstance(extra_body.get("tools"), list)
    target = extra_body if use_extra else payloads
    tools = target.get("tools")
    if tools is None:
        tools = []
    elif not isinstance(tools, list):
        return none

    client_count = _client_tool_count(tools)
    if client_count and not _INJECT_WITH_CLIENT_TOOLS:
        if _debug_enabled():
            logger.info(
                "[deepseek_websearch] 跳过注入：本轮带 %d 个客户端工具", client_count
            )
        return none

    fresh = [spec for spec in _server_tool_specs() if spec not in tools]
    if not fresh:
        return none
    tools.extend(fresh)
    target["tools"] = tools
    thinking_added = False
    if client_count:
        # 客户端工具 + 服务端搜索只能活在思考模式里，否则 400。
        if "thinking" not in extra_body:
            extra_body.setdefault("thinking", {"type": "enabled"})
            thinking_added = True
    _STATE["stats"]["inject"] += 1
    if _debug_enabled():
        logger.info(
            "[deepseek_websearch] 已注入 %d 个服务端工具（tools 共 %d 项）",
            len(fresh), len(tools),
        )
    return {
        "added": fresh,
        "target": "extra_body" if use_extra else "payloads",
        "thinking_added": thinking_added,
    }


def _rollback_injected(payloads: dict, extra_body: dict, info: dict) -> None:
    """把本次注入的服务端工具 / thinking 参数摘掉（400 兜底重试用）。"""
    if not isinstance(info, dict) or not info.get("added"):
        return
    target = extra_body if info.get("target") == "extra_body" else payloads
    tools = target.get("tools")
    if isinstance(tools, list):
        added = info.get("added") or []
        tools[:] = [item for item in tools if item not in added]
        if not tools:
            target.pop("tools", None)
            target.pop("tool_choice", None)
    if info.get("thinking_added"):
        extra_body.pop("thinking", None)


def _http_status(exc: BaseException) -> int | None:
    """尽量从 OpenAI/httpx 异常里取 HTTP 状态码。"""
    for attr in ("status_code", "status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        code = body.get("code")
        err = body.get("error")
        if code is None and isinstance(err, dict):
            code = err.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


# --------------------------------------------------------------------------- B：预检索


async def _run_search(
    provider: Any,
    question: str,
    *,
    errors: list[str] | None = None,
) -> str:
    """单独发一次只带服务端搜索工具的请求。

    预检索（B）与 LLM 工具（C）共用这一份逻辑。
    ``errors`` 传入 list 时，失败原因会追加进去（供 LLM 工具回报给模型）；
    不传则保持老行为：失败静默返回空串。
    """
    base = _provider_base_url(provider)
    url = _endpoint_from_base(base)
    key = _provider_key(provider)
    if not key:
        if errors is not None:
            errors.append("该渠道没有可用的 API Key（provider_config / 运行期 key 都为空）")
        return ""
    timeout = float(_PRESEARCH_TIMEOUT)
    body = {
        "model": _PRESEARCH_MODEL,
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
        if errors is not None:
            if isinstance(exc, httpx.TimeoutException):
                errors.append(f"请求超时（超过 {timeout:g} 秒）")
            else:
                status = _http_status(exc)
                head = f"HTTP {status}：" if status else f"{type(exc).__name__}: "
                errors.append(head + str(exc)[:200])
        return ""

    try:
        message = data["choices"][0]["message"]
        text = str(message.get("content") or "").strip()
    except Exception:
        if errors is not None:
            errors.append("上游返回结构异常（没有 choices[0].message）")
        return ""
    if not text:
        if errors is not None:
            errors.append("DeepSeek 没有返回任何内容（可能没触发搜索或被安全策略拦截）")
        return ""
    limit = int(_PRESEARCH_MAX_CHARS)
    if len(text) > limit:
        text = text[:limit] + "…"
    _STATE["stats"]["presearch"] += 1
    return text


def _read_cache(question: str) -> str:
    seconds = int(_PRESEARCH_CACHE_SECONDS)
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
    # 2026-12-20：只有「注入确实被跳过」时才预检索。
    # 原来只看 client_count>0——若 inject_with_client_tools=true，本来就会注入，
    # 再跑预检索就成了同一轮搜索两次（双倍延迟 + token）。
    # 配置项精简后 inject_with_client_tools / presearch_always 都写死为 False。
    injection_skipped = bool(client_count and not _INJECT_WITH_CLIENT_TOOLS)
    if not injection_skipped and not _PRESEARCH_ALWAYS:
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


# --------------------------------------------------------------------------- C：LLM 工具


async def _resolve_tool_provider(context: Any, event: Any) -> tuple[Any | None, str]:
    """给 LLM 工具挑一个 DeepSeek 官方渠道，返回 (provider, 失败原因)。

    配置项精简后不再支持 tool_provider_id 指定渠道（写死为空），
    一律走「当前会话渠道 → 第一个 api.deepseek.com 渠道」的自动挑选。
    """
    umo = None
    try:
        umo = event.unified_msg_origin
    except Exception:
        umo = None
    provider = None
    try:
        getter = getattr(context, "get_using_provider_async", None)
        if getter is not None:
            provider = await getter(umo=umo)
        else:
            provider = context.get_using_provider(umo=umo)
    except Exception:
        provider = None
    if provider is not None and _is_target_provider(provider):
        return provider, ""

    try:
        for candidate in context.get_all_providers():
            if _is_target_provider(candidate):
                return candidate, ""
    except Exception:
        pass
    return (
        None,
        "没找到可用的 DeepSeek 官方渠道（base_url 需包含 api.deepseek.com）",
    )


@dataclass
class DeepSeekWebSearchTool(FunctionTool):
    """按需手动调用的 DeepSeek 联网搜索。"""

    astr_context: Any = field(repr=False, default=None)
    name: str = TOOL_NAME
    description: str = (
        "用 DeepSeek 官方服务端联网搜索查实时信息。需要最新/会变的事实"
        "（新闻、天气、价格、汇率、赛事、版本发布、上映/发售、人物近况、"
        "你不确定或知识可能过期的事）时调用。\n"
        "参数 query 写成一句完整的问题或关键词（中文即可）。\n"
        "返回：带来源标注的简明要点（可能包含【站点 日期】），拿不到会返回以"
        "“联网搜索失败：”开头的错误说明。\n"
        "代价：多一次往返（约 2~6 秒），不要为闲聊或已知常识调用。\n"
        "工具返回只有你看得到，用户看不到；回答时请把来源自然带上。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要联网核实的问题，一句完整的话或几个关键词。",
                },
            },
            "required": ["query"],
        }
    )

    async def run(self, event: Any = None, query: str = "") -> str:
        """执行搜索；任何异常都转成可读文本，绝不抛出去炸对话。"""
        try:
            question = str(query or "").strip()
            if not question:
                return "联网搜索失败：query 为空，请传入要搜索的问题。"
            if not _cfg("enabled", True):
                return "联网搜索失败：插件总开关 enabled 已关闭。"
            provider, reason = await _resolve_tool_provider(self.astr_context, event)
            if provider is None:
                return f"联网搜索失败：{reason}"

            text = _read_cache(question)
            if not text:
                errors: list[str] = []
                text = await _run_search(provider, question, errors=errors)
                if not text:
                    detail = "；".join(errors) if errors else "上游没有返回内容"
                    if _debug_enabled():
                        logger.info("[deepseek_websearch] LLM 工具检索失败：%s", detail)
                    return f"联网搜索失败：{detail}"
                _write_cache(question, text)

            _STATE["stats"]["tool"] = _STATE["stats"].get("tool", 0) + 1
            if _debug_enabled():
                logger.info("[deepseek_websearch] LLM 工具检索完成（%d 字）", len(text))
            return text
        except Exception as exc:
            logger.warning("[deepseek_websearch] LLM 工具异常：%r", exc)
            return f"联网搜索失败：{type(exc).__name__}: {str(exc)[:200]}"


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
    # 2026-12-20：启动时核一下私有方法签名，AstrBot 升级改签名时先留痕，
    # 别等请求打出去才发现注入没生效。
    try:
        import inspect

        params = list(inspect.signature(original).parameters)
        if "payloads" not in params or "extra_body" not in params:
            logger.warning(
                "[deepseek_websearch] _open_chat_request 签名变了（%s），"
                "注入可能不生效，请核对 AstrBot 版本",
                ", ".join(params[:6]),
            )
    except (TypeError, ValueError):
        pass

    @asynccontextmanager
    async def _open_chat_request_wrapper(self, payloads, extra_body, **kwargs):
        try:
            await _presearch_and_attach(self, payloads, extra_body)
        except Exception as exc:
            logger.warning("[deepseek_websearch] 预检索异常（已忽略）：%r", exc)
        injected = {"added": [], "target": None, "thinking_added": False}
        try:
            injected = _inject_server_tools(self, payloads, extra_body)
        except Exception as exc:
            logger.warning("[deepseek_websearch] 注入异常（已忽略）：%r", exc)
        entered = False
        try:
            async with original(self, payloads, extra_body, **kwargs) as result:
                entered = True
                yield result
            return
        except Exception as exc:
            # 只对「进入请求阶段」的 400 兜底：响应已开始产出后再失败不能重试。
            if entered or not injected.get("added") or _http_status(exc) != 400:
                raise
            logger.warning(
                "[deepseek_websearch] 服务端工具被上游 400 拒绝（model=%r），"
                "剥离本次注入后重试一次：%s",
                payloads.get("model") or extra_body.get("model") or "?",
                str(exc)[:300],
            )
            _rollback_injected(payloads, extra_body, injected)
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
    desc="给 api.deepseek.com 渠道提供联网搜索：注入服务端工具、预检索，或注册 LLM 工具 deepseek_web_search 按需手动调用。",
    version="v1.2.1",
)
class DeepSeekWebSearchPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config
        self._patched = False
        self._tool = None

        _STATE["config"] = config
        _STATE["enabled"] = bool(_cfg("enabled", True))
        _STATE["cache"] = {}

        # 先注册 LLM 工具：它不依赖 patch，patch 失败（下面的 early return）也得能搜。
        if _cfg("tool_enabled", True):
            try:
                self._tool = DeepSeekWebSearchTool(astr_context=self.context)
                self.context.add_llm_tools(self._tool)
            except Exception as exc:
                self._tool = None
                logger.warning("[deepseek_websearch] 注册 LLM 工具失败（不影响注入/预检索）：%r", exc)

        try:
            self._patched = _install_patch()
        except Exception as exc:
            self._patched = False
            logger.warning("[deepseek_websearch] 安装 patch 失败（注入/预检索不生效）：%r", exc)
            return

        if self._patched:
            logger.info(
                "[deepseek_websearch] 已启用 v1.2.1｜注入=%s｜预检索=%s｜LLM 工具=%s",
                "开" if _cfg("enabled", True) else "关",
                "开" if _cfg("presearch_enabled", False) else "关",
                TOOL_NAME if self._tool is not None else "未注册",
            )

    def _remove_tool(self) -> None:
        """注销本实例注册的 LLM 工具（按对象身份，避免误删同名工具）。"""
        tool, self._tool = self._tool, None
        if tool is None:
            return
        try:
            manager = getattr(getattr(self.context, "provider_manager", None), "llm_tools", None)
            if manager is None:
                return
            tool.active = False
            func_list = getattr(manager, "func_list", None)
            if isinstance(func_list, list) and tool in func_list:
                func_list.remove(tool)
                return
            manager.remove_func(TOOL_NAME)
        except Exception as exc:
            logger.warning("[deepseek_websearch] 注销 LLM 工具失败：%r", exc)

    async def terminate(self) -> None:
        _STATE["enabled"] = False
        _STATE["config"] = None
        self._remove_tool()
        if self._patched:
            try:
                _remove_patch()
            except Exception as exc:
                logger.warning("[deepseek_websearch] 还原 patch 失败：%r", exc)
        self._patched = False
        logger.info("[deepseek_websearch] 已停用，patch 已还原")
