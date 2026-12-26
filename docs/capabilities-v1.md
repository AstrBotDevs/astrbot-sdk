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
| `ctx.config` | 当前插件自己的类型化配置 |
| `ctx.logger` | 带插件身份的日志 |
| `ctx.capabilities` | 当前插件最近一次同步的 capability 授权 |
| `ctx.get_locale(umo=None)` | 查询会话的回复语言，后台省略 UMO 时使用默认配置 |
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
| `agent.run` | 调用会话 Agent 或创建独立 Agent，读取并控制自己提交的 turn |
| `llm.generate` | 调用聊天模型、流式生成，并读取可用聊天 Provider 的公开元数据 |
| `llm.embed` | 调用 Embedding Provider |
| `llm.rerank` | 调用重排模型并返回原文档索引和相关度 |
| `speech.transcribe` | 调用 STT Provider |
| `speech.synthesize` | 调用 TTS Provider |
| `llm.tool.register` | 向 AstrBot Agent 注册当前插件提供的 Tool |
| `skill.provide` | 允许 Host 读取插件随附的 [Skill 目录](./protocol-v1.md#插件资源)，供 Agent 使用 |
| `llm.observe` | 只读观察模型请求、流式输出、完整响应、Agent 和 Tool 调用 |
| `llm.modify` | 修改模型请求、模型响应或工具返回结果 |

`llm.generate` 返回 SDK DTO。`ctx.llm.generate()` 用 `chat_provider_id` 指定聊天 Provider。

`ctx.agent.create()` 和 `ctx.agent.run_turn()` 都使用 `agent.run`。
独立 Agent 可直接使用插件传入的私有工具，无需 `llm.tool.register`。
按名称选用工具时，Host 只允许当前插件已注册且启用的工具。工具回调仍受插件自身的授权约束。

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
| `scheduler.manage` | 创建和管理属于当前插件的持久化任务 |
| `plugin.inspect` | 读取已安装插件的公开元数据 |
| `plugin.reload` | 仅重载 Host 明确授权的目标插件，默认拒绝 |
| `service.provide` | 启动期间发布本插件的异步服务 |
| `service.call` | 查询、获取、订阅并调用已发布服务 |

`web.route` 只能注册到 Host 分配的插件前缀，不能覆盖 AstrBot 或其他插件的路由。

`scheduler.manage` 只能访问当前插件创建的任务。持久化任务引用 handler ID，不能持久化 Python callable。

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

第一阶段的 `ctx` 由服务对象组成：

```python
class PluginContext(Generic[ConfigT]):
    plugin: PluginInfo
    config: ConfigT
    logger: PluginLogger
    capabilities: CapabilitySet

    storage: PluginStorage
    assets: AssetService
    messages: MessageService
    llm: LLMService
    conversations: ConversationService
    personas: PersonaService
    t2i: RenderService
    scheduler: SchedulerService
    web: WebService
    tools: ToolService
    plugins: PluginRegistryService
```

SDK 返回的对象必须是不可变 DTO、值对象或带 ID 的 Ref。`ctx` 不返回 Host 中的 Manager、Provider、Platform、数据库模型或插件实例。

`Star.config` 和 `Star.logger` 分别是 `ctx.config`、`ctx.logger` 的只读快捷入口。Host 服务不在 `Star` 上重复代理。

`ctx.capabilities` 是 Host 最近一次同步的只读授权快照：

```python
class CapabilitySet:
    def has(self, capability_id: str) -> bool: ...
    def get(self, capability_id: str) -> CapabilityGrant | None: ...


class CapabilityGrant:
    id: str
    scope: Mapping[str, JSONValue]
```

授权变化由 Host 原子替换整个快照。该接口用于 optional capability 的功能降级，不能代替 Host 在注册和 RPC 调用时的鉴权。

### Storage 与资产

```python
class PluginStorage:
    data_dir: Path

    async def get(self, key: str, default: Any = None) -> Any: ...
    async def set(self, key: str, value: JSONValue) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def has(self, key: str) -> bool: ...
    async def clear(self) -> None: ...
    async def keys(self) -> list[str]: ...
    async def items(self) -> list[tuple[str, JSONValue]]: ...
    async def count(self) -> int: ...


class AssetService:
    async def upload(
        self,
        source: Path | bytes,
        *,
        filename: str | None = None,
        media_type: str | None = None,
        lifetime: Literal["persistent", "event", "temporary"] | timedelta = "persistent",
    ) -> AssetRef: ...

    async def download(self, asset: AssetRef) -> Path: ...
    async def release(self, asset: AssetRef) -> None: ...

    def temporary(
        self,
        source: Path | bytes,
        *,
        filename: str | None = None,
        media_type: str | None = None,
    ) -> AsyncContextManager[AssetRef]: ...
```

`AssetRef` 可以通过 stdio 或 WebSocket 传输。SDK 在序列化 Result 或主动消息时自动上传本地文件和 bytes，协议中只传 `AssetRef`，不传 Runner 本地路径。

`upload()` 默认持久保存，需提前释放时调用 `await ctx.assets.release(ref)`。指定 `lifetime="event"` 仅用于当前事件，`"temporary"` 保存一小时，正值 `datetime.timedelta` 可指定其他时长。`async with ctx.assets.temporary(...)` 使用一小时的有效期，并在退出时主动释放。详见[资产使用示例](plugin-api-v1.md#资产生命周期)。

### 消息

```python
@dataclass(frozen=True, slots=True)
class UMO:
    platform_id: str
    message_type: MessageType
    session_id: str


class MessageService:
    async def send(
        self,
        umo: UMO,
        content: MessageLike,
    ) -> SendReceipt: ...
```

UMO 是结构化、可持久化的消息会话值对象，不是需要解析的拼接字符串。插件可以构造 UMO；Host 在调用时校验目标、capability 和 scope。

`MessageService` 只负责脱离当前事件的主动操作。当前事件上的回复属于 `MessageEvent`：

```python
class MessageEvent:
    umo: UMO
    message: IncomingMessage
    platform: PlatformInfo
    command: CommandInvocation | None = None
    is_wake: bool = False

    def plain_result(
        self, text: str, *, quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult: ...
    def image_result(
        self, url_or_path: MediaSource, *, quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult: ...
    def chain_result(
        self, content: MessageLike, *, quote: bool = False,
        propagation: Propagation = Propagation.CONTINUE,
    ) -> MessageResult: ...
    async def reply(self, content: MessageLike, *, quote: bool = False) -> None: ...
```

`await event.reply(...)` 要求 `message.send` 授权和有效的当前事件引用。Host 调用原平台事件发送，不允许通过此接口指定其他会话。只有提交给流水线的结果可以用 `Propagation.STOP` 停止传播。

`event.platform.id` 标识平台适配器实例，`event.platform.type` 表示适配器类型。二者都不提供 platform client、adapter 或原生 action 调用。

`on.message` 产生的 filter spec 必须可序列化。任意 Python predicate 不能传给 Host。

消息 handler 收到的 `MessageEvent`、回复 Result 和消息组件不放在 `ctx` 中。它们属于事件与结果类型。

多轮问答通过 `message.wait` 能力的线性会话等待完成：

```python
class SessionService:
    def wait(
        self,
        event: MessageEvent | None = None,
        *,
        filter: SessionFilter | None = None,
        timeout: float = 60.0,
    ) -> SessionWait: ...

class SessionWait:
    async def next(self, timeout: float | None = None) -> MessageEvent: ...
    async def ask(
        self,
        content: MessageLike,
        timeout: float | None = None,
    ) -> MessageEvent: ...
```

Host 可以直接匹配两种内置过滤器。`DefaultSessionFilter` 按 UMO 匹配，`SenderSessionFilter` 还要求发送者与发起等待时相同。自定义 `SessionFilter` 和内置过滤器的子类仍由 Runner 计算会话键。

Host 向等待方成功投递消息后才停止传播。若等待已结束，迟到的消息继续走正常流水线。`next()` 逐轮重置 Host 侧计时，超时抛出 `TimeoutError`。退出 `async with` 即释放会话认领。

### Agent

```python
class AgentService:
    async def create(
        self,
        *,
        provider_id: str | None = None,
        system_prompt: str = "",
        tools: Sequence[str | ToolHandler | Tool] = (),
        persistent: bool = False,
        max_steps: int = 30,
    ) -> Agent: ...

    async def run_turn(
        self,
        *,
        input_message: Sequence[InputComponent],
        umo: UMO | None = None,
        send_to_user: bool = True,
        source_event: MessageEvent | None = None,
        conversation_id: str | None = None,
        metadata: dict[str, JSONValue] | None = None,
    ) -> AgentRun: ...


class Agent:
    conversation_id: str | None

    async def run_turn(
        self, *, input_message: Sequence[InputComponent]
    ) -> AgentRun: ...
    async def close(self) -> None: ...
```

`ctx.agent.run_turn()` 沿用目标会话的配置。`ctx.agent.create()` 返回可多次调用的
[独立 Agent](./plugin-api-v1.md#独立-agent)，由插件自行处理输出。

### LLM

```python
class LLMService:
    async def current_provider(
        self,
        kind: ProviderKind,
        *,
        umo: UMO | None = None,
    ) -> ProviderInfo | None: ...

    async def list_providers(
        self,
        kind: ProviderKind,
    ) -> list[ProviderInfo]: ...

    async def generate(
        self,
        input: str | Message | tuple[Message, ...],
        *,
        messages: tuple[Message, ...] = (),
        umo: UMO | None = None,
        chat_provider_id: str | None = None,
        system_prompt: str | None = None,
        tools: tuple[str, ...] | None = None,
    ) -> ChatResponse: ...

    def stream(
        self,
        input: str | Message | tuple[Message, ...],
        *,
        messages: tuple[Message, ...] = (),
        umo: UMO | None = None,
        provider_id: str | None = None,
        system_prompt: str | None = None,
        batching: Batching = "moderate",
    ) -> AsyncIterator[ChatChunk]: ...

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse: ...
    async def transcribe(self, request: TranscriptionRequest) -> Transcript: ...
    async def synthesize(self, request: SpeechRequest) -> AssetRef: ...
```

`messages` 是本次调用的历史上下文，使用 `astrbot_plugin.conversations.Message` 元组。
SDK 将 `input` 追加在历史之后。非空字符串输入会转换成一条用户消息。
`generate()` 使用 `chat_provider_id` 指定 Provider，`stream()` 使用 `provider_id`。
省略 Provider ID 时，Host 根据可选的 `umo` 选择当前聊天 Provider。
`generate(tools=("get_weather",))` 将本插件已注册且启用的工具提供给模型。
`ChatResponse.tool_calls` 中每项含调用 ID、工具名、参数及可选的 Provider 附加数据。
插件可以自行执行工具，再通过后续请求的 `messages` 传入助手的工具调用和对应结果。

`ctx.llm.stream()` 按顺序返回 `ChatChunk`。Host 立即转发首段，后续按 [`batching` 档位](./plugin-api-v1.md#观察模型流式输出)合并相邻的正文或推理增量。例如，`ctx.llm.stream("你好", batching="heavy")` 可减少传输次数。请分别累加 `delta` 和 `reasoning_delta`，不要依赖分片边界。

`current_provider` 和 `list_providers` 使用 `llm.generate` 权限，返回只读的 `ProviderInfo`。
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

### Conversation

`ctx.conversations` 沿用 AstrBot Core 的插件接口。消息处理器可用
`str(event.umo)` 取得 Core 格式的字符串 UMO。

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

`ctx.personas` 需要声明 `persona.read`。它允许读取所有人格的系统提示词。
方法与 Core 的 `context.persona_manager` 对应。

```python
class PersonaService:
    async def get_persona(self, persona_id: str) -> Persona: ...
    async def get_all_personas(self) -> list[Persona]: ...
    async def resolve_selected_persona(
        self, *, umo: UMO | str, platform_name: str
    ) -> tuple[str | None, Personality | None, bool]: ...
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

```python
class RenderService:
    async def html(
        self,
        template: str,
        data: Mapping[str, JSONValue],
        *,
        options: RenderOptions | None = None,
    ) -> AssetRef: ...

    async def text(
        self,
        text: str,
        *,
        options: TextRenderOptions | None = None,
    ) -> AssetRef: ...
```

### 定时任务

```python
class SchedulerService:
    async def upsert(
        self,
        job_id: str,
        schedule: Schedule,
        *,
        handler_id: str,
        payload: JSONValue = None,
        enabled: bool = True,
    ) -> ScheduledJob: ...

    async def get(self, job_id: str) -> ScheduledJob | None: ...
    async def list(self) -> list[ScheduledJob]: ...
    async def delete(self, job_id: str) -> None: ...
    async def run(self, job_id: str) -> None: ...
```

`Schedule` 第一阶段支持 `At`、`Interval` 和 `Cron`。Host 触发任务时，通过 RPC 调用 Runner 中已注册的 `handler_id`。

### Web 路由

```python
class WebService:
    def register(
        self,
        route: RouteSpec,
        handler: WebHandler,
    ) -> RouteRef: ...

    def unregister(self, route: RouteRef) -> None: ...
    def url_for(self, route: RouteRef) -> str: ...
```

Web request、upload 和 response 使用 SDK 类型。Host HTTP 对象不能传入 Runner。

### Tool

```python
class ToolService:
    def register(self, tool: ToolDefinition, handler: ToolHandler) -> ToolRef: ...
    def unregister(self, tool: ToolRef) -> None: ...
```

插件只能管理自己注册的 Tool。第一阶段不提供全局 Tool 的启用、停用和删除。

### 插件元数据

```python
class PluginRegistryService:
    async def get(self, plugin_id: str) -> PluginInfo | None: ...
    async def list(self) -> list[PluginInfo]: ...
```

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
| scheduled job | `scheduler.manage` |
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
| `context.tool_loop_agent` | `ctx.agent.create()` 后调用 `agent.run_turn()` |
| `conversation_manager` | `ctx.conversations` |
| `persona_manager` | `ctx.personas` |
| `event.bot.api.call_action` | 无对应 SDK 接口 |
| `html_render`、`text_to_image` | `ctx.t2i.html`、`ctx.t2i.text` |
| `put_kv_data`、`get_kv_data`、`delete_kv_data` | `ctx.storage.set/get/delete` |
| `StarTools.get_data_dir` | `ctx.storage.data_dir` |
| `register_web_api` | `ctx.web.register` 或 Web route decorator |
| `cron_manager` | `ctx.scheduler` |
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
- 其他插件的启用、停用、重载和卸载。

后续阶段应根据明确用例增加类型化服务，不恢复 Manager 透传。

## 协议约束

- stdio 和 WebSocket 提供同一套公开语义。
- 所有参数、返回值和异常都有稳定的协议类型。
- RPC 支持 deadline、取消和流式背压。
- 本地文件通过 `AssetRef` 传输。
- callback 在协议中表示为 Runner 注册的 handler ID。
- Host 返回 `CAPABILITY_DENIED` 时包含 capability ID，不包含敏感授权状态。
- capability 或 scope 在运行中被撤销后，下一次调用立即失败；已有流和任务由 Host 取消。
