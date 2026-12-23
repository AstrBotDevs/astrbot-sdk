# 插件元数据 v2

状态：草案。

新版插件继续使用仓库根目录的 `metadata.yaml`，不增加 `manifest.yaml`。v2 在现有插件元数据上增加运行时和 capability 声明。

## 完整示例

```yaml
schema_version: 2

name: astrbot_plugin_greeting
display_name: Greeting
desc: 回复问候并可选使用 LLM
author: Soulter
version: 1.0.0
repo: https://github.com/Soulter/astrbot_plugin_greeting
support_platforms:
  - aiocqhttp
  - telegram

runtime:
  api: sdk
  entrypoint: main:GreetingPlugin

capabilities:
  required:
    - id: message.receive
  optional:
    - id: llm.generate
```

## 版本识别

| 条件 | 加载方式 |
| --- | --- |
| 没有 `schema_version` | SDK Runner 拒绝加载 |
| `schema_version: 2` 且 `runtime.api: sdk` | 新版 SDK 插件 |
| 只有其中一项，或值不受支持 | 拒绝加载 |

SDK 插件的入口只由 `metadata.yaml` 决定。Loader 不扫描 Python 导入、基类或装饰器来猜测类型。

`schema_version` 只表示 `metadata.yaml` 的结构版本，不是插件版本、SDK 版本或 RPC 协议版本。

## 现有字段

v2 保留当前字段及语义：

| 字段 | 必需 | 说明 |
| --- | --- | --- |
| `name` | 是 | 插件包名 |
| `display_name` | 否 | 展示名称 |
| `desc` | 是 | 插件说明 |
| `short_desc` | 否 | 短说明 |
| `author` | 是 | 作者 |
| `version` | 是 | 插件版本 |
| `repo` | 否 | 仓库地址 |
| `astrbot_version` | 否 | 兼容的 AstrBot PEP 440 版本范围 |
| `support_platforms` | 否 | 支持的平台适配器 ID |
| `i18n` | 否 | 国际化元数据 |
| `pages` | 否 | 插件 Pages 元数据 |

插件 ID 继续由 AstrBot 根据 `author` 和 `name` 生成，不新增第二套身份字段。

## `runtime`

| 字段 | 必需 | 说明 |
| --- | --- | --- |
| `api` | 是 | 第一阶段固定为 `sdk` |
| `entrypoint` | 是 | `<module>:<Star 子类>`，模块路径相对插件根目录 |
| `language` | 否 | 插件 Runner 的实现语言：`python`（默认）/ `java` / `go` / `rust` |

例如 `main:GreetingPlugin` 表示导入 `main` 模块中的 `GreetingPlugin`。

`language` 已进入契约以便后续多语言 SDK 横向扩展；当前仅 `python`
有 Runner 实现，声明其他语言的插件在启动时被 Host 以明确错误拒绝，
元数据本身仍可正常解析。

运行模式和 transport 不写入插件元数据：

- SDK 插件由 Core 进程外的 Runner 执行。
- stdio 或 WebSocket 由 Host 按部署方式选择。
- 同一插件代码不能依赖具体 transport。

### 选择 SDK 包版本

Core 为每个本地 Runner 准备 Python 虚拟环境。[自动分组](./plugin-runtime-model.md#本地-runner-分组)的插件共享同一个环境。
默认情况下，Core 在其中安装与自身使用的版本一致的 `astrbot-plugin-sdk`。
如需指定版本，请在插件根目录的 `pyproject.toml` 中将它加入 `[project]` 的 `dependencies` 列表。
例如，包源提供 `0.0.1a1` 时，可以这样固定版本。

```toml
[project]
name = "astrbot-plugin-greeting"
version = "1.0.0"
dependencies = ["astrbot-plugin-sdk==0.0.1a1"]
```

也可以在 `requirements.txt` 中单独写一行 `astrbot-plugin-sdk==0.0.1a1`。
Core 优先读取非空的静态 `project.dependencies` 列表。列表缺失或为空时，
才读取 `requirements.txt`。两份依赖不会合并，动态声明的依赖会被拒绝。
插件虚拟环境不继承 Core 的 `site-packages`。请声明插件直接使用的其他第三方包，
即使 Core 已经安装了它们。包管理器会一并解析并安装间接依赖。
首次创建环境时，请确保本地缓存或可访问的包源能提供所需的包。

外部 WebSocket Runner 由部署方在运行它的 Python 环境中安装所需的 SDK。

本地和外部 Runner 都会在[握手时](./protocol-v1.md#初始化)上报实际加载的 SDK 包版本。
超出 Core 支持的范围时，Core 会记录警告并继续尝试加载。
仅当插件依赖特定版本的 AstrBot 本体时，才需要在清单中填写 `astrbot_version`。

## `capabilities`

```yaml
capabilities:
  required:
    - id: message.send
  optional:
    - id: web.route
      scope:
        paths:
          - /callback
```

每一项使用统一的对象格式：

| 字段 | 必需 | 说明 |
| --- | --- | --- |
| `id` | 是 | [capabilities-v1.md](./capabilities-v1.md) 定义的 capability ID |
| `scope` | 否 | 该 capability 定义的限制条件 |

规则：

- `required` 被拒绝时，插件不能启动。
- `optional` 被拒绝时，插件仍可启动，对应 handler 不注册，相关调用返回 `CapabilityDenied`。
- 同一个 capability ID 不能重复，也不能同时出现在两组中。
- 未声明的 capability 一律不授予。
- capability 和 scope 由 Host 在注册及每次调用时校验。

没有额外 Host 能力需求时，两组可以省略：

```yaml
capabilities: {}
```

## 不放入元数据的内容

- Python 依赖继续由 `requirements.txt` 或项目打包配置声明。
- 用户实际授予的 capability 保存在 Host 配置中，不能由插件仓库写入。
- RPC 协议版本在 Runner 与 Host 握手时协商。
- stdio、WebSocket、进程路径和认证信息属于部署配置。
