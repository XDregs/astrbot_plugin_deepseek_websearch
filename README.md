# astrbot_plugin_deepseek_websearch

给 AstrBot 的 DeepSeek 官方渠道补回**服务端联网搜索**，本质与Astrbot框架的网页搜索不同。

## 为什么会有这个插件

AstrBot 的 DeepSeek 渠道本身不带服务端联网搜索。想用只能手动往 `openai_source.py` 里加一行 `{"type": "deepseek_web_search"}`，可那个文件每次升级 AstrBot 都会被覆盖，改动就没了。这个插件把那一层改挂到运行时，只 monkey patch `ProviderOpenAIOfficial._open_chat_request`，不碰核心文件，升级不会丢。

搜索本身走 DeepSeek 服务端，**不额外计费**；只有正常对话的 token 消耗。

## 三条路

### A. 注入（默认开）

请求里带上 `deepseek_web_search`，由模型自己决定这轮要不要搜。

- 零额外延迟，过程不可见。
- 限制：DeepSeek 不允许服务端搜索工具和客户端 function 工具在**非思考模式**下共存，会返回 400。所以本轮只要挂了客户端工具，插件会自动跳过注入。

### B. 预检索（默认关，`presearch_enabled`）

当 A 被跳过、而这句话看起来又需要实时信息时（命中关键词），插件先单独发一次不带任何客户端工具的请求，拿到带来源的要点，再作为一条补充消息插到本轮对话末尾，然后照常请求。

- 代价：多一次往返，约 2~6 秒。
- 好处：挂着工具（比如各种 function call 插件）的场景也能联网。

### C. 本地 LLM 工具（默认开，`tool_enabled`）

插件注册一个属于自己的 FunctionTool，工具名 `deepseek_web_search`。模型觉得需要联网时手动调用它，插件内部单独发一次请求——**不带任何 AstrBot 客户端工具**，只带服务端 `{"type": "deepseek_web_search"}`——把带来源的要点作为工具返回值交回模型。

- 这是聊天里挂了大量客户端工具时唯一还能用的联网路子（此时 A 会被跳过）。
- 参数只有一个：`query`（必填）。
- 固定用 `deepseek-chat`、超时 20 秒、返回上限 1200 字、缓存 300 秒（写死在 `main.py` 常量里，不再暴露配置项）。
- 失败不抛异常，返回以「联网搜索失败：」开头的可读文本。
- 渠道选择：先用当前会话渠道，不是 DeepSeek 官方渠道时再退到第一个 `api.deepseek.com` 渠道。

## 注意事项（重要）

**只对 DeepSeek 官方 API 生效。** 插件是靠判断渠道的 `base_url` 里有没有 `api.deepseek.com` 来决定要不要动手的，所以只有 AstrBot 里的「DeepSeek」官方渠道会被接上。OpenAI、硅基流动、各类中转站就算也提供 `deepseek-chat` 模型，本插件也一律不碰——`deepseek_web_search` 是 DeepSeek 自家的服务端工具，别家不认，硬发过去只会 400。

- 需要真实的 DeepSeek API Key，模型是 `deepseek-chat` / `deepseek-reasoner` 这一类。
- 搜索由 DeepSeek 服务端完成，不额外收费，消耗的只是正常的对话 token。
- 预检索是单独的一次请求，会另算一次 token。

## 安装

把整个文件夹放进 `data/plugins/`，重启 AstrBot。

需要 AstrBot `>= 4.0.0`，且渠道是 `api.deepseek.com`。其他渠道不会被动到。

## 配置

配置页只有 5 项：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 总开关，关掉后插件完全空转 |
| `tool_enabled` | `true` | 是否注册 LLM 工具 `deepseek_web_search` |
| `presearch_enabled` | `false` | 预检索开关 |
| `presearch_keywords` | 见配置页 | 触发预检索的关键词，命中任意一个才检索（别放「今天／现在／最新」这种高频词） |
| `debug` | `false` | 在日志里打印注入／跳过／预检索的细节 |

原先还有 8 项配置（`inject_with_client_tools`、`extra_tools`、`tool_provider_id`、`presearch_always`、`presearch_model`、`presearch_timeout`、`presearch_max_chars`、`presearch_cache_seconds`），v1.2.1 起从配置页移除，行为按原默认值写死在 `main.py` 顶部常量里：`False`、`[]`、`""`、`False`、`deepseek-chat`、`20`、`1200`、`300`。要改这些值只能改代码。

## 已知问题

- 强开 thinking 共存（原 `inject_with_client_tools`）能跑通，但模型往往并不去联网，所以 v1.2.1 起直接写死为关。
- 预检索拿到的是模型转述过的要点而不是原始网页列表，出现偏差请把 `debug` 打开看日志。

## License

MIT
