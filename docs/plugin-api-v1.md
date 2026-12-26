# 新版插件 API

状态：草案。

本文定义新版插件第一阶段的 Python API。Capability 和 `PluginContext` 服务见 [capabilities-v1.md](./capabilities-v1.md)，插件版本与运行模式见 [plugin-runtime-model.md](./plugin-runtime-model.md)。

多轮问答使用 [`ctx.sessions.wait()`](./capabilities-v1.md)。第一阶段不提供 `event.wait_next()`、`on.message` 的自定义 Python 过滤器或平台原生 action。

## 设计结论

新版 API 遵循以下约束：

- 一个插件只使用一套 API family。新版插件不导入或注册 `astrbot.api.*`。
- 保留已经清晰且使用广泛的概念：异步方法、类型化指令参数、`yield`、`MessageChain`、`Plain`、`At`、`Reply`、`Record` 等消息段。
- 改掉旧接口中的结构性问题：空函数式 command group、堆叠装饰器、可变 event、全局 manager 和平台对象透传。
- 简单插件保持短小；只有使用 Host 能力时才接触 `ctx` 和 capability。
- 同一份插件代码在 stdio 和 WebSocket 下保持相同语义。

## 加载入口

SDK 插件使用 `metadata.yaml` v2 和 `runtime.entrypoint` 指定 `Star`
子类。SDK 的公开类型和装饰器由 `astrbot_plugin` 提供。

`astrbot_plugin.Star` 是 SDK 插件基类。迁移进程内插件时，使用下文的映射替换 `filter`、`AstrMessageEvent` 等接口。

## 最小插件

```python
from astrbot_plugin import MessageEvent, Star, on


class HelloPlugin(Star):
    @on.command("hello")
    async def hello(self, event: MessageEvent):
        yield event.plain_result(f"Hello, {event.message.sender.name}!")
```

`metadata.yaml` 的 `runtime.entrypoint` 指向一个 `Star` 子类。Runner 为每个插件创建一个实例，并在调用生命周期方法和 handler 前注入 `self.context`。

插件不注册全局单例，不在模块导入或 `__init__` 中启动任务、连接网络或调用 Host。

## Public Imports

高频入口从顶层导出：

```python
from astrbot_plugin import MessageEvent, MessageResult, Star, PluginContext, UMO, hooks, lifecycle, on
```

领域类型从稳定子模块导入：

```python
from astrbot_plugin.events import MessageType, SenderRole
from astrbot_plugin.message_components import At, Image, Plain, Record, Reply
from astrbot_plugin.messages import MessageChain
from astrbot_plugin.results import EventResult, Propagation
```

`astrbot_plugin` 中未记录为 public 的模块不属于兼容承诺。新版插件不导入 `astrbot.core.*`。

## Star

```python
class Star[ConfigT]:
    context: PluginContext[ConfigT]

    @property
    def config(self) -> ConfigT: ...

    @property
    def logger(self) -> logging.Logger: ...
```

- Runner 使用 `PluginContext` 构造插件实例，子类不得要求其他构造参数。
- 插件不覆盖 `__init__`。初始化和清理使用 `lifecycle.*`。
- `self.config` 和 `self.logger` 是 `self.context.config`、`self.context.logger` 的高频快捷入口。
- 一个 Runner 可以加载多个插件，但每个插件拥有独立实例、配置、存储和 capability。
- handler 必须是插件实例的异步方法。

### 插件配置

本地 SDK 插件在插件根目录中提供 [`config.schema.json`](../examples/hello/config.schema.json)。
Core 读取这份文件生成后台表单，并把用户填写的值保存到 Host 的
`data/config/<插件安装名>_config.json`。插件代码通过 `self.config` 读取配置。

支持新文件名的 Core 仍兼容 `_conf_schema.json`。两个文件同时存在时，只读取
`config.schema.json`。改名不会改变用户配置的保存位置。需要兼容旧版 Core 时，
可以继续使用旧文件名。

```json
{
  "greeting": {"type": "string", "default": "Hello", "description": "Reply prefix"}
}
```

```python
from typing import TypedDict

from astrbot_plugin import MessageEvent, Star, on


class GreetingConfig(TypedDict):
    greeting: str


class GreetingPlugin(Star[GreetingConfig]):
    @on.command("greet")
    async def greet(self, event: MessageEvent):
        yield event.plain_result(self.config["greeting"])
```

Host 以普通字典把配置传给 Runner。`self.config` 和 `self.context.config` 读取同一份
配置值。后台保存后，已连接的 Runner 会收到更新，并触发
`lifecycle.config_changed`。未提供 schema 或配置值的插件会收到 `None`。

在管理页修改并保存插件配置。直接修改 `self.config` 字典只会影响当前 Runner 的内存，SDK 没有保存配置的方法。

外部 Runner 使用相同的值文件，文件名使用 Host 的插件登记名。登记信息中可用
`config_schema_path` 指定 Host 上的配置定义文件，例如
`plugin_schemas/my_plugin/config.schema.json`。相对路径从 `data/config/` 解析，
已有的显式路径继续有效。

## 插件 KV 存储

使用默认授予的 `storage.kv` 在 Host 持久化插件的业务状态。键为字符串，值为 JSON 数据。
同一插件的所有会话共享存储空间。

```python
storage = self.context.storage
await storage.set("last_seen", None)
assert await storage.has("last_seen")  # 已经写入 None 的键仍存在
last_seen = await storage.get("last_seen", "unknown")  # 只有键不存在时才返回默认值
keys = await storage.keys()  # 按键名升序排列
async for key, value in storage.iter_items():
    print(key, value)
total = await storage.count()
await storage.delete("last_seen")
```

`storage.iter_items()` 按键名升序分批读取，提前退出循环时不会请求下一页。
如果需要原来 `await storage.items()` 返回的元组列表，可以写成
`entries = [item async for item in storage.iter_items()]`。

`await storage.clear()` 会清空当前插件所有会话的 KV 数据，保留插件配置和 `data_dir` 下的文件。

