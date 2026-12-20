"""最小 stub 测试：验证 LLM 工具 deepseek_web_search。

跑法（不需要启动 AstrBot，也不发真实网络请求）：
    D:\\AstrBot\\backend\\python\\python.exe tests\\test_llm_tool.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import traceback
from pathlib import Path

APP_DIR = Path(r"D:\AstrBot\backend\app")
if APP_DIR.exists() and str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

PLUGIN_DIR = Path(__file__).resolve().parent.parent
MAIN_PATH = PLUGIN_DIR / "main.py"

import httpx  # noqa: E402


def load_plugin_module():
    spec = importlib.util.spec_from_file_location("dsweb_main_under_test", MAIN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- stubs


class FakeHTTPError(Exception):
    def __init__(self, status: int):
        super().__init__(f"Client error '{status}'")
        self.status_code = status


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise FakeHTTPError(self.status_code)

    def json(self) -> dict:
        return self._payload


class FakeAsyncClient:
    calls: list[dict] = []
    payload: dict = {}
    status: int = 200
    raise_exc: BaseException | None = None

    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):  # noqa: A002
        FakeAsyncClient.calls.append({"url": url, "headers": headers, "json": json})
        if FakeAsyncClient.raise_exc is not None:
            raise FakeAsyncClient.raise_exc
        return FakeResponse(FakeAsyncClient.payload, FakeAsyncClient.status)

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.status = 200
        cls.raise_exc = None
        cls.payload = {
            "choices": [
                {
                    "message": {
                        "content": "- 上海今天多云，18~24℃【weather.com.cn 2026-12-20】"
                    }
                }
            ]
        }


class FakeProvider:
    def __init__(self, base="https://api.deepseek.com/v1", key="sk-test", pid="deepseek"):
        self.provider_config = {"api_base": base, "key": [key]}
        self.client = None
        self.id = pid


class FakeToolManager:
    def __init__(self):
        self.func_list = []

    def remove_func(self, name):
        for i, f in enumerate(self.func_list):
            if f.name == name:
                self.func_list.pop(i)
                break


class FakeProviderManager:
    def __init__(self):
        self.llm_tools = FakeToolManager()


class FakeContext:
    def __init__(self, providers, using=None):
        self.provider_manager = FakeProviderManager()
        self._providers = list(providers)
        self._using = using

    def add_llm_tools(self, *tools):
        names = {t.name for t in self.provider_manager.llm_tools.func_list}
        for tool in tools:
            tool.handler_module_path = getattr(tool, "__module__", "")
            if tool.name in names:
                self.provider_manager.llm_tools.remove_func(tool.name)
            self.provider_manager.llm_tools.func_list.append(tool)

    async def get_using_provider_async(self, umo=None):
        return self._using

    def get_all_providers(self):
        return list(self._providers)

    def get_provider_by_id(self, provider_id):
        for p in self._providers:
            if getattr(p, "id", None) == provider_id:
                return p
        return None


class FakeEvent:
    unified_msg_origin = "test:FriendMessage:1"


# 2026-12-20 配置项精简：配置只剩 5 项，其余 8 项行为写死在 main.py 的常量里。
BASE_CONFIG = {
    "enabled": True,
    "tool_enabled": True,
    "presearch_enabled": False,
    "debug": False,
}

SCHEMA_KEYS = ["enabled", "tool_enabled", "presearch_enabled", "presearch_keywords", "debug"]
REMOVED_KEYS = [
    "inject_with_client_tools",
    "extra_tools",
    "tool_provider_id",
    "presearch_always",
    "presearch_model",
    "presearch_timeout",
    "presearch_max_chars",
    "presearch_cache_seconds",
]


# --------------------------------------------------------------------------- tests


def check(label: str, condition: bool, extra: str = "") -> None:
    if not condition:
        raise AssertionError(f"{label} 失败 {extra}")
    print(f"[PASS] {label}")


async def main() -> None:
    mod = load_plugin_module()
    mod.httpx = httpx  # 用真实 httpx 的异常类型，客户端本身替换成 stub
    real_async_client = httpx.AsyncClient
    httpx.AsyncClient = FakeAsyncClient

    try:
        provider = FakeProvider()
        ctx = FakeContext([provider], using=provider)
        plugin = mod.DeepSeekWebSearchPlugin(ctx, dict(BASE_CONFIG))

        tools = ctx.provider_manager.llm_tools.func_list
        check("注册了一个工具", len(tools) == 1, f"实际 {len(tools)}")
        tool = tools[0]
        check("工具名 = deepseek_web_search", tool.name == "deepseek_web_search")
        check(
            "参数只有 query 且必填",
            list(tool.parameters["properties"]) == ["query"]
            and tool.parameters["required"] == ["query"],
            str(tool.parameters),
        )
        check("描述非空", bool(tool.description.strip()))

        # 1) 正常搜索：请求体必须只带服务端工具，不带任何客户端工具
        FakeAsyncClient.reset()
        text = await tool.run(event=FakeEvent(), query="上海今天天气")
        check("返回带来源文本", "上海今天多云" in text, text)
        call = FakeAsyncClient.calls[-1]
        body = call["json"]
        check("只带服务端 web_search", body["tools"] == [{"type": "deepseek_web_search"}], str(body["tools"]))
        check("没有客户端 function 工具", "functions" not in body and "tool_choice" not in body)
        check("模型固定为 deepseek-chat（原 presearch_model）", body["model"] == "deepseek-chat")
        check("问题原样发出", body["messages"][-1]["content"] == "上海今天天气")
        check("endpoint 正确", call["url"] == "https://api.deepseek.com/v1/chat/completions", call["url"])
        check("带 Bearer key", call["headers"]["Authorization"] == "Bearer sk-test")

        # 2) 缓存命中：同问题不再发请求
        before = len(FakeAsyncClient.calls)
        text2 = await tool.run(event=FakeEvent(), query="上海今天天气")
        check("缓存命中不重复请求", len(FakeAsyncClient.calls) == before and text2 == text)

        # 3) 截断：超过内部常量 1200（原 presearch_max_chars）截断并加省略号
        FakeAsyncClient.reset()
        FakeAsyncClient.payload = {
            "choices": [{"message": {"content": "长" * 3000}}]
        }
        long_text = await tool.run(event=FakeEvent(), query="截断测试问题")
        check("按内部上限 1200 截断", len(long_text) == 1201 and long_text.endswith("…"), f"len={len(long_text)}")

        # 4) HTTP 400 → 返回错误文本，不抛异常
        FakeAsyncClient.reset()
        FakeAsyncClient.status = 400
        FakeAsyncClient.payload = {"error": {"message": "bad request"}}
        err = await tool.run(event=FakeEvent(), query="400 测试问题")
        check("400 返回错误文本", err.startswith("联网搜索失败：") and "400" in err, err)

        # 5) 超时 → 返回超时说明
        FakeAsyncClient.reset()
        FakeAsyncClient.raise_exc = httpx.ReadTimeout("timed out")
        err2 = await tool.run(event=FakeEvent(), query="超时测试问题")
        check("超时返回超时说明", err2.startswith("联网搜索失败：") and "超时" in err2, err2)

        # 6) 空 query
        err3 = await tool.run(event=FakeEvent(), query="   ")
        check("空 query 返回错误文本", err3.startswith("联网搜索失败："), err3)

        # 7) 空 content → 明确报错
        FakeAsyncClient.reset()
        FakeAsyncClient.payload = {"choices": [{"message": {"content": ""}}]}
        err4 = await tool.run(event=FakeEvent(), query="空内容测试问题")
        check("空内容返回错误文本", err4.startswith("联网搜索失败："), err4)

        # 8) 非 DeepSeek 渠道 → 自动回退到 api.deepseek.com 渠道
        other = FakeProvider(base="https://api.openai.com/v1", key="sk-x", pid="openai")
        ctx2 = FakeContext([other, provider], using=other)
        plugin2 = mod.DeepSeekWebSearchPlugin(ctx2, dict(BASE_CONFIG))
        FakeAsyncClient.reset()
        ok2 = await plugin2._tool.run(event=FakeEvent(), query="回退渠道测试")
        check("非 deepseek 当前渠道时回退", "上海今天多云" in ok2, ok2)

        # 9) 没有任何 DeepSeek 渠道 → 错误文本
        ctx3 = FakeContext([other], using=other)
        plugin3 = mod.DeepSeekWebSearchPlugin(ctx3, dict(BASE_CONFIG))
        err5 = await plugin3._tool.run(event=FakeEvent(), query="无渠道测试")
        check("无 DeepSeek 渠道时报错", err5.startswith("联网搜索失败："), err5)

        # 10) 已删除的配置键传进来也不影响行为（按常量默认值走）
        cfg = dict(BASE_CONFIG)
        cfg["tool_provider_id"] = "openai"  # 已废弃，应被忽略
        cfg["presearch_always"] = True      # 已废弃，应被忽略
        ctx4 = FakeContext([other, provider], using=other)
        plugin4 = mod.DeepSeekWebSearchPlugin(ctx4, cfg)
        FakeAsyncClient.reset()
        ok4 = await plugin4._tool.run(event=FakeEvent(), query="废弃配置键测试")
        check("废弃配置键被忽略，仍回退到 deepseek 渠道", "上海今天多云" in ok4, ok4)

        # 10.1) 配置 schema 只剩 5 项，8 个旧键已删
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        check("schema 只剩 5 项", list(schema) == SCHEMA_KEYS, str(list(schema)))
        check(
            "8 个旧配置项已从 schema 删除",
            all(k not in schema for k in REMOVED_KEYS),
            str([k for k in REMOVED_KEYS if k in schema]),
        )
        hot = {"今天", "今日", "现在", "刚刚", "什么时候", "哪天", "几号", "多少号",
               "today", "now", "latest"}
        schema_kw = schema["presearch_keywords"]["default"]
        check("schema 关键词无高频词", not (hot & set(schema_kw)), str(hot & set(schema_kw)))
        check(
            "schema 关键词与 main._DEFAULT_KEYWORDS 一致",
            schema_kw == mod._DEFAULT_KEYWORDS,
            f"schema={schema_kw} main={mod._DEFAULT_KEYWORDS}",
        )
        check(
            "被删配置项的行为常量等于原默认值",
            (
                mod._INJECT_WITH_CLIENT_TOOLS is False
                and mod._EXTRA_TOOLS == []
                and mod._TOOL_PROVIDER_ID == ""
                and mod._PRESEARCH_ALWAYS is False
                and mod._PRESEARCH_MODEL == "deepseek-chat"
                and mod._PRESEARCH_TIMEOUT == 20
                and mod._PRESEARCH_MAX_CHARS == 1200
                and mod._PRESEARCH_CACHE_SECONDS == 300
            ),
        )
        check(
            "schema 默认值与 main 常量对齐",
            (
                schema["enabled"]["default"] is True
                and schema["tool_enabled"]["default"] is True
                and schema["presearch_enabled"]["default"] is False
                and schema["debug"]["default"] is False
            ),
        )

        # 11) 重复注册同一 context → 不重复
        mod.DeepSeekWebSearchPlugin(ctx, dict(BASE_CONFIG))
        names = [t.name for t in ctx.provider_manager.llm_tools.func_list]
        check("重复注册不产生重名", names.count("deepseek_web_search") == 1, str(names))

        # 12) terminate 注销工具
        await plugin.terminate()
        names = [t.name for t in ctx.provider_manager.llm_tools.func_list]
        check("terminate 后工具已注销", "deepseek_web_search" not in names, str(names))

        # 13) tool_enabled=false 不注册
        ctx5 = FakeContext([provider], using=provider)
        cfg_off = dict(BASE_CONFIG)
        cfg_off["tool_enabled"] = False
        mod.DeepSeekWebSearchPlugin(ctx5, cfg_off)
        check("tool_enabled=false 不注册", ctx5.provider_manager.llm_tools.func_list == [])

        # 14) 回归：带客户端工具时注入仍跳过，且 400 回滚函数仍在
        payloads = {"model": "deepseek-chat", "messages": [], "tools": [{"type": "function", "function": {"name": "f"}}]}
        extra_body = {}
        mod._STATE["enabled"] = True
        mod._STATE["config"] = dict(BASE_CONFIG)
        info = mod._inject_server_tools(provider, payloads, extra_body)
        check("带客户端工具时注入跳过", info.get("added") == [], str(info))
        check("_rollback_injected 仍存在", callable(getattr(mod, "_rollback_injected", None)))
        check("_presearch_and_attach 仍存在", callable(getattr(mod, "_presearch_and_attach", None)))
        check("_http_status 仍存在", callable(getattr(mod, "_http_status", None)))
    finally:
        httpx.AsyncClient = real_async_client

    print("\n全部通过")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
