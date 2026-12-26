# 第一阶段 Capability 与 PluginContext

状态：草案。

本文定义新版插件第一阶段可申请的 capability，以及 `PluginContext`（下文简称 `ctx`）公开的接口边界。

## 市场使用情况

统计使用 2026-05-30 抓取的插件市场数据。

本次复核跳过了插件仓库中的测试目录，解析到 1180 个插件、8503 个 Python 文件。统计按插件去重，数字用于判断覆盖面，不作为 API 兼容承诺。

| 旧接口或行为 | 使用插件数 |
| --- | ---: |
| 插件数据目录 | 330 |
| 主动发送消息 | 256 |
| 平台原生 action | 168 |
| 读取 AstrBot 全局配置 | 159 |
| 直接调用 Provider `text_chat` | 158 |
| 获取当前 Provider | 140 |
| 按 ID 获取 Provider | 100 |
| `llm_generate` | 73 |
| HTML 渲染 | 66 |
| 插件 KV | 50 |
| 注册 LLM Tool | 165 |
| session waiter | 50 |
| conversation manager | 71 |
| persona manager | 32 |
| 注册 Web API | 20 |
| cron manager | 8 |
| 获取插件列表或元数据 | 28 |

事件和 Pipeline 扩展同样是主要用法：

| 注册方式 | 使用插件数 |
| --- | ---: |
| `command` | 763 |
| `event_message_type` | 339 |
| `permission_type` | 185 |
| `llm_tool` | 165 |
| `on_llm_request` | 133 |
| `on_decorating_result` | 95 |
| `on_llm_response` | 89 |
| `regex` | 74 |
| `session_waiter` | 50 |
| `after_message_sent` | 43 |

## Capability 规则

Capability 是用户授权和 Host 鉴权的单位，不与 Python 方法一一对应。

- `metadata.yaml` 声明插件必需和可选的 capability。
- 用户授权结果是插件声明与用户选择的交集。
- Host 在 handler 注册和每次 RPC 调用时检查授权。
- SDK 中的本地检查只用于提前报错，不能代替 Host 鉴权。
- capability 可以带 scope。scope 用于限制消息来源、Web 路由等资源。
- metadata schema 见 [metadata-v2.md](./metadata-v2.md)；本文只固定 capability ID 和语义。

隔离运行时，连接由 Host 绑定插件身份。Host 不信任 RPC 请求中由插件自行填写的插件 ID。

非隔离运行时，Host 仍检查正常的 SDK 调用，但 capability 不能构成安全边界。

## 默认可用接口

以下接口默认可用，无需在 `metadata.yaml` 中显式声明。

| 接口 | 语义 |
| --- | --- |
| `ctx.plugin` | 当前插件的 ID、名称、版本和运行模式 |
| `ctx.astrbot_version` | Host 报告的 AstrBot 版本，未提供时为 `None` |
| `ctx.config` | 当前插件自己的类型化配置 |
| `ctx.logger` | 带插件身份的日志 |
| `ctx.capabilities` | 当前插件最近一次同步的 capability 授权 |
| `await ctx.get_locale(umo=None)` | 查询会话的回复语言，后台省略 UMO 时使用默认配置 |
| `ctx.data_dir`、`ctx.storage.data_dir` | 同一个 `Path`。本地插件由 Core 按安装目录分配，外部 Runner 自行管理 |
| `ctx.storage.get/set/delete/has/clear` | 读写、检查和清空当前插件的 KV 数据 |
| `ctx.storage.keys/iter_items/count` | 列出当前插件的键名、按键名升序遍历键值对和查询条目数量 |
| `ctx.assets.upload/download/temporary/release` | 在 Runner 与 Host 之间传输附件，指定保存时间或主动释放 |
| `lifecycle.*` | 当前插件的加载、配置更新和卸载 |
| `on.command` | 处理用户明确调用的插件命令 |
| `event.plain_result`、`event.image_result`、`event.chain_result` | 为当前消息事件构造回复 Result |
| `yield` | 把控制权交给后续 Pipeline |

存储和主动上传的附件按插件隔离，受大小限制和配额约束。入站附件由 Host 按事件共享。插件数据目录是 Runner 本地路径，Host 不能直接使用该路径。SDK 在序列化消息时把本地图片、文件、音频和视频转换为 `AssetRef`。

