# Runner 协议 v1

本文定义 Host 与新版插件 Runner 之间的第一版协议。Host 和 Runner
是同一条双向连接上的两个 Peer。stdio 和 WebSocket 必须复用相同的
frame 与调用语义。

## Frame

每个 frame 是一个 JSON object，必须包含：

```json
{"type":"request","id":"request-id"}
```

- `type`：frame 类型。
- `id`：请求或 invocation ID，非空字符串。
- 单个 frame 最大 8 MiB。
- 独立 stdio 使用 UTF-8 JSON Lines，一个 frame 占一行。
- 本地分组传输先返回一行 `astrbot-stdio-group/1`，再在每行 JSON 前加一位 ASCII 数字区分逻辑连接。
  Host 发送仅含该数字的行表示关闭该连接。槽位在进程存活期间不复用。
  每个逻辑连接单独协商 RPC v1，分别处理授权、请求 ID、取消与 ACK。
- stdout 只允许写协议 frame；插件日志和诊断信息写 stderr。
- WebSocket 实现应将一个 JSON object 放在一个 text message 中，不增加另一套 envelope。

协议包含六类 frame：

| `type` | 方向 | 用途 |
| --- | --- | --- |
| `request` | 双向 | 调用对端公开的方法 |
| `response` | 双向 | 请求正常完成 |
| `yield` | 双向 | 提交处理器结果或流式能力调用的一帧数据 |
| `ack` | 双向 | 消费者确认已处理对应序号的 `yield` 帧 |
| `cancel` | 双向 | 取消对端正在执行的请求或 invocation |
| `error` | 双向 | 请求失败，返回稳定错误码和消息 |

## Peer

每个 Peer 同时维护：

- 本端发出且等待 `response` 或 `error` 的请求；
- 对端发来且正在执行的请求；
- Host 发起的 handler invocation；
- invocation 的 `yield`、`ack` 和取消状态。

收到 `request` 后必须在独立任务中执行 handler，不能阻塞连接的读取循环。
同一个 handler invocation 尚未结束时，Runner 可以调用 Host；Host 处理该
请求时也可以继续接收其他 frame。

请求 ID 在连接内必须唯一。当前实现使用 `host:` 和 `runner:` 前缀区分
发起方，handler invocation 使用 `host-invoke:` 前缀。`response`、`error`
和 `cancel` 必须复用原请求 ID。

Host 发起插件回调时可以在 request 顶层附带 `invocation_id`，由 1 到 64 个
ASCII 字母或数字组成。Core 的调用记录、Trace 和 Runner 的调试日志可用它
关联同一次调用。这个字段不进入插件参数，也不参与路由、鉴权或帧匹配。

处理器生成器和流式能力调用通过 `yield` 逐项传递数据，消费者继续读取时发送对应序号的 `ack`。
Host 单独发送首帧。以下调用中，Runner 默认在 `capability.invoke` 的 `params` 中
声明 `pipelined: true`，Host 收到首帧确认后才允许多帧在途。

| 调用 | 首帧确认后 | 第二帧及后续确认后 |
| --- | --- | --- |
| 模型输出 `llm.generate / generate_stream` | 8 帧，32 KiB | 8 帧，32 KiB |
| 观察模型输出 `llm.observe / stream_chunks` | 8 帧，32 KiB | 8 帧，32 KiB |
| Agent 事件 `agent.run / events` | 16 帧，32 KiB | 128 帧，256 KiB |

未确认帧的数量或总大小达到任一阈值时，Host 暂停读取。最后一帧可越过字节阈值，
仍受单帧大小限制。每帧独立编号，完成前须收到全部确认。未声明 `pipelined` 的调用、
历史读取和插件处理器的 `yield` 仍逐帧等待确认。

Runner 在 `agent.run / events` 请求的 `input` 中还会设置 `batch_deltas: true`。
首个事件单独发送。回合结束后，Host 可以把相邻的短正文和推理增量按原始顺序打包，
每帧最多 64 个事件。`run.events()` 仍逐个产出事件。消费完整批后确认一次，
提前关闭时取消剩余事件的传输。单事件帧与批量帧可以交替出现。

## 初始化

Runner 导入插件前，Host 先发送 `initialize` 请求。

```json
{
  "type": "request",
  "id": "init-1",
  "method": "initialize",
  "params": {
    "protocol_versions": [1],
    "sdk_versions": ">=0.0.1a1,<1.0",
    "config": {},
    "capabilities": [
      {"id": "message.receive", "scope": {}}
    ]
  }
}
```

