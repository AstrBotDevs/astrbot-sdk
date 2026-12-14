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
- stdio 使用 UTF-8 JSON Lines，一个 frame 占一行。
- stdout 只允许写协议 frame；插件日志和诊断信息写 stderr。
- WebSocket 实现应将一个 JSON object 放在一个 text message 中，不增加另一套 envelope。

协议包含六类 frame：

| `type` | 方向 | 用途 |
| --- | --- | --- |
| `request` | 双向 | 调用对端公开的方法 |
| `response` | 双向 | 请求正常完成 |
| `yield` | Runner -> Host | handler 暂停并提交一次结果 |
| `ack` | Host -> Runner | 下游 Pipeline 完成，允许 handler 恢复 |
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

`yield` 和 `ack` 不是普通 RPC 的流式响应。它们只用于 Host 发起的
handler invocation。

## 初始化

Runner 启动后不立即导入插件。Host 首先发送：

```json
{
  "type": "request",
  "id": "init-1",
  "method": "initialize",
  "params": {
    "protocol_versions": [1],
    "sdk_api_versions": ">=0.1,<0.3",
    "config": {},
    "capabilities": [
      {"id": "message.receive", "scope": {}}
    ]
  }
}
```

Runner 选择共同支持的协议版本，检查 Core 是否支持自己所需的 SDK API，
再读取 `metadata.yaml` 并检查插件要求的 SDK 包版本。通过后才导入入口、
注入权限并运行启动回调。成功响应示例如下。

```json
{
  "type": "response",
  "id": "init-1",
  "result": {
    "protocol_version": 1,
    "sdk_version": "0.2.0",
    "sdk_api_version": "0.2",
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

### 兼容性与升级顺序

| 字段 | 管理什么 | 何时变化 |
| --- | --- | --- |
| `plugin.schema_version` | 插件清单的格式 | 清单有不兼容的结构变化 |
| `protocol_version` | 帧、请求与应答的约定 | 通信机制发生不兼容变化 |
| `sdk_version` | Runner 实际使用的 SDK 包版本 | 每次 SDK 发版 |
| `sdk_api_version` | Runner 要求的 Host 接口级别，格式为主版本.次版本 | 新 SDK 依赖新的 Core 方法、参数或返回语义 |
| `plugin.version` | 插件自身的版本 | 插件作者发布新版本 |

Core 用 `sdk_api_versions` 声明它能完整支持的接口范围（PEP 440）。Host
在首次连接和每次重连时检查 Runner 的响应，验证通过后才发布注册项。
不支持的接口级别返回 `UNSUPPORTED_SDK_VERSION`，插件要求的包版本不匹配
返回 `UNSUPPORTED_SDK_PACKAGE`。两个版本字段只给了一个或格式不对时
返回 `INVALID_REQUEST`。握手成功仍需单独检查插件授权。

协议 v1 的旧 Host 未提供范围时，Runner 只假定它支持 API 0.1。
旧 Runner 同时省略两个版本字段时，Host 按 API 0.1 校验，包版本显示为未知。
旧 Runner 可能在 Host 校验响应前执行过启动代码。部署时先升级 Core，
再升级依赖新接口的 Runner，最后更新插件的最低 SDK 要求。
仅修复 SDK 内部问题或新增纯本地辅助方法时可保持 API 级别不变。

SDK 0.1.1 将插件的运行时字段对齐为 `PluginInfo.runtime_kind`。为支持两端独立升级，
v1 的 `plugin.inspect` 和插件加载、卸载钩子仍传输 `runtime_mode`。
SDK 解码时将 `isolated` 映射到 `PluginRuntimeKind.SDK`，将 `in_process`
映射到 `PluginRuntimeKind.IN_PROCESS`。插件代码只需读取 `runtime_kind`。

SDK API 0.2 增加了 `message.send` 能力的 `reply` 操作。输入包含当前事件的 `source_token`、编码后的 `message` 消息链和布尔值 `quote`（默认 `false`），不接受 `umo`。Host 只接受当前连接上仍有效的事件引用，发送完成后返回 `null`。缺少授权或引用失效时直接失败，不回退到主动发送。`send` 操作仍用于指定会话。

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

## Invocation 与 `yield`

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

handler 每次 `yield` 时，Runner 递增 invocation 内的 `sequence`：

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

只有收到序号相同的 `ack`，Runner 才请求生成器的下一项。handler 完成后返回：

```json
{"type":"response","id":"call-1","result":null}
```

规则：

- `yield None` 仍产生 `yield` frame，表示只向后继续 Pipeline。
- `Propagation.STOP` 会关闭生成器；Host 不发送 `ack`。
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