通过 `return` 或 `yield` 提交 `MessageResult` 或 `MessageLike` 由 Core 流水线处理，无需 `message.send`。

## 第一阶段 Capability

### 消息

| Capability | 允许的行为 |
| --- | --- |
| `message.send` | 通过 `await event.reply(...)` 即时回复当前事件，或通过 `ctx.messages.send` 向指定 UMO 主动发送消息 |
| `message.receive` | 注册 `on.message` handler，接收未明确调用插件的普通平台消息 |
| `message.wait` | 认领一个会话的后续消息并拦截管线；多轮问答/向导的线性等待 |
| `message.observe` | 只读观察消息发送 Pipeline，例如发送完成事件 |
| `message.modify` | 在发送前读取、修改或阻止消息结果 |

`message.receive` 覆盖通用消息 handler、正则匹配和消息类型匹配。Host 必须先执行可序列化的 handler filter，再把匹配的事件发送给 Runner。Filter 会收窄插件实际收到的事件，但不能代替 capability 授权。

用户明确调用的 command 不需要 `message.receive`。需要持续处理某个 UMO 的插件应保存自己的会话状态，并使用受 `message.receive` 约束的 `on.message` handler。

### 模型与 Agent

| Capability | 允许的行为 |
| --- | --- |
| `decision.ask` | 调用 Core 配置的判断模型，批量获取结构化结果 |
| `agent.run` | 调用已配置的会话 Agent，读取并控制自己提交的 turn |
| `llm.generate` | 调用聊天模型、流式生成，并读取可用聊天 Provider 的公开元数据 |
| `llm.agent` | 启动可执行 Tool 的多步 Agent loop |
| `llm.embed` | 调用 Embedding Provider |
| `llm.rerank` | 调用重排模型并返回原文档索引和相关度 |
| `speech.transcribe` | 调用 STT Provider |
| `speech.synthesize` | 调用 TTS Provider |
| `llm.tool.register` | 向 AstrBot Agent 注册当前插件提供的 Tool |
| `skill.provide` | 允许 Host 读取插件随附的 [Skill 目录](./protocol-v1.md#插件资源)，供 Agent 使用 |
| `llm.observe` | 只读观察模型请求、流式输出、完整响应、Agent 和 Tool 调用 |
| `llm.modify` | 修改模型请求、模型响应或工具返回结果 |

`llm.generate` 返回 SDK DTO。`ctx.llm.generate()` 用 `chat_provider_id` 指定聊天 Provider。

调用 `ctx.llm.run_agent` 必须同时拥有 `llm.generate` 和 `llm.agent`。Agent 调用插件 Tool 时，Tool handler 仍受当前插件授权约束。

注册 hook 需要对应域的 `.observe`。应用 hook 的修改或 Decision 需要对应域的 `.modify`；`.modify` 隐含对应域的 `.observe`。

可写 hook 使用 Runner 本地 DTO，SDK 把记录到的写操作转换为类型化修改请求，由 Host 校验授权后应用。`hooks.llm_chunk()` 的 `ChatChunk` 和 `hooks.before_tool_call()` 的 `ToolCall` 始终只读，即使插件拥有 `llm.modify` 也无法改写流式输出或待执行的工具参数。

### AstrBot 数据

| Capability | 允许的行为 |
| --- | --- |
| `session.locale` | 默认授予。查询当前会话或默认配置的 bot 回复语言 |
| `conversation.read` | 读取指定 UMO 的对话和消息上下文 |
| `conversation.write` | 创建、切换、更新和删除对话，追加消息和插件事件，从已保存的位置创建分支 |
| `persona.read` | 读取 Persona 列表、指定 Persona 和 UMO 当前生效的 Persona |

`conversation.write` 不隐含 `conversation.read`。需要读后写的插件必须同时声明两项。

第一阶段不提供 Persona 写入。

### Host 扩展

| Capability | 允许的行为 |
| --- | --- |
| `render.image` | 使用 Host 的 HTML 或文本转图片服务 |
| `web.route` | 在当前插件的路由命名空间下注册 HTTP handler |
| `plugin.inspect` | 读取已安装插件的公开元数据 |
| `plugin.reload` | 仅重载 Host 明确授权的目标插件，默认拒绝 |
| `service.provide` | 启动期间发布本插件的异步服务 |
| `service.call` | 查询、获取、订阅并调用已发布服务 |

`web.route` 只能注册到 Host 分配的插件前缀，不能覆盖 AstrBot 或其他插件的路由。

`plugin.inspect` 只返回 `PluginInfo`，不返回插件实例、模块、配置或运行时对象。

`plugin.reload` 建议放在 `metadata.yaml` 的 `capabilities.optional` 中（`- id: plugin.reload`）。
外部 Runner 还需在 Host 的连接配置中授予该权限。两种 Runner 都需要管理员在
`data/config/sdk_bridge_grants.json` 指定调用者的完整 ID、安装目录名（外部连接用安装名）和目标 ID：

```json
{
  "acme/maintenance": {
    "installation": "astrbot_plugin_maintenance",
    "plugin.reload": ["acme/search"]
  }
}
```

重新加载调用方后生效。`ok, error = await ctx.plugins.reload("acme/search")` 只会定位一个已启动的非内置插件。
不支持通配符、自重载、首次安装或全量重载。越权调用抛出 `CapabilityDenied`；版本或依赖不满足时返回 `(False, error)`。
这是 Bridge 的接口授权；本机子进程仍受操作系统文件权限约束。

## PluginContext

Runner 为每个插件创建 [`PluginContext`](../src/astrbot_plugin/context.py) 并注入服务。在 `Star[ConfigT]` 子类中，`self.context` 的类型是 `PluginContext[ConfigT]`。`self.config` 和 `self.logger` 分别指向 `self.context.config` 和 `self.context.logger`。下文的 `ctx` 指 `self.context`。

这些服务的公开接口是 Python 的 `Protocol`。在编辑器里可以从 `ctx.llm.generate` 等方法跳转到[服务协议定义](../src/astrbot_plugin/services/contracts.py)，查看参数、返回类型和重载。需要给辅助函数标注类型时，从 `astrbot_plugin.services.contracts` 导入对应的协议。

| 属性 | 服务协议 | 常用操作 |
| --- | --- | --- |
| `ctx.storage` | `PluginStorage` | 读写插件 KV，按键遍历数据 |
| `ctx.assets` | `AssetService` | 上传、下载、临时使用和释放附件 |
| `ctx.messages` | `MessageService` | 向指定会话发送消息 |
| `ctx.sessions` | `SessionService` | 等待同一会话的后续消息 |
| `ctx.llm` | `LLMService` | 查询模型、生成回复、流式输出和语音处理 |
| `ctx.tools` | `ToolService` | 动态注册和注销工具 |
| `ctx.agent` | `AgentService` | 向会话 Agent 提交一轮输入 |
| `ctx.decision` | `DecisionService` | 提交选择、判断和评分问题 |
| `ctx.conversations` | `ConversationService` | 读取和管理对话与历史 |
| `ctx.personas` | `PersonaService` | 读取人格和查询会话当前使用的人格 |
| `ctx.t2i` | `RenderService` | 把 HTML 或文本渲染为图片 |
| `ctx.web` | `WebService` | 注册 HTTP 路由 |
| `ctx.plugins` | `PluginRegistryService` | 查询插件信息，重载获授权的插件 |
| `ctx.service` | `PluginServiceRegistry` | 发布和调用插件之间的异步服务 |

这些属性始终存在。对于可选权限，可以先用 `ctx.capabilities.has("llm.generate")` 判断是否提供相应功能。`ctx.capabilities.get("llm.generate")` 返回含 `id` 和 `scope` 的授权记录，缺少授权时默认返回 `None`。授权变更后，Host 会更新只读快照。Host 在注册和调用时检查权限，未授权的服务调用会抛出 `CapabilityDenied`。

### 在本地测试服务调用

如果函数只负责发送消息，就把 `ctx.messages` 传给它。测试时可以传入实现了相同接口的对象，无需继承 SDK 的类，也无需启动 Host。类型检查器会核对方法名、参数和返回类型。

```python
from astrbot_plugin import UMO
from astrbot_plugin.messages import MessageLike
from astrbot_plugin.services import SendReceipt
from astrbot_plugin.services.contracts import MessageService


async def notify(messages: MessageService, target: UMO) -> str:
    receipt = await messages.send(target, "处理完成")
    return receipt.message_id


class FakeMessages:
    def __init__(self) -> None:
        self.sent: list[tuple[UMO, MessageLike]] = []

    async def send(self, umo: UMO, content: MessageLike) -> SendReceipt:
        self.sent.append((umo, content))
        return SendReceipt(message_id="local-1")
```

在插件里调用 `await notify(ctx.messages, event.umo)`。在异步测试中使用同一个函数。

```python
from astrbot_plugin.events import MessageType


async def test_notify() -> None:
    target = UMO("demo", MessageType.PRIVATE, "42")
    messages = FakeMessages()
    assert await notify(messages, target) == "local-1"
    assert messages.sent == [(target, "处理完成")]
```

### Storage 与资产

`ctx.storage` 的 `get`、`set`、`delete`、`has`、`clear`、`keys` 和 `count` 都需要 `await`。`iter_items()` 返回异步迭代器，按键名升序分批读取。只处理部分数据时可以提前结束循环。

```python
from astrbot_plugin.services.contracts import PluginStorage


async def first_key(storage: PluginStorage) -> str | None:
    async for key, _ in storage.iter_items():
        return key
    return None
```

`await ctx.assets.upload(source)` 接受本地 `Path` 或 `bytes`，返回 `AssetRef`。`await ctx.assets.download(ref)` 返回 Runner 上的文件路径，使用完毕后由调用方删除本地副本。

`AssetRef` 可以通过 stdio 或 WebSocket 传输。SDK 在序列化 Result 或主动消息时自动上传本地文件和 bytes，协议中只传 `AssetRef`，不传 Runner 本地路径。

`upload()` 默认持久保存，需提前释放时调用 `await ctx.assets.release(ref)`。指定 `lifetime="event"` 仅用于当前事件，`"temporary"` 保存一小时，正值 `datetime.timedelta` 可指定其他时长。

只在发送时使用的附件可以用 `async with assets.temporary(...)` 管理。示例在作用域内等待发送完成，退出时 SDK 会主动释放引用。异常退出时，临时引用最多保留一小时。详见[资产生命周期](./plugin-api-v1.md#资产生命周期)。

```python
from astrbot_plugin import UMO
from astrbot_plugin.message_components import File
from astrbot_plugin.services.contracts import AssetService, MessageService


async def send_report(
    assets: AssetService, messages: MessageService, target: UMO, report: bytes
) -> None:
    async with assets.temporary(report, filename="report.txt") as asset:
        await messages.send(target, File(asset, filename="report.txt"))
```

### 消息

`receipt = await ctx.messages.send(umo, content)` 向指定会话主动发送消息，返回的 `SendReceipt` 包含 `message_id`。目标 [`UMO`](./plugin-api-v1.md#umo) 包含平台实例 ID、消息类型和会话 ID。Host 会校验目标、`message.send` 权限和授权范围。

回复[当前消息事件](./plugin-api-v1.md#回复消息)时，可以用 `return event.plain_result("收到")` 将结果交给流水线。需要立即发送时使用 `await event.reply("收到")`，这要求有 `message.send` 权限和有效的当前事件引用。只有提交给流水线的结果可以用 `Propagation.STOP` 停止传播。

`event.platform.id` 标识平台适配器实例，`event.platform.type` 表示适配器类型。平台客户端和原生操作留在 Host 端。注册 `on.message` 时请使用[可序列化的消息过滤条件](./plugin-api-v1.md#message-handler)，Host 无法执行插件进程中的 Python 过滤函数。

多轮问答使用 `ctx.sessions.wait()`，需要 `message.wait` 权限。下面的 `ask()` 会先主动发送问题，再等待回答，因此还需要 `message.send` 权限。若只需等待下一条消息，可用 `await session.next()`。

```python
from astrbot_plugin import MessageEvent, SenderSessionFilter
from astrbot_plugin.services.contracts import SessionService


async def ask_name(sessions: SessionService, event: MessageEvent) -> str:
    async with sessions.wait(event, filter=SenderSessionFilter()) as session:
        reply = await session.ask("怎么称呼你？", timeout=30)
        return reply.get_message_str()
```

Host 可以直接匹配两种内置过滤器。`DefaultSessionFilter` 按 UMO 匹配，`SenderSessionFilter` 还要求发送者与发起等待时相同。自定义 `SessionFilter` 和内置过滤器的子类仍由 Runner 计算会话键。

Host 向等待方成功投递消息后才停止传播。若等待已结束，迟到的消息继续走正常流水线。`next()` 逐轮重置 Host 侧计时，超时抛出 `TimeoutError`。退出 `async with` 即释放会话认领。

### LLM

`ctx.llm.generate()` 和 `ctx.llm.stream()` 的 `input` 都接受字符串、单个 `Message`，或混合这两类值的元组。前者需要 `await`，后者直接返回异步生成器。提前结束流式读取时，用 `aclosing` 及时关闭生成器。

```python
from contextlib import aclosing

from astrbot_plugin.services.contracts import LLMService


async def answer(llm: LLMService, question: str) -> str:
    response = await llm.generate(question)
    return response.content


async def first_text(llm: LLMService, question: str) -> str:
    async with aclosing(llm.stream(question, batching="light")) as stream:
        async for chunk in stream:
            if chunk.delta:
                return chunk.delta
    return ""
```

`messages` 是本次调用的历史上下文，使用 `astrbot_plugin.conversations.Message` 元组。
SDK 将 `input` 追加在历史之后。非空字符串输入会转换成一条用户消息。
`generate()` 使用 `chat_provider_id` 指定 Provider，`stream()` 使用 `provider_id`。
省略 Provider ID 时，Host 根据可选的 `umo` 选择当前聊天 Provider。
`await ctx.llm.generate("今天的天气如何？", tools=("get_weather",))` 将本插件已注册且启用的工具提供给模型。
`ChatResponse.tool_calls` 中每项含调用 ID、工具名、参数及可选的 Provider 附加数据。
插件可以自行执行工具，再通过后续请求的 `messages` 传入助手的工具调用和对应结果。

`ctx.llm.stream()` 按顺序返回 `ChatChunk`。Host 立即转发首段，后续按 [`batching` 档位](./plugin-api-v1.md#观察模型流式输出)合并相邻的正文或推理增量。例如，`ctx.llm.stream("你好", batching="heavy")` 可减少传输次数。请分别累加 `delta` 和 `reasoning_delta`，不要依赖分片边界。

`await ctx.llm.current_provider(ProviderKind.CHAT)` 返回当前聊天模型的 `ProviderInfo`，未选中实例时返回 `None`。`await ctx.llm.list_providers(ProviderKind.CHAT)` 返回 `list[ProviderInfo]`。两项操作都需要 `llm.generate` 权限，`ProviderKind` 从 `astrbot_plugin.llm` 导入。
Host 从本地配置、模型元数据缓存和 Embedding Provider 的 `get_dim()` 读取以下信息。
查询不会调用模型，也不会传递密钥、请求头或完整配置。

| 字段 | 含义 |
| --- | --- |
| `id`、`kind`、`model`、`provider_type` | 实例 ID、能力类型、实例使用的模型名和适配器类型 |
| `modalities: tuple[str, ...]` | 聊天模型声明的能力，如 `image` 和 `tool_use`。空元组表示未声明，不能据此判定不支持 |
| `dimension: int \| None` | Embedding 输出向量维度。未知或不适用时为 `None` |
| `max_context_tokens: int \| None` | 聊天模型显式配置的上下文上限，未设置时读取本地模型缓存 |
| `max_output_tokens: int \| None` | 本地模型缓存记录的输出上限。两个上限均可能为 `None`，不代表本次请求的预算 |

`current_provider` 查询会话配置选中的实例。在 `hooks.llm_request` 内读取 `request.provider_id` 可以知道这一轮实际选中的实例，
包括显式模型提供商选择和图片请求改道。

`llm.observe` 允许读取当前输入、按需获取系统提示词和历史消息。下载其中的媒体文件还需 `assets.transfer`。
`llm.modify` 允许调用 [LLMRequest 的修改方法](./plugin-api-v1.md#读取和修改-llm-请求) 切换提供商和模型、替换用户提示词、追加用户内容和历史消息，以及设置或移除本插件的[系统指令段](./plugin-api-v1.md#声明系统指令段)。插件不能覆盖完整系统提示词、其他插件的指令段或已有历史。

不提供 `get_using_provider()` 或 `get_provider_by_id()` 形式的 Provider 代理。SDK 接口直接表达操作。

#### 其他模型调用

| 调用示例 | 返回值 | 所需权限 |
| --- | --- | --- |
| `await ctx.llm.embed(("春天", "夏天"))` | `EmbeddingResponse`，按输入顺序返回向量 | `llm.embed` |
| `await ctx.llm.rerank("天气", ["晴天", "新闻"], top_n=1)` | `list[RerankResult]`，含原文档索引和相关度 | `llm.rerank` |
| `await ctx.llm.transcribe(audio)` | `Transcript`，输入为 `AssetRef` 或公网 URL | `speech.transcribe` |
| `await ctx.llm.synthesize("你好")` | 音频的 `AssetRef` | `speech.synthesize` |
| `await ctx.llm.run_agent(AgentRequest(input="你好"))` | `AgentResponse`，可读取 `text` | `llm.agent` 与 `llm.generate` |

`AgentRequest` 和模型调用的结果类型见 [`astrbot_plugin.llm`](../src/astrbot_plugin/llm.py)。

### 会话 Agent 与判断模型

`ctx.agent.run_turn()` 使用当前会话配置的 Agent，需要 `agent.run`。方法返回 `AgentRun` 句柄，可以异步迭代 `run.events()`、等待 `run.result()` 或调用 `await run.cancel()`。默认由 Core 投递回复。插件需要自行处理输出时可关闭自动投递。

```python
from astrbot_plugin import MessageEvent
from astrbot_plugin.agents import PlainInput, TurnResult
from astrbot_plugin.services.contracts import AgentService


async def summarize(agent: AgentService, event: MessageEvent) -> TurnResult:
    run = await agent.run_turn(
        input_message=[PlainInput("请概括这段对话")],
        source_event=event,
        send_to_user=False,
    )
    return await run.result()
```

`ctx.decision` 需要 `decision.ask`。单个判断题可用 `await ctx.decision.yes_no("用户是否在提问？", state=text)` 获取布尔值。选择题用 `choose()`，批量问题用 `ask()`。详见[判断模型、会话 Agent 与交互](./plugin-api-v1.md#判断模型会话-agent-与交互)。

### Conversation

`ctx.conversations` 沿用 AstrBot Core 的插件接口。消息处理器可用
`str(event.umo)` 取得 Core 格式的字符串 UMO。下表中的方法均需 `await`。

| 方法 | 返回值 |
|---|---|
| `get_curr_conversation_id(unified_msg_origin)` | 当前对话 ID 或 `None` |
| `get_conversation(unified_msg_origin, conversation_id, create_if_not_exists=False)` | `Conversation` 或 `None` |
| `get_conversations(unified_msg_origin=None, platform_id=None)` | `list[Conversation]` |
| `new_conversation(unified_msg_origin, platform_id=None, content=None, title=None, persona_id=None)` | 选中新对话，返回 ID |
| `switch_conversation(unified_msg_origin, conversation_id)` | `None` |
| `update_conversation(unified_msg_origin, conversation_id=None, history=None, title=None, persona_id=None, token_usage=None, *, expected_revision=None)` | `None` |
| `delete_conversation(unified_msg_origin, conversation_id=None)` | `None` |
| `add_message_pair(cid, user_message, assistant_message)` | `None` |
| `append_message(content, *, cid, message_id=None)` | 消息 ID |
| `append_plugin_event(event_type, data, *, cid, event_id=None)` | 事件 ID |
| `fork_conversation(unified_msg_origin, source_event_id)` | 新对话 ID |

`Conversation` 通过 `cid` 返回 ID，通过 `history` 返回 JSON 字符串，
时间戳为整数秒。写入历史时使用 Core 格式的消息字典。图片和音频使用
HTTP(S) URL、对应媒体类型的 data URL 或已上传的 `AssetRef`。

SDK 的 `get_conversations()` 在消息处理器里默认查询当前会话。后台调用
时需显式传入 UMO。指定 `create_if_not_exists=True` 且实际创建对话时，
插件还须声明 `conversation.write`。在处理器里按 `cid` 追加时，Host
会核对对话属于当前会话。插件事件由 Host 按插件划分命名空间。

### Persona

`ctx.personas` 需要 `persona.read` 权限。用 `await ctx.personas.get_all_personas()` 列出已保存的人格，或用 `await ctx.personas.get_persona(persona_id)` 按 ID 查询。要获取当前会话生效的人格，请传入消息事件的会话地址和平台类型。

```python
from astrbot_plugin import MessageEvent
from astrbot_plugin.services.contracts import PersonaService


async def persona_name(personas: PersonaService, event: MessageEvent) -> str | None:
    _, selected, _ = await personas.resolve_selected_persona(
        umo=event.umo, platform_name=event.platform.type
    )
    return selected["name"] if selected is not None else None
```

`Persona` 和 `Personality` 位于 `astrbot_plugin.personas`。前两个方法返回已保存的
人格快照，可用 `persona.system_prompt` 读取提示词。按 ID 查询不存在的人格会抛出
`ValueError`。对于 `tools` 和 `skills`，`None` 表示全部可用，`[]` 表示全部禁用。

`resolve_selected_persona` 使用 Core 的会话配置选择人格。在处理器中查询当前
UMO 时，它会使用本条消息的配置快照。返回值依次为人格 ID、人格字典和是否使用
WebChat 专用默认提示词。字典只包含公开字段，可能为 `None`。

### HTML 和文本转图片

使用 `await ctx.t2i.html(template, data)` 渲染 HTML 模板，或用
`await ctx.t2i.text(text)` 渲染文本。两者都返回 `AssetRef`，所需 capability 为
`render.image`。

用 `options=` 传入 [`RenderOptions` 或 `TextRenderOptions`](../src/astrbot_plugin/render.py) 自定义渲染参数。

### Web 路由

使用 `ctx.web.route(path, methods=("GET",), description="")` 装饰处理函数，需要 `web.route` 权限。Runner 会在握手时上报已注册的路由。处理函数接收 SDK 的 `WebRequest`，路径中的 `<name>` 会作为同名关键字参数传入。

```python
from astrbot_plugin.services.contracts import WebService
from astrbot_plugin.web import WebRequest, WebResponse


def register_routes(web: WebService) -> None:
    @web.route("/items/<item_id>")
    async def get_item(request: WebRequest, item_id: str) -> WebResponse:
        page = request.query.get("page", 1, type=int)
        return WebResponse.json({"id": item_id, "page": page})
```

在插件初始化时调用 `register_routes(ctx.web)`。完整的路由注册、请求体和流式响应示例见 [Web 路由测试](../tests/test_web.py)。

### Tool

动态注册工具需要 `llm.tool.register` 权限。传入带类型标注的异步处理函数，SDK 会提取工具名、描述和参数定义。也可以传入 `Tool` 实例，或同时提供 `ToolDefinition` 和异步处理函数。

```python
from astrbot_plugin.services.contracts import ToolService
from astrbot_plugin.tools import ToolRef


async def greet(name: str) -> str:
    """向指定用户问好。"""
    return f"你好，{name}！"


async def register_greeting(tools: ToolService) -> ToolRef:
    return await tools.register(greet)
```

用 `ref = await register_greeting(ctx.tools)` 保存工具引用。不再需要该工具时，用 `await ctx.tools.unregister(ref)` 注销。插件只能管理自己注册的工具。

### 插件元数据和跨插件服务

使用 `plugin.inspect` 权限可以通过 `await ctx.plugins.list()` 列出插件，或通过 `await ctx.plugins.get(plugin_id)` 查询单个插件。后者返回 `PluginInfo` 或 `None`。重载需要单独的 [`plugin.reload` 授权](#host-扩展)。

`ctx.service` 用于[跨插件服务](./plugin-api-v1.md#插件服务)。启动期间调用 `ctx.service.provide((Contract, implementation))` 发布服务，或调用 `ctx.service.attach(component)` 订阅服务变化。使用方可通过 `await ctx.service.probe(plugin_id, service_id)` 查询可用性，再用 `await ctx.service.require(plugin_id, service_id)` 获取服务句柄。

## Handler Namespace

新版 SDK 把插件交互分为四类：

| Namespace | 职责 |
| --- | --- |
| `on.*` | 声明什么外部输入会调用插件 |
| `hooks.*` | 挂入 AstrBot 内部 Pipeline |
| `lifecycle.*` | 处理当前插件自身的生命周期 |
| `ctx.*` | 主动调用 Host 服务 |

每种 lifecycle 一个插件只能注册一个 handler。它们只处理当前插件，不需要 capability。

`on.command` 和 `on.message` 是不同授权语义。command 由用户明确调用，默认可用；`on.message` 观察普通平台消息，需要 `message.receive`。

正则表达式是 message filter，不是独立事件类型。新版接口使用 `on.message(regex=...)`。

`hooks.*` 使用独立的 SDK namespace，但不创建同名 capability。hook 是接入机制，实际权限由它观察或修改的 Pipeline 资源决定。

## Handler 注册与 Capability

不是所有能力都通过 `ctx` 调用。Runner 在注册 handler 时也要检查 capability。

| Handler | Capability |
| --- | --- |
| `on.command` | 默认可用 |
| `on.message`、regex、消息类型 handler | `message.receive` |
| `on.tool` | `llm.tool.register` |
| `hooks.llm_request/llm_response/after_tool_call` | 注册需 `llm.observe`，修改需 `llm.modify` |
| `hooks.llm_chunk/before_tool_call` | `llm.observe`（只读） |
| `hooks.agent_start/agent_end/waiting_llm_request/plugin_error` | `llm.observe` |
| `hooks.before_message_send` | `message.observe`；修改需 `message.modify` |
| `hooks.after_message_send` | `message.observe` |
| `hooks.plugin_loaded/plugin_unloaded` | `plugin.inspect` |
| Web route | `web.route` |
| `lifecycle.startup/config_changed/shutdown` | 默认可用 |

`permission_type`、平台类型和消息类型等声明是 handler filter，用于继续收窄触发范围，不是独立 capability。

## 旧接口到新接口

| 旧接口 | 新接口 |
| --- | --- |
| `context.send_message` | `ctx.messages.send` |
| `event.unified_msg_origin`、`event.session` | `event.umo` |
| `await event.send(...)` | `await event.reply(...)` |
| `session_waiter` | SDK 使用 `ctx.sessions.wait()` |
| `filter.regex`、`filter.event_message_type` | `on.message` 的可序列化 filter |
| LLM、Agent、Tool 和消息 Pipeline hook | `hooks.*` |
| `get_using_provider`、`get_provider_by_id` | `ctx.llm.current_provider`、`ctx.llm.list_providers` |
| `provider.text_chat`、`context.llm_generate` | `ctx.llm.generate` |
| `context.tool_loop_agent` | `ctx.llm.run_agent` |
| `conversation_manager` | `ctx.conversations` |
| `persona_manager` | `ctx.personas` |
| `event.bot.api.call_action` | 无对应 SDK 接口 |
| `html_render`、`text_to_image` | `ctx.t2i.html`、`ctx.t2i.text` |
| `put_kv_data`、`get_kv_data`、`delete_kv_data` | `ctx.storage.set/get/delete` |
| `StarTools.get_data_dir` | `ctx.storage.data_dir` |
| `register_web_api` | `@ctx.web.route(...)` |
| `cron_manager` | 无对应 SDK 接口 |
| `get_all_stars`、`get_registered_star` | `ctx.plugins.list/get` |
| `context.get_config()` | 不提供原始映射；改用对应的类型化服务 |

## 第一阶段不提供

以下接口没有对应的 SDK 服务：

- AstrBot 全局配置对象；
- Provider、ProviderManager 和全局 ToolManager；
- Platform、PlatformManager 和平台 client；
- 平台适配器原生 action；
- AstrBot 数据库和 ORM 对象；
- Event Queue；
- 插件实例和 Star registry；
- Persona 创建、修改和删除；
- 平台消息历史库的直接读写；
- Knowledge Base 管理；
- Provider 和 Platform Adapter 注册；
- 其他插件的启用、停用和卸载。

后续阶段应根据明确用例增加类型化服务，不恢复 Manager 透传。

## 协议约束

- stdio 和 WebSocket 提供同一套公开语义。
- 所有参数、返回值和异常都有稳定的协议类型。
- RPC 支持 deadline、取消和流式背压。
- 本地文件通过 `AssetRef` 传输。
- callback 在协议中表示为 Runner 注册的 handler ID。
- Host 返回 `CAPABILITY_DENIED` 时包含 capability ID，不包含敏感授权状态。
- capability 或 scope 在运行中被撤销后，下一次调用立即失败；已有流和任务由 Host 取消。