Runner 选择双方支持的 RPC 协议版本，并检查实际加载的 `astrbot-plugin-sdk` 版本
是否在 Core 声明的 `sdk_versions` 范围内。超出范围时，系统会记录警告并继续尝试加载插件。
Runner 在成功响应的 `sdk_version` 字段中上报实际加载的包版本。

```json
{
  "type": "response",
  "id": "init-1",
  "result": {
    "protocol_version": 1,
    "sdk_version": "0.0.1a1",
    "plugin": {
      "id": "astrbot/astrbot_plugin_example",
      "name": "astrbot_plugin_example",
      "version": "1.0.0",
      "schema_version": 2
    },
    "handlers": [],
    "capabilities": ["message.receive"]
  }
}
```

### 版本兼容性

| 字段 | 管理什么 | 何时变化 |
| --- | --- | --- |
| `plugin.schema_version` | 插件清单的格式 | 清单有不兼容的结构变化 |
| `protocol_version` | 帧、请求与应答的约定 | 通信机制发生不兼容变化 |
| `sdk_version` | Runner 实际使用的 SDK 包版本 | 每次 SDK 发版 |
| `plugin.version` | 插件自身的版本 | 插件作者发布新版本 |

`initialize` 请求必须提供 `protocol_versions` 和非空的 PEP 440 包版本范围
`sdk_versions`，响应必须提供 `protocol_version` 和 `sdk_version`。
握手缺少必填版本字段、格式无效或双方没有共同的 RPC 协议版本时，
握手以 `INVALID_REQUEST` 失败。Host 在首次连接和每次重连时校验响应。
使用旧握手格式的 Host 和 Runner 需要一起更新。

