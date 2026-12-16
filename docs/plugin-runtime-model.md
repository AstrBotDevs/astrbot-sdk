# AstrBot Plugin SDK 运行模型

AstrBot 的 SDK Bridge 使用独立 Runner 执行声明了 `schema_version: 2` 和
`runtime.api: sdk` 的插件。插件继承 `astrbot_sdk.Star`，仅依赖 SDK
公开接口。使用 `astrbot.api` 的插件由 AstrBot 自带的进程内加载器运行。

```text
AstrBot Core ←→ SDK Bridge ←→ stdio / WebSocket ←→ Plugin Runner
```

Runner 读取并校验 `metadata.yaml`，注册 SDK handler，通过握手向 Host 报告
插件身份和 handler 元数据。Host 把 handler 接入消息管线。元数据缺失或无效时，
Runner 报错。参见 [metadata-v2.md](./metadata-v2.md)。

SDK 用类型化接口发送 capability 请求。Host 将授权绑定到 Runner 连接，
并在执行 RPC 前检查请求所需的 capability。能力范围仅涵盖 Host 提供的服务，
进程对本机文件系统和网络的访问由部署环境控制。参见
[capabilities-v1.md](./capabilities-v1.md)。

## 两种运行时如何接入 Core

`PluginManager` 根据插件声明选择运行时，管理加载顺序、启停和重载。两种运行时共用 Core 的处理器、工具和服务注册表。

| 环节 | 进程内插件 | SDK 插件 |
| --- | --- | --- |
| Core 和 SDK 的 `runtime_kind` | `PluginRuntimeKind.IN_PROCESS`（`"in_process"`） | `PluginRuntimeKind.SDK`（`"sdk"`） |
| Python 环境 | 与 Core 共用 | 每个本地插件使用[独立虚拟环境](./metadata-v2.md#选择-sdk-包版本)，外部 Runner 由部署方管理 |
| 注册指令 | Core 读取 Python 方法签名 | Runner 在握手中声明路径、参数、默认值和过滤条件 |
| 匹配消息 | Core 检查过滤条件并转换指令参数 | 同一套 Core 过滤器和参数转换逻辑，匹配后才发 RPC |
| 执行处理器 | Core 调用插件方法 | Bridge 发送事件快照，Runner 执行方法并返回结果 |
| Hook 与工具超时 | 由 Core 调用方控制 | 沿用 Core 的超时策略，调用取消会传给 Runner |
| 提供服务 | 从协议和实现中取得异步方法 | Bridge 将声明的方法绑定到 Runner RPC |

`ctx.plugin`、`ctx.plugins.get()`、`ctx.plugins.list()` 和 `plugin_loaded`、`plugin_unloaded` 钩子都使用 `PluginInfo`。它的 `runtime_kind` 与 Core 的 `StarMetadata.runtime_kind` 使用相同的枚举名和取值。本地 stdio Runner 和远程 WebSocket Runner 均为 `PluginRuntimeKind.SDK`。

```python
from astrbot_sdk.context import PluginRuntimeKind

is_sdk = ctx.plugin.runtime_kind is PluginRuntimeKind.SDK
```

从早期开发版迁移时，请将 `info.runtime_mode` 改为 `info.runtime_kind`，将 `RuntimeMode.ISOLATED` 改为 `PluginRuntimeKind.SDK`，将 `RuntimeMode.IN_PROCESS` 改为 `PluginRuntimeKind.IN_PROCESS`。请从 `metadata.yaml` 的 `runtime` 中删除 SDK 版本声明。如需指定版本，请在[插件依赖](./metadata-v2.md#选择-sdk-包版本)中声明。

Core 通过处理器的注册信息确定所属插件，包括交互卡片的归属。服务注册表统一检查服务归属、重复注册和异步方法。插件卸载后，之前获取的服务句柄失效。重新加载后需要重新获取句柄。

## 观察插件运行情况

在 AstrBot 的**插件 → 已安装 → 插件详情 → 信息**查看运行时长、调用计数、耗时最长的五个进行中调用以及最近一次错误。SDK 插件还显示最近成功握手的版本、连接方式、心跳和自动恢复情况。外部 Runner 由部署方启动，断开后 Core 等待它重新连接。

一次处理器调用从进入到退出计一次，包括生成器暂停等待下游的时间。回调抛出的异常记为失败，取消和提前关闭单独计数。自动重连保留计数，重载插件后重新统计。调用 ID 可与 Core 日志、处理器 Trace 和 Runner 的调试日志核对。状态查询只读取 Core 快照，不触发插件调用。

## Transport 与协议

stdio 和 WebSocket 是同一套 RPC 协议的两种 transport。插件 API、消息结构和调用语义不能因 transport 改变。

已实现的第一版 frame 和调用流程见 [protocol-v1.md](./protocol-v1.md)。

```text
Plugin API <-> RPC Protocol <-> stdio | WebSocket <-> Host
```

协议至少需要支持：

- 握手和协议版本协商；
- 连接绑定的插件身份与授权上下文；
- 请求、响应和稳定错误码；
- 事件推送；
- 流式数据；
- 调用取消和超时；
- `yield` 的暂停与恢复。

stdio 主要用于 Host 启动的本地插件进程。WebSocket 可用于独立启动或远程连接的 Runner。认证方式可以不同，RPC 语义必须一致。

## `yield` 与 Pipeline

`yield` 是插件参与 AstrBot Pipeline 洋葱模型的控制点，不只是发送多条消息的语法。

非隔离运行时，插件每次 `yield` 后，控制权进入后续 Pipeline；后续阶段执行完成后，再从插件生成器的 `yield` 之后继续。

隔离运行必须保留相同语义：

```text
Host 启动一次插件调用
  -> Runner 启动插件异步生成器
  -> 插件 yield
  -> Runner 把 yield 值发送给 Host
  -> Host 更新 event/result 并执行后续 Pipeline
  -> Host 向 Runner 确认本次 yield 已完成
  -> Runner 恢复插件生成器
```

每次插件调用都需要独立的调用 ID。每次 `yield` 需要递增序号，Host 必须完成对应的下游 Pipeline 后才能确认。Runner 收到确认前不能继续执行生成器。

基本语义：

- `yield result`：提交结果，并把控制权交给后续 Pipeline；消息事件通常使用 `yield event.chain_result(...)`。
- `await event.reply(...)` 会立即发送，要求 `message.send` 授权，调用结束后处理器继续执行。
- `yield` 或 `yield None`：不提交结果，只把控制权交给后续 Pipeline。
- 插件停止、Host 取消、超时和异常必须跨 transport 传播。
- 连接断开后，未完成的生成器必须被取消，不能静默继续运行。

新版 SDK 保留 `yield` 作为 Pipeline handler 的主要写法。