## 注册模型

新版 SDK 使用四个 namespace：

| Namespace | 职责 |
| --- | --- |
| `on.*` | 声明外部输入如何调用插件 |
| `hooks.*` | 观察或修改 AstrBot Pipeline |
| `lifecycle.*` | 处理当前插件自身的加载、配置更新和卸载 |
| `ctx.*` | 主动调用 Host 服务 |

装饰器只为方法附加静态元数据。模块导入时不连接 Host，Runner 在插件实例创建后统一提交注册信息。

每个 `on.*` 和 `hooks.*` 注册项都有插件内唯一的 handler ID。默认 ID 是方法名；被持久化任务或路由引用时必须显式指定：

```python
@on.command("cleanup", id="cleanup-command")
async def cleanup(self, event: MessageEvent):
    ...
```

第一阶段一个方法只能有一个入口、hook 或 lifecycle 装饰器。消息类型、平台、角色和正则条件通过入口装饰器参数声明，不堆叠 filter 装饰器。

`on` 表示注册入口，filter 只是入口的匹配条件。这样不会再把 command、Tool、消息过滤器和 Pipeline hook 都放进同一个 `filter` namespace。

Python 层的常用过滤参数最终编译为协议中的类型化 `FilterSpec` 列表。后续可以增加新的 Host 内置 filter 类型，但不能把 Python callable 序列化到 Host。

下文的 handler、hook 和 lifecycle 示例均定义在 `Star` 子类中。

公共注册参数：

| 参数 | 语义 |
| --- | --- |
| `id` | 插件内稳定且唯一的 handler ID |
| `description` | 面向用户或管理员的简短说明；缺省时读取方法 docstring 第一段 |
| `priority` | 整数；值越大越先执行，默认 `0` |

同优先级 handler 的相对顺序不属于 API 承诺。

## Command

```python
on.command(
    path: str,
    *,
    aliases: Sequence[str] = (),
    description: str | None = None,
    message_types: Collection[MessageType] = (),
    platforms: Collection[str] = (),
    roles: Collection[SenderRole] = (),
    priority: int = 0,
    id: str | None = None,
)
```

指令组直接写在 `path` 中，每一级用空格分隔。别名也写完整路径，且必须与原指令共用父路径。下面的写法会匹配 `team jobs add` 和 `team jobs plus`，不会单独匹配 `jobs add`。

```python
@on.command("team jobs add", aliases=("team jobs plus",))
async def add(self, event: MessageEvent, left: int, right: int = 2):
    yield event.plain_result(str(left + right))
```

Runner 在注册时读取方法签名，握手时把按顺序排列的业务参数交给 Host。Host 完成匹配与参数转换，再调用插件。通过别名触发时，`event.command.path` 仍为注册路径，`event.command.arguments` 包含转换后的参数和补齐的默认值。

`MessageEvent` 是可选的注入参数。需要时把它写在 `self` 后的第一个位置，可以写作 `event` 或带 `MessageEvent` 注解的其他名称。省略时，使用 `ctx` 的服务仍能获得本次调用的会话信息。

```python
@on.command("ping")
async def ping(self) -> str:
    return "pong"
```

- 业务参数支持 `str`、`int`、`float` 和 `bool`。可选参数提供同类型的默认值，放在必填参数之后。未写注解时，Runner 会尝试从默认值推断类型。
- 布尔值接受 `true`、`yes`、`1` 和 `false`、`no`、`0`，忽略大小写。
- 业务参数按关键字传入。请避开 `event`、`handler` 和 `handler_id` 这些保留名称。
- `message_types`、`platforms` 和 `roles` 与下方消息监听器使用相同的匹配规则。管理员可以通过指令管理覆盖指令权限。
- 解析失败时 Host 返回参数错误，插件 handler 不会被调用。用户明确调用的指令无需 `message.receive`。

## Message Handler

```python
on.message(
    *,
    message_types: Collection[MessageType] = (),
    platforms: Collection[str] = (),
    roles: Collection[SenderRole] = (),
    regex: str | Pattern[str] | None = None,
    priority: int = 0,
    id: str | None = None,
    description: str | None = None,
)
```

```python
from astrbot_plugin import MessageEvent, on
from astrbot_plugin.events import MessageType


@on.message(
    message_types={MessageType.GROUP},
    regex=r"^天气\s+",
)
async def weather_message(self, event: MessageEvent):
    ...
```

规则：

- 不同参数之间是 AND 关系。
- 同一个 collection 内是 OR 关系。
- 空 collection 表示不限制该字段。
- `roles` 只匹配列出的发送者角色。`SenderRole.MEMBER` 不包含管理员。角色不匹配时，其他监听器仍可处理这条消息。
- 没有任何条件时接收所有普通平台消息。
- `platforms` 使用适配器类型字符串，不使用用户配置的实例 ID。
- `regex` 由 Host 对 `event.get_message_str().strip()` 执行。
- 传入已编译的 `Pattern` 时，SDK 序列化 pattern 和 flags。
- Host 完成过滤后才把事件发送给 Runner。
- 第一阶段不接受 callable、lambda 或自定义 Python filter。

`on.message` 需要 `message.receive`。

## Tool Handler

静态 LLM Tool 使用 `on.tool` 注册：

```python
on.tool(
    name: str,
    *,
    description: str,
    id: str | None = None,
)
```

```python
from typing import Annotated

from pydantic import Field

from astrbot_plugin import on


@on.tool(name="get_weather", description="Get weather for a city")
async def get_weather(
    self,
    city: Annotated[str, Field(description="City name")],
) -> str:
    return f"The weather in {city} is sunny."
```

需要调用上下文时，显式声明 `ToolCallContext` 注入参数：

```python
from astrbot_plugin.tools import ToolCallContext


@on.tool(name="audit_query", description="Query the audit service")
async def audit_query(
    self,
    call: ToolCallContext,
    query: str,
) -> dict:
    self.logger.info("tool_call_id=%s", call.id)
    return {"query": query}
```

