# astrbot_plugin_deepseek_websearch

给 AstrBot 的 DeepSeek 官方渠道补回**服务端联网搜索**。

## 为什么会有这个插件

AstrBot 的 DeepSeek 渠道本身不带服务端联网搜索。想用只能手动往 `openai_source.py` 里加一行 `{"type": "deepseek_web_search"}`，可那个文件每次升级 AstrBot 都会被覆盖，改动就没了。这个插件把那一层改挂到运行时，只 monkey patch `ProviderOpenAIOfficial._open_chat_request`，不碰核心文件，升级不会丢。

搜索本身走 DeepSeek 服务端，**不额外计费**；只有正常对话的 token 消耗。

## 两条路

### A. 注入（默认开）

请求里带上 `deepseek_web_search`，由模型自己决定这轮要不要搜。

- 零额外延迟，过程不可见。
- 限制：DeepSeek 不允许服务端搜索工具和客户端 function 工具在**非思考模式**下共存，会返回 400。所以本轮只要挂了客户端工具，插件会自动跳过注入。

### B. 预检索（默认关，`presearch_enabled`）

当 A 被跳过、而这句话看起来又需要实时信息时（命中关键词），插件先单独发一次不带任何客户端工具的请求，拿到带来源的要点，再作为一条补充消息插到本轮对话末尾，然后照常请求。

- 代价：多一次往返，约 2~6 秒。
- 好处：挂着工具（比如各种 function call 插件）的场景也能联网。

## 注意事项（重要）

**只对 DeepSeek 官方 API 生效。** 插件是靠判断渠道的 `base_url` 里有没有 `api.deepseek.com` 来决定要不要动手的，所以只有 AstrBot 里的「DeepSeek」官方渠道会被接上。OpenAI、硅基流动、各类中转站就算也提供 `deepseek-chat` 模型，本插件也一律不碰——`deepseek_web_search` 是 DeepSeek 自家的服务端工具，别家不认，硬发过去只会 400。

- 需要真实的 DeepSeek API Key，模型是 `deepseek-chat` / `deepseek-reasoner` 这一类。
- 搜索由 DeepSeek 服务端完成，不额外收费，消耗的只是正常的对话 token。
- 预检索是单独的一次请求，会另算一次 token。

## 安装

把整个文件夹放进 `data/plugins/`，重启 AstrBot。

需要 AstrBot `>= 4.0.0`，且渠道是 `api.deepseek.com`。其他渠道不会被动到。

## 配置

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 总开关，关掉后插件完全空转 |
| `inject_with_client_tools` | `false` | 挂了客户端工具时是否仍强行注入。会顺带开 thinking，实测模型多半还是只调客户端工具，不建议开 |
| `extra_tools` | `[]` | 额外注入的服务端工具类型名，一般留空 |
| `presearch_enabled` | `false` | 预检索开关 |
| `presearch_always` | `false` | 预检索是否在没挂客户端工具的轮次也执行 |
| `presearch_keywords` | 见配置页 | 触发预检索的关键词，命中任意一个才检索 |
| `presearch_model` | `deepseek-chat` | 预检索用的模型 |
| `presearch_timeout` | `20` | 预检索超时秒数，超时就跳过，不影响正常回答 |
| `presearch_max_chars` | `1200` | 附加资料的字符上限 |
| `presearch_cache_seconds` | `300` | 同一问题多久内不重复检索，0 为不缓存 |
| `debug` | `false` | 在日志里打印注入／跳过／预检索的细节 |

## 已知问题

- 强开 thinking 共存能跑通，但模型往往并不去联网，所以默认关。
- 预检索拿到的是模型转述过的要点而不是原始网页列表，出现偏差请把 `debug` 打开看日志。

## License

MIT