Core 当前建议使用 `>=0.0.1a1,<1.0`。如需指定 SDK 包版本，请在[插件依赖](./metadata-v2.md#选择-sdk-包版本)中声明。
即使握手成功，也需要单独检查插件授权，并确认插件所用的接口可用。

SDK 通过 `PluginInfo.runtime_kind` 暴露插件运行时类型。为支持两端独立升级，
v1 的 `plugin.inspect` 和插件加载、卸载钩子仍传输 `runtime_mode`。
SDK 解码时将 `isolated` 映射到 `PluginRuntimeKind.SDK`，将 `in_process`
映射到 `PluginRuntimeKind.IN_PROCESS`。插件代码只需读取 `runtime_kind`。

`message.send` 能力的 `reply` 操作用于回复当前消息。输入包含当前事件的 `source_token`、编码后的 `message` 消息链和布尔值 `quote`（默认 `false`），不接受 `umo`。Host 只接受当前连接上仍有效的事件引用，发送完成后返回 `null`。缺少授权或引用失效时直接失败，不回退到主动发送。`send` 操作仍用于指定会话。

### LLM 请求 Hook

Host 调用 `hook.llm_request` 时只下发本次 Hook 的 `request_id`、当前 `input: Message`、`model`、`provider_id`、`context_count`、`has_prompt` 和 `input_extra_count`。
最后两个字段标识提示词和附加内容在当前输入中的位置。输入和历史中的媒体只传 `AssetRef`。

Runner 用 `llm.observe` 按需读取此请求，两个操作均需传入 `request_id`。

- `get_system_prompt` 默认返回字符串。带 `sections: true` 时需额外具备 `llm.modify`，返回有序的 `[name | null, text, is_plugin]` 列表。仅调用方自己的指令段有名称。Runner 在本地应用待提交的指令段操作，并在每个非首位插件段前插入两个换行符。
- `get_contexts` 接收从最旧一条起算的绝对下标 `start` 和条数 `limit`，按序流式返回 `list[Message]`。单条消息超出帧限制时，Host 改为分段发送 `{"fragment": "...", "final": false}`，最后一段标记 `final: true`。Runner 拼接片段后按 JSON 解码一条协议消息。提前结束迭代时关闭流。

Hook 正常结束后，Runner 通过 `writes` 按顺序返回操作。所有写操作都需要 `llm.modify`。Host 在整批校验成功后才应用修改。

- 系统指令段操作为 `{"op": "set_system_section", "name": "style", "value": "…"}` 和 `{"op": "remove_system_section", "name": "style"}`。Host 从连接绑定插件身份，拒绝额外字段，每批至多 128 次段操作。
- `set_provider` 带 `provider_id` 和 `model`，其余操作 `set_model`、`set_prompt`、`append_user_content`、`append_context` 均带 `value`。追加内容和消息分别使用协议中的内容段和 `Message` 编码。

### 工具调用前 Hook

Host 向 `hook.tool_call` 发送 `name`、`description` 和 `args` 的只读快照。Runner 返回空的 `writes` 列表。Host 丢弃该阶段的所有工具参数写操作，包括已授予 `llm.modify` 的 Runner 发来的操作。

### LLM 流式输出 Hook

Runner 在 `hook.llm_chunk` 的注册信息中发送 `details.batching`，直接调用 `llm.generate / generate_stream` 时发送 `input.batching`。两个字段均可取 `light`、`moderate`（默认）或 `heavy`。Host 按[所选档位](./plugin-api-v1.md#观察模型流式输出)合并相邻增量，Runner 收到后直接交付，不再等待。流控窗口保持不变。

Host 对每个观察者调用一次 `invoke_hook`，阶段为 `llm_chunk`，事件快照随调用发送一次。
Runner 使用载荷中的 `stream_id` 发起 `llm.observe` 的 `stream_chunks` 调用，
依次将每个 `ChatChunk` 交给插件处理。回调返回 `None`，Runner 不回写事件附加字段或模型修改。
回调失败或取消时，Runner 关闭本次观察流。

## Runner 调用 Host

Runner 中的类型化 `ctx.*` 服务通过普通双向 RPC 调用 Host。SDK 内部使用：

```json
{
  "type": "request",
  "id": "runner:rpc-1",
  "method": "capability.invoke",
  "params": {
    "capability": "llm.generate",
    "operation": "generate",
    "input": {
      "prompt": "hello"
    }
  }
}
```

Host 正常完成后返回：

```json
{
  "type": "response",
  "id": "runner:rpc-1",
  "result": {
    "text": "hello"
  }
}
```

规则：

- `capability.invoke` 是 SDK 内部方法，不作为插件公开 API。
- 插件调用类型化的 `ctx.llm`、`ctx.messages` 等服务。
- 在活动事件中，使用媒体的普通和流式调用会在 `params.input` 顶层携带 `media_source_token`。Host 用它查找本次调用的事件媒体。回复目标 `source_token` 和 Agent 的 `source_event_id` 仍由各自的服务选择。
- `capability` 是授权单位；`operation` 只选择该能力下的具体操作。
- Frame 不携带 `plugin_id`。Host 根据连接确定插件身份。
- Host 使用 `metadata.yaml` 声明、用户授权和当前 scope 的交集鉴权。
- Runner 的本地 capability 检查只用于尽早报错，Host 每次调用仍需鉴权。

handler 中调用 Host 不会破坏 `yield`：

```text
Host                         Runner
 | request invoke(call-1)      |
 | --------------------------> |
 |      request capability(r1) |
 | <-------------------------- |
 | response capability(r1)     |
 | --------------------------> |
 |      yield(call-1, seq=1)   |
 | <-------------------------- |
 | ack(call-1, seq=1)          |
 | --------------------------> |
```

### 独立 Agent

下列操作均由 `agent.run` 授权。Host 按 Runner 连接管理 Agent 和 turn 句柄。

| 操作 | 输入 | 返回 |
| --- | --- | --- |
| `create` | `provider_id`、`system_prompt`、`tools`、`persistent`、`max_steps`，以及供选择 Provider 使用的可空 `umo` | `{agent_id, conversation_id}`，临时对话的 `conversation_id` 为 `null` |
| `run_created_turn` | `agent_id` 和 `input_message` | `run_id` 字符串，供 `events`、`result`、`follow_up` 等操作使用 |
| `close` | `agent_id` | `null` |

`tools` 是有序列表。字符串指本插件已注册且启用的工具名。私有工具传输
`{definition, handler_id}`，其中 `definition` 是编码后的 `ToolDefinition`。
Host 通过 `invoke_tool` 回调相同 Runner，私有工具不进入全局工具表。
Runner 在创建失败或关闭 Agent 时移除对应的私有回调。

## 插件资源

Host 能直接读取插件目录时，`PluginClient` 在初始化时发送 `remote=false`。
Runner 启动时不扫描 Skill 或 View。没有本地目录的 Host 发送 `remote=true`。
旧 Host 未发送该字段时，Runner 按本地方式处理。

### Skill

在 `metadata.yaml` 的 `capabilities.required` 或 `capabilities.optional` 中声明
`id: skill.provide`。仅当远端插件声明且获得这项授权后，Runner 才在初始化响应的
`skills` 数组中公布文件清单。未提供该字段视为空数组。重连时重新获取清单。

- 每个 Skill 使用 `skills/<name>/SKILL.md`。若存在 `skills/SKILL.md`，
  整个 `skills/` 目录作为一个 Skill，使用插件的 `metadata.name`。兼容小写 `skill.md`。
- 名称最多 64 个字符，允许字母、数字、下划线、连字符和点，首尾不能是点。
  Runner 从入口文件前 64 KiB 的 YAML 头中提取 `description` 字符串，
  去掉反引号、合并空白并限制为单行 1024 个 Unicode 字符。缺少有效描述时使用空字符串。
- 每个 Skill 描述符包含 `name`、`description`、`size`、`digest` 和 `files`。
  `size` 为全部文件的字节数之和。每个文件包含相对路径 `path`、字节数 `size`
  和文件原始内容的 `digest`。摘要写作 `sha256:` 加 64 个小写十六进制字符。
- 目录摘要的输入是按路径排序的 `[[path, size, digest], ...]`，
  使用无多余空格的 UTF-8 JSON 编码，保留非 ASCII 字符。
- 每个插件最多 64 个 Skill，单个最大 32 MiB，合计最大 128 MiB。
  完整的 `skills` 数组按上述 JSON 编码后最多 128 KiB。

Host 通过 `client.invoke_skill(name, path)` 读取清单中的单个文件。
对应的 `invoke` 参数为 `{"skill":{"name":"demo","path":"SKILL.md"}}`。
Runner 先发送含 `size` 和 `content_type` 的 `info`，随后按 `chunk` 分块发送文件。
每一帧都等待确认，取消时沿用现有流协议。

### View

Host 请求 `client.invoke_views("manifest", digests=True)` 时，
Runner 才为页面文件计算摘要。在原有的 `info.pages[].files[]` 条目中增加
`digest`，并在 `info.icons` 中按页面名称列出声明的图标描述符。
页面文件路径相对页面根目录，图标路径相对插件根目录。
图标支持 PNG、WebP 和 SVG，最大 512 KiB。页面文件最大 32 MiB，
页面文件和图标按摘要去重后合计最多 256 MiB。页面文件和图标合计最多 8192 个，
包含翻译的完整 View 清单最多 4 MiB。省略 `digests` 时保留原有清单格式。

使用 `read` 或 `icon` 操作按需读取文件。Host 应在使用远端文件前核对大小和摘要。
Skill 与 View 都使用以 `/` 分隔的相对路径，拒绝路径穿越、符号链接、
Windows 保留名称以及大小写或 Unicode 规范化后冲突的路径。

## 本地文件传输

Host 启动本地 Runner 时可以通过 `ASTRBOT_SDK_TRANSFER_DIR` 指定本次进程独有的交换目录。
只有双方都支持文件交接时才使用该目录。Host 为每次传输生成一个随机文件名
（32 位小写十六进制字符加 `.part`），通过 `file_ticket` 发给 Runner。
双方都只在本地已知的目录下解析这个文件名。RPC 继续负责权限、配额、提交和取消。

- 上传附件时，Runner 可在 `upload_begin` 或 `upload_begin_scoped` 中携带 `local_file=true`。
  收到票据后，Runner 将内容写入新文件，再调用 `upload_commit`。Host 校验大小并保存独立副本。
  没有票据时继续使用 `upload_chunk`。小文件仍可直接内联上传。
- 下载时，Runner 可在 `stat` 请求中携带 `local_file=true`。Host 可以返回一个独立副本的票据。
  Runner 领取副本后由插件负责删除。没有票据时继续使用分块 `read`。
- Web 请求可包含 `file_ticket`。文件响应采用本地交接时，首帧同时返回 `info` 和
  `local_file=true`，随后结束。动态流、超过 50 MiB 的文件和远端响应继续按原协议传输。
- View 通过清单声明可访问的页面。Host 可以在本地安装目录中直接读取页面资源，
  远端继续使用 `views.read`。静态资源不占用插件的附件配额。

同组插件共享进程和系统文件权限。票据用于限定一次 RPC 的文件交接范围，无法隔离同进程内的插件。

## Invocation、`return` 与 `yield`

Host 使用一个 ID 发起调用：

```json
{
  "type": "request",
  "id": "call-1",
  "method": "invoke",
  "params": {
    "handler_id": "hello",
    "args": [],
    "kwargs": {}
  }
}
```

普通协程的返回值随终止响应一起发送，Host 交付一次结果，无需发送 `ack`。
例如，处理器返回 `None` 或执行到函数末尾时，Runner 发送以下响应。

```json
{"type":"response","id":"call-1","result":{"return":null}}
```

异步生成器每次 `yield` 时，Runner 递增本次调用的 `sequence`。

```json
{
  "type": "yield",
  "id": "call-1",
  "sequence": 1,
  "result": {
    "type": "message",
    "propagation": "continue",
    "message": [{"type": "Plain", "text": "hello"}],
    "quote": false
  }
}
```

Runner 此时暂停生成器。Host 完成对应的下游 Pipeline 后发送：

```json
{"type":"ack","id":"call-1","sequence":1}
```

只有收到序号相同的 `ack`，Runner 才请求生成器的下一项。生成器结束时发送以下响应，
其中 `result: null` 表示没有更多结果，Host 不再交付额外的 `None`。

```json
{"type":"response","id":"call-1","result":null}
```

规则：

- `yield None` 仍产生 `yield` frame，表示只向后继续 Pipeline。
- 返回值与 `event_extra` 合并编码超限时，Runner 在写出任何字节前改用 `yield` 发送
  已有结果，收到 `ack` 后通过终止响应发送附加字段。处理器只执行一次。
- `Propagation.STOP` 始终使用最后一个 `yield` 结束调用，Host 不发送 `ack`。
- 事件附加字段的写入通过终止 frame 的可选 `event_extra` 对象回传。普通
  handler、hook 和工具使用成功 response，停止传播的 handler 使用最后一个
  yield。字段只包含通过 `set_extra()` 写入的键。
- sequence 从 `1` 开始，必须严格递增。
- Host 放弃消费 invocation 时发送 `cancel`。
- 连接断开时 Runner 取消所有未完成 invocation。

## 服务和消息事件

`initialize` 可带 `astrbot_version`。响应的 `services` 是服务名到方法名列表的映射，
`components` 按组件列出所需的字段、插件 ID 和服务 ID。Host 验证权限后统一发布。
`service.call` 的 `require` 返回带注册代次的描述；`call` 时 Host 再检查代次和方法。
Host 用 `invoke_service` 将参数或组件通知送至 Runner。两端复用协议值编码，无需插件自行转换。

协议 v1 的事件仍按平铺字段传输。SDK 从 `message_ref.id`、`message`、`sender`、`timestamp` 等字段构造
`event.message`，从 `platform_id` 和 `platform_type` 构造 `event.platform`。如果旧 Host 省略
`platform_id` 或 `message_type`，Runner 使用 `umo` 中的相应值。

当 Core 处理后的正文超过 32 个字符，且与顶层 `Plain` 段拼接的文本完全相同时，Host 省略
`message_str`。字段缺失或为 `null` 时，`event.get_message_str()` 从消息链读取正文。空字符串原样保留。

`Reply` 可附带 `chain` 数组，缺少时按空数组处理。Host 在入站引用和转发中跳过循环引用，
超过 8 层的部分省略。SDK 编解码拒绝超过 32 层的嵌套消息段。

## DTO

协议只传 JSON DTO，不传 pickle、Python module、Host 对象或平台对象。

- `MessageEvent`、`MessageChain` 使用带 `$type` 的 SDK value envelope。
- `MessageEvent` 的 `extra` 字段携带派发时的公开附加字段，值是普通 JSON。
- 消息段使用现有名称，如 `Plain`、`At`、`Reply`、`Image`、`Record`。
- 未知入站消息段使用 `UnknownSegment`，不能用于出站结果。
- 媒体跨进程只接受公开 URL 或 `AssetRef`。
- Runner 本地 `Path` 和 `bytes` 必须先通过资产服务上传；资产服务实现前直接拒绝序列化。

## 错误

```json
{
  "type": "error",
  "id": "call-1",
  "code": "INVALID_REQUEST",
  "message": "handler_id must be a non-empty string"
}
```

- `code` 是稳定的程序判断字段。
- `message` 用于日志和诊断，不作为程序分支条件。
- Host 将 Runner 错误映射为 `RemotePluginError`。
- Runner 将 Host 错误映射为 `RemoteHostError`，类型化服务再映射为对应的
  SDK 公共异常。
- Python `asyncio.CancelledError` 在 Runner 内保持取消语义，对 Host 表示为 `CANCELLED`。