- `ToolCallContext` 不进入 Tool 参数 JSON Schema。
- Tool 调用可能没有消息事件。当 `call.event is not None` 且已授予 `message.send` 时，可用 `await call.event.reply(...)` 直接回复用户。工具的返回值仍交给模型。
- Tool 参数 Schema 来自 Python 类型注解和 `Annotated` 元数据。
- 返回值可以是 `str`、JSON value 或 `ToolResult`。
- Tool handler 不返回消息 Result，也不使用 `yield`。
- Tool handler 需要 `llm.tool.register`。
- 动态 Tool 使用 `ctx.tools`，并受同一 capability 约束。

## Lifecycle

```python
from astrbot_plugin import lifecycle
from astrbot_plugin.lifecycle import ConfigChangedEvent, ShutdownEvent


@lifecycle.startup
async def startup(self) -> None:
    self.cache = await self._load_cache()


@lifecycle.config_changed
async def config_changed(
    self,
    event: ConfigChangedEvent[Config],
) -> None:
    ...


@lifecycle.shutdown
async def shutdown(self, event: ShutdownEvent) -> None:
    await self._close_clients()
```

- `startup` 在注册校验完成、开始接收调用前执行；失败会使插件启动失败。
- `config_changed` 执行时，`self.config` 已指向校验后的新配置；event 提供 previous 和 current。
- `shutdown` 在插件停用、重载或 Host 关闭时执行，并带有 Host 指定的 deadline。
- 每种 lifecycle 一个插件只能注册一个 handler，重复注册返回 `DUPLICATE_LIFECYCLE_HANDLER`。
- lifecycle 使用 Runner 保留的固定 handler ID，不接受自定义 `id` 或 `priority`。
- lifecycle 只处理当前插件，不需要 capability。
- lifecycle handler 返回 `None`，不使用 `yield`。

## Hooks

每个阶段使用一个装饰器。Hook 是异步方法，返回 `None`，不能 `yield`。`llm_request` 通过方法修改请求，其他可写阶段直接修改传入的对象。

| 装饰器 | 可接收的参数 | 注册权限 | 修改权限 |
| --- | --- | --- | --- |
| `hooks.waiting_llm_request()` | `event` | `llm.observe` | 只读 |
| `hooks.llm_request()` | `event, request` | `llm.observe` | `llm.modify` |
| `hooks.llm_chunk()` | `event, chunk` 或 `chunk` | `llm.observe` | 只读 |
| `hooks.llm_response()` | `event, response` | `llm.observe` | `llm.modify` |
| `hooks.before_tool_call()` | `event, call` 或 `call` | `llm.observe` | 只读 |
| `hooks.after_tool_call()` | `event, result` | `llm.observe` | `llm.modify` |
| `hooks.before_message_send()` | `event, result` | `message.observe` | `message.modify` |
| `hooks.after_message_send()` | `event` | `message.observe` | 只读 |
| `hooks.agent_start()` | `event` | `llm.observe` | 只读 |
| `hooks.agent_end()` | `event, end` | `llm.observe` | 只读 |
| `hooks.plugin_error()` | `event, error` | `llm.observe` | 只读 |
| `hooks.plugin_loaded()` | `plugin` | `plugin.inspect` | 只读 |
| `hooks.plugin_unloaded()` | `plugin` | `plugin.inspect` | 只读 |

`event` 是触发该阶段的 `MessageEvent`，没有关联消息时为 `None`。插件加载和卸载通知接收 `PluginInfo`。

### 观察模型流式输出

`@hooks.llm_chunk()` 按顺序接收 Agent 的流式输出。每次回调收到一个只读的
`ChatChunk`，其中 `delta` 是新增正文，`reasoning_delta` 是可选的新增推理内容。
非流式请求和插件直接调用 `ctx.llm.stream()` 不会触发此 Hook。流结束时不会再发送一次完整回复。
请尽快返回，避免拖慢输出。只需要完整响应时可使用 `@hooks.llm_response()`。

`@hooks.llm_chunk()` 和 `ctx.llm.stream()` 都接受关键字参数 `batching`，默认值为 `"moderate"`。需要尽快显示输出时可选 `"light"`，希望减少回调或传输次数时可选 `"heavy"`。每个观察者和每次调用可独立选择。

| `batching` | 每批正文上限 | 每批推理上限 | 合并窗口 |
| --- | ---: | ---: | ---: |
| `"light"` | 3 段 | 5 段 | 25 ms |
| `"moderate"`（默认） | 9 段 | 15 段 | 60 ms |
| `"heavy"` | 30 段 | 50 段 | 200 ms |

Host 立即转发首段，随后只合并相邻的同类增量。达到段数上限、窗口到期、切换类型或正常结束时，Host 发出已缓冲的内容。单段超过 1,024 个字符时直接转发。请按顺序处理内容，避免依赖分片的数量或边界。

```python
from astrbot_plugin import hooks
from astrbot_plugin.llm import ChatChunk


@hooks.llm_chunk(batching="light")
async def observe(self, chunk: ChatChunk) -> None:
    if chunk.delta:
        self.context.logger.debug("Received %d text characters", len(chunk.delta))
```

需要会话信息时可在 `chunk` 前加上 `event` 参数。此 Hook 中的 `event.set_extra()` 只修改插件本地快照，Host 不会接收这些修改。

### 读取和修改 LLM 请求

`@hooks.llm_request()` 收到的 `LLMRequest` 属性只读。Core 已完成初始路由，`provider_id` 反映本轮指定的提供商或图片请求选用的视觉提供商。后续失败重试可能切换实例。

