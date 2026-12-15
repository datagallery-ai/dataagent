<h1 align="center">DataAgent</h1>

<p align="center">
  <strong>企业级 DataAgent</strong><br />
  用自然语言分析数据，在会话里查看结果、生成的文件和执行记录。
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="docs/zh/getting-started/1.1-quick-start.md"><strong>快速开始</strong></a> ·
  <a href="docs/zh/getting-started/1.2-docs-guide.md"><strong>使用与集成</strong></a> ·
  <a href="docs/zh/development/1.1-developer-guide.md"><strong>开发者文档</strong></a> ·
  <a href="CONTRIBUTING.md"><strong>参与贡献</strong></a> ·
  <a href="https://datagallery.cn/docs"><strong>在线文档</strong></a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-2563eb" alt="Apache 2.0 许可证" /></a>
  <a href="docs/zh/development/1.2-development-setup.md"><img src="https://img.shields.io/badge/Python-3.11--3.12-3776ab?logo=python&amp;logoColor=white" alt="支持 Python 3.11 和 3.12" /></a>
  <a href="docs/zh/getting-started/3.1-installation-options.md"><img src="https://img.shields.io/badge/deployment-self--hosted-15803d" alt="支持自行部署" /></a>
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/PRs-welcome-be185d" alt="欢迎提交合并请求" /></a>
  <br />
  <a href="docs/zh/reference/1.3-http-ag-ui.md"><img src="https://img.shields.io/badge/AG--UI-event%20stream-6f42c1" alt="AG-UI 事件流" /></a>
  <a href="docs/zh/getting-started/4.3-tui.md"><img src="https://img.shields.io/badge/Ink-terminal%20UI-0f766e" alt="基于 Ink 的终端界面" /></a>
</p>

<p align="center">
  <a href="docs/assets/readme/gui-demo.gif"><img src="docs/assets/readme/gui-demo.gif" alt="DataAgent 浅色 Web 工作台演示" width="100%" /></a><br />
  <sub>Web 工作台演示 · <a href="docs/zh/getting-started/4.2-web-workbench.md">Web 工作台指南</a></sub>
</p>

## 核心能力

- **私有化部署与多模型适配。** 在自己的电脑或服务器上运行 DataAgent，通过[服务端配置](docs/zh/getting-started/4.1-configuration.md)设置默认模型和各工具需要的模型。
- **接入数据与业务上下文。** 通过[本地输入目录](docs/zh/data-analysis/1.1-data-sources.md)分析文件，启用 [NL2SQL](examples/nl2sql-entry.yaml)查询数据库，或按需连接外部[语义服务](docs/zh/data-analysis/1.3-semantic-service.md)。
- **复用产物与回查执行过程。** 恢复[会话](docs/zh/administration/2.2-sessions-and-outputs.md)继续追问或查找文件，通过[日志和 Trace](docs/zh/development/2.10-observability.md)查看模型及工具调用。

## 快速开始

在 Linux 上准备 Git、Node.js 22.12+ 和 uv，再从源码启动：

```bash
git clone https://gitcode.com/datagallery/dataagent.git
cd dataagent
./deploy.sh
```

在 DataAgent Home 的 `.env`（默认 `~/.dataagent/.env`）中填写 OpenAI 兼容模型的 `LLM_MODEL`、`LLM_BASE_URL` 和 `LLM_API_KEY`，再运行 `./deploy.sh restart`。打开脚本打印的工作台地址（默认 `http://127.0.0.1:3000/data-tasks`），或运行 `./deploy.sh tui` 在终端开始提问。

使用 `./deploy.sh status` 检查服务状态，使用 `./deploy.sh logs` 查看实时日志。

[Windows 与 macOS 手动部署](docs/zh/getting-started/3.1-installation-options.md) · [获取 Server wheel 和 TUI 安装包](docs/zh/getting-started/3.4-deploy-packages.md#get-artifacts)

## 一条数据任务如何跑完

1. **定义任务。** 围绕服务端已配置的输入和工具，用自然语言描述想分析的问题。
2. **执行分析。** Agent 调用可用工具分析数据，并把生成的文件保存到会话产物目录。
3. **查看与追问。** 打开原会话查看结果、取回文件，或沿着已有对话继续提问。

## 选择使用入口

**Web 工作台**适合日常分析和文件预览，**TUI** 适合在终端或 SSH 环境下操作。两者连接同一个 Server，都可以恢复其中的会话。需要把 Agent 接入自己的应用时，可使用 [REST 与 AG-UI](docs/zh/reference/1.3-http-ag-ui.md)、[A2A](docs/zh/reference/1.4-a2a-integration.md) 或 [Python SDK](docs/zh/reference/1.2-python-sdk.md)。

<p align="center">
  <a href="docs/assets/readme/readme-tui.webp"><img src="docs/assets/readme/readme-tui.webp" alt="DataAgent TUI 在终端显示季度订单分析、写入 CSV 的工具记录和会话状态" width="100%" /></a><br />
  <sub>在终端运行同一份订单分析 · <a href="docs/zh/getting-started/4.3-tui.md">TUI 指南</a></sub>
</p>

## 文档

| 想做什么 | 从这里开始 |
| --- | --- |
| 分析本地文件或查询数据库 | [本地输入目录](docs/zh/data-analysis/1.1-data-sources.md) · [NL2SQL 配置示例](examples/nl2sql-entry.yaml) |
| 恢复对话或找回生成的文件 | [会话与产物](docs/zh/administration/2.2-sessions-and-outputs.md) |
| 接入应用或扩展工具 | [REST 与 AG-UI](docs/zh/reference/1.3-http-ag-ui.md) · [A2A](docs/zh/reference/1.4-a2a-integration.md) · [Python SDK](docs/zh/reference/1.2-python-sdk.md) · [插件与 MCP](docs/zh/reference/2.1-extension-overview.md) |
| 配置模型、服务或排查问题 | [配置](docs/zh/getting-started/4.1-configuration.md) · [安全边界](docs/zh/getting-started/2.4-security.md) · [故障排查](docs/zh/administration/3.1-troubleshooting.md) |
| 开发 DataAgent 或从旧版迁移 | [开发者文档](docs/zh/development/1.1-developer-guide.md) · [旧版 Python Runtime 与 CLI 迁移](docs/zh/administration/2.4-main-legacy-migration.md) |

Server 默认监听 `127.0.0.1`。需要从其他机器访问时，请参考[安全说明](docs/zh/getting-started/2.4-security.md)。

[参与贡献](CONTRIBUTING.md) · [社区与案例](docs/zh/development/3.1-community.md) · [Apache-2.0](LICENSE)
