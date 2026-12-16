# AstrBot 新 SDK 测试环境搭建指南（内部测试版）

> 面向团队同步测试与交接。当前为开发分支状态，**不要用于生产环境**。
> 建议在独立的测试目录/测试机上进行，或先备份 `data/` 目录。

## 1. 架构一句话

Core 通过 **SDK Bridge** 把插件放到独立的 **Runner 子进程**里运行，插件与 Core
之间通过 JSON-RPC（stdio 或 WebSocket）通信。每个 SDK 插件一个进程，崩溃不连坐。
现有 `astrbot.api` 插件继续由 AstrBot 在进程内加载。

```
┌─────────────┐   stdio / WebSocket   ┌──────────────────┐
│  AstrBot    │ ◄──── JSON-RPC ────►  │  Plugin Runner    │
│  Core       │   (capabilities)      │  (每插件一进程)    │
└─────────────┘                       └──────────────────┘
```

## 2. 涉及仓库与分支

| 仓库 | 分支 | 说明 |
|---|---|---|
| [AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) | `codex/sdk-plugin-bridge` | Core 侧：SDK Bridge |
| [AstrBotDevs/astrbot-sdk](https://github.com/AstrBotDevs/astrbot-sdk) | `main` | 新 SDK 包（`astrbot_sdk`） |

## 3. 环境要求

- Python **3.12+**（推荐用 [uv](https://docs.astral.sh/uv/) 管理）
- uv（`curl -LsSf https://astral.sh/uv/install.sh | sh`，或 `pip install uv`）
- 可选：Node.js 18+ 与 pnpm（需要开发 WebUI 时）

> 插件虚拟环境的依赖安装由 Core venv 里的 `uv` Python 包完成（`uv sync` 会自动带上），
> 失败时回退 stdlib pip。不强制要求系统 PATH 上有 uv 二进制。

## 4. 搭建步骤

```bash
# 1) Core
git clone https://github.com/AstrBotDevs/AstrBot.git
cd AstrBot
git checkout codex/sdk-plugin-bridge

# 2) SDK 包（放到 packages/astrbot-sdk-new，该目录被 gitignore）
mkdir -p packages
git clone https://github.com/AstrBotDevs/astrbot-sdk.git packages/astrbot-sdk-new
# 默认 main 分支即可

# 3) 安装依赖 + 以 editable 方式安装 SDK
uv sync
uv pip install -e packages/astrbot-sdk-new

# 4) 启动
uv run --no-sync main.py
```

`--no-sync` 可防止启动时将本地 SDK 换回 Core 锁定的版本。加载示例插件后，在插件详情的“信息”页查看运行方式和 Runner 版本。插件代码可以通过 `ctx.plugin.runtime_kind` 检查运行时。

### 可选：WebUI

```bash
cd dashboard
pnpm install   # 首次
pnpm dev       # http://localhost:3000
```


## 5. 验证：跑通一个 SDK 插件

```bash
# 把示例插件复制到插件目录
cp -r packages/astrbot-sdk-new/examples/hello data/plugins/astrbot_sdk_hello
```

重启 Core（或在 WebUI 重载插件），WebChat 里发送：

```
/hello
```

应收到 `Hello, <你的名字>!`。

SDK 插件的判定依据是 `metadata.yaml`：

```yaml
schema_version: 2
runtime:
  api: sdk
  entrypoint: main:HelloPlugin
  sdk_version: ">=0.0.1a1,<1.0"
```

## 6. 插件依赖隔离（per-plugin venv）

本地 Runner 默认使用 Core 环境中的 SDK。`runtime.sdk_version` 只声明建议范围。
如需[固定 SDK 包版本](./metadata-v2.md#选择-sdk-包版本)，请在插件的依赖文件中声明，
并确保包源可提供该版本。

Core 为有依赖的插件在 `data/plugin_venvs/<插件目录名>/<指纹>` 下准备虚拟环境。
依赖指纹不变时会复用已有环境。需要镜像源时，设置 `UV_INDEX_URL` 或
`PIP_INDEX_URL` 环境变量后重启 Core。

## 7. 外部 Runner（可选：插件跑在另一台机器）

插件进程也可以不在本机，通过 WebSocket 拨入 Core。Core 侧配置
`data/config/sdk_bridge_external.json`：

```json
{
  "listen": "127.0.0.1:6195",
  "plugins": [
    {
      "name": "my_plugin",
      "plugin_id": "xxx",
      "token": "...",
      "capabilities": [],
      "config_schema_path": "plugin_schemas/my_plugin/_conf_schema.json"
    }
  ]
}
```

`config_schema_path` 为可选字段，从 Host 的 `data/config/` 解析。用户填写的配置
存放在 `data/config/my_plugin_config.json`。如果登记文件已有内联 `config`，Host
会在独立值文件尚未建立时导入一次。之后以独立值文件为准。

适合验证"Core 与插件不同机部署"的场景。一般用不到，可跳过。

## 8. 常见问题

| 现象 | 排查 |
|---|---|
| SDK 包版本警告 | 系统会继续尝试加载。对照插件详情中的 Runner 实际版本、Core 建议范围和插件的 `runtime.sdk_version` 检查兼容性 |
| 握手版本校验失败 | 检查[必填版本字段](./protocol-v1.md#版本兼容性)及格式，并确认双方支持同一 RPC 协议版本 |
| `initialize plugin metadata is invalid` | 检查 Runner 返回的插件 ID、名称、版本和清单格式版本 |
| 插件加载后未出现在列表 | 看 Core 日志 `Failed to load SDK plugin ...`，把 traceback 贴出来 |
| 依赖装不上 / 建 venv 失败 | 检查网络与 `UV_INDEX_URL`；检查 `data/plugin_venvs/<插件目录名>` 后重载 |
| 禁用插件重启后又自动启用 | 早期 bug 已修；如复现请反馈 |

日志关键词：`sdk_bridge`、`Plugin Runner`。

## 9. 反馈方式

反馈时请带上：

1. 插件名 + 来源（链接）
2. Runner 连接方式（stdio / WebSocket）
3. Core 日志中相关 traceback（`Failed to load ...` 或 `Star sdk_bridge... handle error`）
4. 复现步骤（发了什么指令/点了什么）

## 10. 测试清单（建议）

- [ ] hello 示例插件：`/hello` 正常回复
- [ ] 插件禁用 → 重启 → 仍是禁用
- [ ] 插件卡片显示 icon / 描述 / tool 列表 / 配置页
- [ ] 有 views 的插件（如 meme_manager）：页面能打开、资源加载正常
- [ ] 插件带 `requirements.txt`：自动建 venv，依赖生效
- [ ] 隔离插件崩溃（如手动制造异常）：Core 与其他插件不受影响