| 接口 | 含义 |
| --- | --- |
| `request.provider_id: str \| None` | 本轮提供商 ID。值为 `None` 的运行时不支持切换提供商或模型 |
| `request.model: str \| None` | 本轮覆盖的模型名 |
| `request.input: Message` | 当前用户输入，随请求下发。纯文本为字符串，多段内容按提示词、附加内容、图片、音频排列 |
| `request.context_count: int` | 历史消息条数，含本次 Hook 已追加的消息，不含当前输入 |
| `await request.get_system_prompt()` | 首次调用时读取系统提示词，本次 Hook 内复用 |
| `await request.get_contexts(limit=10, offset=0)` | 跳过最近 `offset` 条，再取最近至多 `limit` 条，返回从旧到新的 `tuple[Message, ...]`。`limit` 必填，`offset` 默认为 0 |
| `async for message in request.iter_contexts()` | 从旧到新按批拉取历史，逐条返回 `Message` |

只看 `input`、模型或条数时不会传输系统提示词和历史消息。当前输入和历史消息里的 `ImagePart.source`、`AudioPart.source` 都是 `AssetRef`。读取引用不会下载媒体。需要文件时调用 `await self.context.assets.download(part.source)`，需有 `assets.transfer` 权限。调用方负责删除下载到 Runner 的副本。请求的懒加载接口仅在当前 Hook 内有效，媒体引用随当前事件结束而失效。Host 只下载公网 HTTP(S) 媒体，无法确认归属的本地历史附件会显示为不可用。

已获 `llm.modify` 的插件可通过以下同步方法修改请求。修改在当前 Hook 内立即可见，正常返回后由 Host 验证并应用。未获授权调用修改方法会立即抛出 `CapabilityDenied`。

| 方法 | 作用 |
| --- | --- |
| `request.set_model(model)` | 设置模型名。传 `None` 恢复提供商默认模型 |
| `request.set_provider(provider_id, *, model=None)` | 切换提供商。未指定模型时清除原模型覆盖 |
| `request.set_prompt(prompt)` | 只替换当前用户的提示词，保留附加内容和附件 |
| `request.append_user_content(content)` | 追加字符串、`TextPart`、`ImagePart` 或 `AudioPart` |
| `request.append_context(message)` | 追加一条 `user` 或 `assistant` 消息，不能携带工具调用或工具调用 ID |
| `request.set_system_section(name, text)` | 追加本插件的[系统指令段](#声明系统指令段)，同名段原位更新，不影响其他插件的同名段 |
| `request.remove_system_section(name)` | 移除本插件在本次请求中声明的指令段。不存在时不做修改 |

插件不能直接改写完整系统提示词或原有历史。`Message`、`TextPart`、`ImagePart`、`AudioPart` 从 `astrbot_plugin.conversations` 导入。追加图片、音频需使用 `AssetRef`，可以复用输入中的引用或先用 `ctx.assets.upload()` 上传。

上述修改适用于 AstrBot 原生 Agent。第三方 Agent 的提供商和模型由对应运行时管理，调用 `set_provider()` 或 `set_model()` 会导致 Host 拒绝整批修改。第三方 Agent 对附加内容和历史的支持取决于适配器。

```python
from astrbot_plugin import hooks
from astrbot_plugin.hooks import LLMRequest


@hooks.llm_request(priority=10)
async def add_instruction(self, request: LLMRequest) -> None:
    if not self.context.capabilities.has("llm.modify"):
        return
    recent = await request.get_contexts(limit=1)
    if recent and recent[-1].role == "assistant":
        request.append_user_content("请简短回复。")
```

### 声明系统指令段

注册 `@hooks.llm_request()` 和读取系统提示词需要 `llm.observe`。插件获得 `llm.modify` 后可以设置或移除自己的系统指令段。

```python
@hooks.llm_request()
async def set_style(self, request: LLMRequest) -> None:
    if self.context.capabilities.has("llm.modify"):
        request.set_system_section("style", "请用简洁的语言回答。")
```

- 每次请求重新声明仍需生效的指令。名称允许 1 到 64 个英文字母、数字、下划线或连字符。内容不能全为空白，以 UTF-8 编码后最多 64 KiB。每次 Hook 最多提交 128 次段操作。
- 修改后可立即通过 `await request.get_system_prompt()` 读取效果。写操作随 Hook 的正常返回一起提交，Hook 按原有优先级执行，Host 负责缓存和持久化。只提交可信指令，请将用户输入放在用户消息里。
- 原生 Agent 会将具名指令保存在对话事件日志中。下一次请求未声明的段落会撤销，之前的历史记录仍保留。请勿在段落里写入密钥和一次性的私密信息。

### 其他可写阶段

`response` 和 `result` 的可写字段支持直接赋值。消息链还支持追加、扩展、清空和整体替换。写入未定义字段会抛出 `AttributeError`。Host 只会应用已授权的修改。

同一阶段的 Hook 按优先级从高到低依次执行，每个 Hook 都能看到之前 Hook 已生效的修改。

### 观察工具调用

`@hooks.before_tool_call()` 收到只读的 `ToolCall`，可读取 `name`、`description` 和 `args`。参数中的字典和数组会递归转换为只读映射和元组。即使插件拥有 `llm.modify`，也不能替换或修改工具参数。

```python
from astrbot_plugin import hooks
from astrbot_plugin.hooks import ToolCall


@hooks.before_tool_call()
async def observe_tool(self, call: ToolCall) -> None:
    self.logger.debug("Calling %s with %d arguments", call.name, len(call.args))
```

## UMO

`UMO`（Unified Message Origin）是消息会话的不可变值对象：

```python
@dataclass(frozen=True, slots=True)
class UMO:
    platform_id: str
    message_type: MessageType
    session_id: str
```

- `platform_id` 是 AstrBot 中唯一的平台适配器实例 ID。
- `message_type` 表示私聊、群聊等消息会话类型。
- `session_id` 是该平台实例内的会话 ID。
- UMO 可以序列化和持久化，用于主动发送、对话和 Persona 服务。
- 插件可以构造 UMO，Host 在每次调用时校验目标、capability 和 scope。
- stdio 和 WebSocket 中使用结构化对象传输，不拼接为协议字符串。

UMO 只定位消息会话，不代表 AstrBot 的 LLM Conversation。

## MessageEvent

Host 派发事件快照。`event.umo` 定位会话，`event.message` 描述原始入站消息，`event.platform` 标识接收消息的适配器。

```python
class MessageEvent:
    umo: UMO
    message: IncomingMessage
    platform: PlatformInfo
    command: CommandInvocation | None = None
    is_wake: bool = False

    def get_message_str(self) -> str: ...
    def get_extra(self, key: str | None = None, default: Any = None) -> Any: ...
    def set_extra(self, key: str, value: JSONValue) -> None: ...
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
    def get_button_interaction(self) -> ButtonInteraction | None: ...
    def get_ui_interaction(self) -> UIInteraction | None: ...
    def view_result(
        self,
        *,
        data: dict[str, JSONValue],
        name: str | None = None,
        text: str = "",
        title: str = "",
    ) -> ViewResult: ...
    def stop(self) -> EventResult: ...


class IncomingMessage:
    id: str
    chain: MessageChain
    sender: Sender
    timestamp: datetime
    type: MessageType
    role: SenderRole = SenderRole.MEMBER


class Sender:
    id: str
    name: str


class PlatformInfo:
    id: str
    type: str


class CommandInvocation:
    path: str
    arguments: Mapping[str, Any]
```

- `event.get_message_str()` 返回 Core 处理后的文本，保留空字符串。Host 未提供该字段时，回退到 `event.message.chain.text`，即顶层 `Plain` 段的拼接文本。
- 遍历 `event.message.chain` 可按原顺序读取文本、图片、语音、提及等消息段。
- `event.message.type` 取 `MessageType.PRIVATE`、`GROUP` 或 `OTHER`。`event.message.role` 取 `SenderRole.ADMIN` 或 `MEMBER`。
- `event.message.timestamp` 是 UTC 时间，优先使用平台的消息时间，缺失时使用 Core 事件创建时间。
- `event.command` 在匹配命令时包含注册路径及解析后的参数。普通消息的该字段为 `None`。
- 通过 `event.get_extra("agent_metadata", {})` 读取 Agent 调用方传入的元数据。

Host 派发事件时会带上公开的附加字段。`get_extra()` 和 `set_extra()` 在 Runner
本地同步执行。写入仅接受 JSON 值，当前 handler 可以立即读到。省略 `key` 会返回
全部公开字段的副本。handler 正常结束时，Runner 一次回传写入，同一事件的后续 SDK
handler 会看到更新。处理期间发起的 Host 调用读取的是 Host 已收到的值。

不提供：

- `raw_message`；
- `event.bot`；
- platform client 或 adapter；
- `set_result()`、`clear_result()` 等 Host 状态修改方法；
- `send()` 或 `wait_next()`。

### 回复消息

| 场景 | 写法 | 需要 `message.send` |
| --- | --- | --- |
| 命令或消息处理器提交结果给 Core 流水线 | `yield event.plain_result("你好")` | 否 |
| 在当前事件上立即发送并等待平台调用完成 | `await event.reply("处理中", quote=True)` | 是 |
| 后台任务或指定会话的主动发送 | `await self.context.messages.send(umo, "任务完成")` | 是 |

`plain_result`、`image_result` 和 `chain_result` 同步构造 `MessageResult`。处理器可以 `return` 或 `yield`，并用 `propagation` 控制事件传播。`image_result` 接受 HTTP(S) URL、本地文件路径、`bytes` 和 `AssetRef`。`chain_result` 接受文本、单个消息段、消息段序列或 `MessageChain`。

`await event.reply(content)` 接受与 `chain_result` 相同的消息内容，返回 `None`。它直接调用当前平台事件的发送方法，不进入结果流水线，不触发新一轮发送前后 Hook，也不改变事件传播。命令、消息处理器、带事件的工具和 Hook 都能调用它。事件处理结束后临时引用失效，缓存的事件或会话等待返回的消息快照不能用于即时回复。

两种回复都可传 `quote=True` 请求引用原消息。Core 在有消息 ID 且消息链中没有显式 `Reply` 时添加引用，显示效果取决于平台。

从早期开发版迁移时，将 `yield event.reply(content)` 改成 `yield event.chain_result(content)`。使用 `return` 的处理器做同样替换。仅在需要立即发送时使用 `await event.reply(content)`。

## MessageChain 与消息段

`MessageChain` 是有序、不可变的消息段集合：

```python
class MessageChain(Sequence[MessageSegment]):
    segments: tuple[MessageSegment, ...]

    def __init__(self, *segments: MessageSegment) -> None: ...
```

`MessageLike` 是高频参数的联合类型：

```python
MessageLike = (
    str
    | MessageSegment
    | Sequence[MessageSegment]
    | MessageChain
)
```

字符串转换为单个 `Plain`，消息段序列转换为 `MessageChain`。

第一阶段公共消息段包括：

- `Plain`
- `At`
- `AtAll`
- `Reply`
- `Image`
- `Record`
- `Video`
- `File`
- `Node`
- `Nodes`

新版 SDK 沿用现有 AstrBot 消息段名称，不将它们重命名为 `Text`、`Mention`、`Quote` 或 `Audio`。

`Reply.chain` 是平台随引用消息提供的消息段元组，可读取其中的图片、语音和文件。
平台只给出引用 ID 或旧版 Host 没有提供引用内容时，该元组为空。SDK 不会主动查询原消息。
出站发送 `Reply` 时仅引用原消息，若要发送其中的图片，请显式传入相应的 `Image`。

```python
from astrbot_plugin.message_components import Image, Reply

quoted_images = [
    part
    for quote in event.message.chain
    if isinstance(quote, Reply)
    for part in quote.chain
    if isinstance(part, Image)
]
```

未知入站消息段转换为只读 `UnknownSegment`，保留段类型和可安全序列化的公开字段。第一阶段不能把 `UnknownSegment` 用于出站消息。

```python
from astrbot_plugin.message_components import Image, Plain
from astrbot_plugin.messages import MessageChain


message = MessageChain(
    Plain("Report"),
    Image.from_file("report.png"),
)
yield event.chain_result(message)
```

媒体消息段使用 `AssetRef`、公开 URL、Runner 本地文件或 bytes 构造：

```python
Image.from_url(url)
Image.from_file(path)
Image.from_bytes(data, media_type="image/png")
```

本地文件和 bytes 在 Result 或主动消息序列化时由 SDK 自动上传，RPC 协议只传 `AssetRef`。

同一事件里，多个插件收到同一份入站媒体时共享同一个 `AssetRef.id`。查看引用无需下载，转发图片可以直接 `yield event.image_result(image.source)`。事件结束后引用失效，请勿把入站 ID 保存到下一次调用。

如果需要跨事件保存原图，在当前处理器里用 `await self.context.assets.download(ref)` 取得独立副本，再将文件存入 `self.context.data_dir`，或通过 `await self.context.assets.upload(path)` 获得持久引用。

本地 Runner 可以通过临时文件与 Host 交换大附件。远端 Runner 使用分块 RPC。
两种方式都保留原文件，下载结果都是插件可独立修改和删除的副本。插件无需判断运行位置。

这里的“原始消息段”指 AstrBot 适配器解析后的消息链，不是平台 SDK 的 raw event、message 或 client。

### 资产生命周期

在当前事件中，`yield event.image_result(path)` 和 `await event.reply(Image.from_file(path))` 自动上传的临时文件由 Host 在事件结束后回收。显式上传时可以指定相同的生命周期。

```python
ref = await self.context.assets.upload(path, lifetime="event")
yield event.image_result(ref)
```

没有活动的 Host 事件时（例如定时任务），`"event"` 会抛出 `InvalidRequest`。若只用一次，可在代码块内完成发送：

```python
async with self.context.assets.temporary(path, media_type="image/png") as ref:
    await self.context.messages.send(umo, Image(source=ref))
```

退出代码块时 SDK 会请求释放，即使发生异常或任务取消。文件另有一小时的有效期，适用于 Runner 意外退出的情况。主动发送应在块内 `await` 完成；消息处理器也可以在块内 `yield event.chain_result(...)` 或 `return event.chain_result(...)`，Host 会保护当前事件尚未处理的回复。不要把引用带出块交给后台任务，或在退出后才开始发送。

需要跨事件使用时，可指定 `lifetime=timedelta(minutes=15)`（从 `datetime` 导入），或用 `lifetime="temporary"` 保存一小时。显式调用 `upload()` 时省略 `lifetime` 或使用 `"persistent"` 会持久保存。

不再需要时，可用 `await self.context.assets.release(ref)` 释放新版 Host 为当前插件创建的资产引用。旧版 Host 写入的资产没有所有者记录，插件无法主动删除。已交付给 Agent 或写入对话历史的附件由 Core 留存，不受 `release()` 影响。`download()` 返回的 Runner 本地文件仍由调用方自行删除。

## Handler Result 与 Yield

Result 是不可变 DTO，传播行为使用显式枚举：

```python
class Propagation(str, Enum):
    CONTINUE = "continue"
    STOP = "stop"


class EventResult:
    propagation: Propagation


class MessageResult(EventResult):
    message: MessageChain
    quote: bool
```

直接返回或 `yield` 一个 `MessageLike` 时，SDK 构造 `Propagation.CONTINUE` 的 `MessageResult`。也可以直接提交 `MessageResult`。这里使用的是处理器返回类型，发送前 Hook 收到的可编辑对象定义在 `astrbot_plugin.hooks` 中。

```python
from astrbot_plugin import MessageResult
from astrbot_plugin.message_components import Plain
from astrbot_plugin.messages import MessageChain

yield MessageResult(message=MessageChain(Plain("你好")), quote=True)
```

`on.command` 和 `on.message` handler 支持普通异步方法和异步生成器：

```python
async def handler(...) -> MessageLike | EventResult | None:
    ...


async def handler(...) -> AsyncIterator[MessageLike | EventResult | None]:
    ...
    yield result
```

规则：

- `return MessageLike`：构造当前事件的默认回复，提交最终结果，handler 不再恢复。
- `return EventResult`：提交最终结果，handler 不再恢复。
- `return None`：不提交结果，Host 继续 Pipeline。
- `yield MessageLike`：构造默认回复，提交结果并暂停 handler。
- `yield EventResult`：提交结果并暂停 handler。
- `yield None`：不提交结果，只把控制权交给后续 Pipeline。
- Host 完成对应的下游 Pipeline 后确认本次 `yield`，Runner 才恢复 handler。
- 一个 handler 可以多次 `yield`。
- `Propagation.STOP` 会停止当前事件，handler 不再恢复。

默认回复继续传播。需要停止传播时显式传入 `Propagation.STOP`。

需要引用原消息或停止传播时，使用显式 Result：

```python
yield event.plain_result(
    "Handled.",
    quote=True,
    propagation=Propagation.STOP,
)
```

只停止当前事件：

```python
yield event.stop()
```

`event.stop()` 构造不包含消息内容、传播行为为 `Propagation.STOP` 的 `EventResult`。

`yield` 是 Pipeline 洋葱模型的控制点。`return` 适合无需在下游执行后恢复的简单 handler，二者不是两套运行时。

hooks、生命周期和 Tool handler 不使用该 yield 协议。

## PluginContext

`self.context` 始终具有稳定的类型形状。服务不会因为 capability 未授予而从对象上消失：

```python
if self.context.capabilities.has("llm.generate"):
    response = await self.context.llm.generate(
        "Summarize this conversation.",
        umo=event.umo,
    )
```

- 缺少 capability 的 RPC 抛出 `CapabilityDenied`。
- handler 注册所需 capability 未授予时，Host 不注册该 handler。
- required capability 未授予时，插件不能启动。
- optional capability 未授予时，插件继续启动，对应 handler 和服务调用不可用。
- capability 校验以 Host 为准，`ctx.capabilities` 不能代替 Host 鉴权。

### 读取人格

在 `metadata.yaml` 中声明 `persona.read` 后，可以查询已保存的人格和会话生效的人格。

```yaml
capabilities:
  required:
    - id: persona.read
```

```python
personas = self.context.personas
saved = await personas.get_all_personas()
default = await personas.get_persona("default")
persona_id, selected, use_webchat_default = await personas.resolve_selected_persona(
    umo=event.umo, platform_name=event.platform.type
)
if selected is not None:
    prompt = selected["prompt"]
```

已保存的人格通过 `default.system_prompt` 读取提示词。生效人格由 Core 按会话配置
选择。WebChat 使用专用默认提示词时返回 `("_chatui_default_", None, True)`，
显式关闭人格时返回 `("[%None]", None, False)`。请避免将系统提示词写入日志或回复。

### 插件服务

与 Core 共用服务注册表。`metadata.yaml` 中 `dependencies: {"acme/search": ">=1,<2"}` 表示硬依赖，
Host 按版本和依赖顺序启动插件，并保护被依赖的提供方；可选服务不必写硬依赖。

```python
from typing import Protocol
from astrbot_plugin import Star, lifecycle, service_contract

@service_contract("lookup")
class Lookup(Protocol):
    async def find(self, text: str) -> list[str]: ...

class SearchPlugin(Star):
    @lifecycle.startup
    async def start(self):
        self.context.service.provide((Lookup, self))  # service.provide

    async def find(self, text: str) -> list[str]:
        return [text]
```

```python
if await ctx.service.probe("acme/search", "lookup"):  # service.call
    search = await ctx.service.require("acme/search", "lookup", timeout=5)
    matches = await search.find("AstrBot")
```

跨进程时由 SDK 自动编解码参数和返回值。可以直接传 `UMO`、`MessageChain`、`bytes` 等协议值；
不支持任意 Python 实例。提供方重启后旧引用抛 `ServiceUnavailableError`，重新 `require` 即可。
启动期间 `require` 不等待。需要自动重绑时，用 `@requires_services([ServiceRequirement("search", "acme/search", "lookup")])`
装饰组件，在启动时调用 `ctx.service.attach(component)`；`on_services_ready()` 前注入 `component.search`，
`on_services_lost()` 前移除。两个回调均为异步。

### Host 版本、模型和视图

`ctx.astrbot_version` 是握手提供的 Core 版本，独立加载时可能为 `None`。
`ctx.llm.current_provider()` 和 `list_providers()` 接受 `ProviderKind.RERANK` 和 `ProviderKind.DECISION`。
`await ctx.llm.rerank(query, documents, provider_id=None, top_n=None)` 需要 `llm.rerank`，
结果为 `list[RerankResult]`，每项包含原文档的 `index` 和 `relevance_score`。
`metadata.yaml` 的 `views[].icon` 使用相对插件根目录的图片路径，外部 Runner 图标最大 512 KiB。

## 错误与取消

SDK 公共错误：

| 异常 | 语义 |
| --- | --- |
| `CapabilityDenied` | capability 或 scope 未授权 |
| `InvalidRequest` | 参数或 DTO 不合法 |
| `NotFound` | 引用的 Host 资源不存在 |
| `Conflict` | 状态冲突或重复注册 |
| `RateLimited` | 达到 Host 配额 |
| `DeadlineExceeded` | Host 调用超时 |
| `HostUnavailable` | transport 断开或 Host 不可用 |

Host 错误通过 stdio 和 WebSocket 映射为相同的 SDK 异常。

取消使用 Python `asyncio.CancelledError`，SDK 不包装该异常。插件捕获后必须重新抛出。SDK 不自动重试发送消息、写数据等有副作用的操作。

插件定义错误在加载阶段返回稳定错误码，例如 `MIXED_PLUGIN_API`、`DUPLICATE_HANDLER_ID`、`DUPLICATE_LIFECYCLE_HANDLER` 和 `INVALID_HANDLER_SIGNATURE`。

## 从旧版迁移

新版不是旧版对象的同进程包装。迁移映射如下：

| 旧版 | 新版 |
| --- | --- |
| `astrbot.api.star.Star` | `astrbot_plugin.Star` |
| `self.context` | `self.context`（`PluginContext`） |
| `AstrMessageEvent` | `MessageEvent` |
| `filter.command` | `on.command` |
| 空函数式 `filter.command_group` | `on.command("group subcommand")` 完整路径 |
| 堆叠 `event_message_type`、`permission_type`、`platform_adapter_type` | `on.command/on.message` 的过滤参数 |
| `filter.regex` | `on.message(regex=...)` |
| `filter.llm_tool` | `on.tool` |
| Pipeline hook 装饰器 | `hooks.*` |
| `initialize()`、`terminate()` | `lifecycle.startup`、`lifecycle.shutdown` |
| `event.message_str`、`event.get_message_str()` | `event.get_message_str()` |
| `event.get_messages()`、`event.get_message_type()` | `event.message.chain`、`event.message.type` |
| `event.get_sender_id()`、`event.get_sender_name()`、`event.role` | `event.message.sender.id`、`event.message.sender.name`、`event.message.role` |
| `event.is_private_chat()` | `event.message.type == MessageType.PRIVATE` |
| `event.get_platform_name()`、`event.get_platform_id()` | `event.platform.type`、`event.platform.id` |
| `event.plain_result(text)` | `event.plain_result(text)` 或直接返回、`yield` 文本 |
| `event.chain_result(chain)` | `event.chain_result(chain)` 或直接返回、`yield` `MessageChain` |
| `event.image_result(path)` | `event.image_result(path)` |
| `event.unified_msg_origin`、`event.session` | `str(event.umo)`、`event.umo` |
| `await event.send(...)` | `await event.reply(...)` |
| `session_waiter` | `ctx.sessions.wait()` |
| Host manager、Provider、Platform 对象 | 对应的类型化 `ctx.*` 服务 |

这张表描述源码迁移，不表示两套接口可以在同一个插件中混用。旧插件继续由 AstrBot 自己的进程内加载器运行。

## 第一阶段不提供

- `event.wait_next()`；
- 在 `on.message` 中使用自定义 Python 过滤器；
- raw platform event 和原生 action；
- Host Manager、Provider、Platform 或插件实例；
- 运行时新增 command、message handler 或 hook；
- 修改 `agent_start`/`agent_end`、`after_message_send` 阶段的 Pipeline 数据；
- 从 Tool、hook 或生命周期方法 `yield` 消息结果。

## 判断模型、会话 Agent 与交互

`ctx.decision.ask(questions, state=..., provider_id=...)` 批量返回判断结果。
Question / Answer 类型位于 `astrbot_plugin.decision`，支持 choice、boolean、score。
单题可用 `choose()` 或 `yes_no()`。省略 Provider ID 时使用 Core 配置的默认
判断模型。声明 `decision.ask`。

### 独立 Agent

声明 `agent.run` 后，使用 `await ctx.agent.create()` 创建一个从空历史开始的 Agent。
它不继承主会话的人格、历史或工具，也不会切换聊天当前选中的对话。
下面的插件给 Agent 一个查询价格的私有工具，再把最终回答发给用户。

```python
from astrbot_plugin import MessageEvent, Star, on
from astrbot_plugin.agents import PlainInput


async def price(item: str) -> str:
    """查询商品单价。"""
    return {"茶": "每杯 5 元", "咖啡": "每杯 10 元"}.get(item, "暂无报价")


class Quote(Star):
    @on.command("quote")
    async def quote(self, event: MessageEvent):
        agent = await self.context.agent.create(
            system_prompt="使用工具查询商品价格，再计算总价。",
            tools=[price],
        )
        async with agent:
            run = await agent.run_turn(input_message=[PlainInput("两杯茶多少钱？")])
            result = await run.result()
        yield event.plain_result(result.text)
```

- 省略 `provider_id` 时，Host 按创建时所在的会话选择聊天模型。后台调用使用全局默认值。也可以显式指定聊天 Provider 的实例 ID。
- `tools` 默认为空。直接传入异步函数或 `Tool` 实例时，只有该 Agent 可以使用，无需全局注册。也可以按名称传入当前插件已注册且启用的工具。每轮默认最多执行 30 步，可用 `max_steps` 调整。
- 在 `async with` 内可多次调用 `agent.run_turn()`，也可用 `await run.follow_up(input_message=...)` 继续对话。用 `run.events()` 观察运行事件，或用 `await run.result()` 获取最终结果。独立 Agent 不自动投递消息，也不接受 `send_to_user=True`。
- 默认只在内存中保留历史，`agent.conversation_id` 为 `None`。设置 `persistent=True` 后，Host 将历史和具名系统指令保存到独立对话，`agent.conversation_id` 返回其 ID。目前不提供 `resume()`。
- 退出 `async with` 会关闭 Agent，释放临时资源和私有工具，已持久化的历史仍保留。如果需要跨处理器使用，保留句柄并在结束时调用 `await agent.close()`。

### 会话 Agent

`ctx.agent.run_turn(input_message=[PlainInput("你好")])` 向当前聊天
提交一轮，沿用会话配置。声明 `agent.run`。输入、输出及运行事件类型位于
`astrbot_plugin.agents`。图片和文件输入使用 HTTP(S) URL 或上传后得到的
`AssetRef`。默认关联同一 UMO 下的当前事件。Host 使用插件身份执行，不继承发送者的管理员权限。也可以传
`source_event=event` 显式指定来源，省略 `umo` 时使用该事件的 UMO。
显式指定的事件须由 Host 提供，且仍处于处理期间。
通过 `conversation_id=cid` 可选择已保存的对话。在后台任务中，Core
可以用已登记的对话 ID 推断 UMO。目标对话和显式传入的 UMO 必须匹配。
调用返回 `AgentRun`，可等待 `result()`、迭代 `events()`，
或者调用 `get_session()`、`cancel()`、`follow_up()` 和 `steer()`。steer 被接收后
返回可等待的消费回执。默认由 Core 投递回复。设置 `send_to_user=False` 时，
通过 `output.ready` 获取准备好的输出。传入的 JSON `metadata` 在该轮事件上
可通过 `event.get_extra("agent_metadata", {})` 读取。Runner 断线后，Host 会清理句柄并取消
该 Runner 提交的未完成 turn。

### 对话与交互

`ctx.conversations` 使用 Core 的对话接口。用
`get_curr_conversation_id(str(event.umo))` 取得选中的对话 ID，
再用 `get_conversation(umo, cid)` 读取对话。返回对象的 `cid` 是对话
ID，`history` 是 JSON 字符串。使用 `append_message(content, cid=cid)`
追加用户消息，使用 `append_plugin_event(event_type, data, cid=cid)` 写入
插件自有事件。用 `Conversation.revision` 作为 `update_conversation()`
的 `expected_revision` 可以检测并发冲突。使用 `fork_conversation()`
从已保存的上下文事件创建分支。需要声明 `conversation.read` 或
`conversation.write`。

`Button`、`ActionRow`、`CallbackAction`、`UrlAction` 位于
`astrbot_plugin.message_components`。用 `@on.button_action("plugin:action")`
接收按钮点击，并通过 `event.get_button_interaction()` 读取数据。SDK
插件可在 `metadata.yaml` 的 `views` 中声明 `name`、`target`、
`version` 和 `actions`，资源入口为 `views/<name>/index.html`。
`event.view_result(name=..., text=..., data=...)` 创建视图，省略 `name`
则替换当前交互视图的数据。用 `@on.ui_action("plugin:action")` 接收
本插件的视图动作，并通过 `event.get_ui_interaction()` 读取快照。
工具可返回带名称的 `ViewResult` 来创建视图。

`await ctx.get_locale()` 按当前消息的配置快照获取 bot 回复语言，后台调用时采用默认配置。
也可指定 UMO。`session.locale` 默认授予，无需在 `metadata.yaml` 中声明。
`hooks.agent_end` 可以接收
`astrbot_plugin.hooks.AgentEnd`，包含结束原因、错误和可空的最终模型响应。
