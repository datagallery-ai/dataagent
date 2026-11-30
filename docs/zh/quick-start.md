<a name="_1"></a>

# 完成第一次提问

在 Linux 上启动 DataAgent 并从 Web 工作台完成第一次提问。需要 Git、npm、uv，以及部署环境可以访问的 OpenAI 兼容模型服务。

首次体验只完成下面三步：启动、配置模型、收到第一条回复。Skill、MCP、插件和 SemanticLayer 均按后续任务需要配置。要验证真实数据分析，从[选择案例并准备示例数据](guides/scenarios.md)选择一个完整任务。

Windows 或 macOS 用户可按[手动源码部署 · 1. 准备工具和下载源](guides/deploy-source-manual.md#manual-prerequisites)准备。Server wheel 和 TUI npm 包的获取方式、版本说明和安装步骤见[独立包部署 · 获取制品与确认版本](guides/deploy-packages.md#get-artifacts)。

在 WSL 2 中部署前，先查看[选择安装方式 · WSL 2 资源建议](guides/deploy-source.md#wsl2-sizing)。

<a name="1-linux"></a>

<a name="1-在-linux-部署"></a>

## 1. 在 Linux 部署

```bash
git clone https://gitcode.com/datagallery/dataagent.git
cd dataagent
./deploy.sh
```

按终端提示操作。部署成功后，脚本会打印工作台地址，Web 和 Server 在后台继续运行。环境要求和启停命令见[Linux 一键部署](guides/deploy-source-linux.md)。

<a name="2"></a>

<a name="2-配置模型"></a>

## 2. 配置模型

在仓库根目录的 `.env` 中填写模型名、API 地址和密钥：

```dotenv
LLM_MODEL=your-model-name
LLM_BASE_URL=https://your-openai-compatible-host/v1
LLM_API_KEY=replace-with-your-key
```

运行 `./deploy.sh restart` 使配置生效。配置文件和字段说明见[配置模型并验证首次调用](guides/configuration.md)。

<a name="first-question"></a>

## 3. 跑通第一个问题

打开脚本打印的工作台地址，默认是 [http://127.0.0.1:3000/data-tasks](http://127.0.0.1:3000/data-tasks)，然后发送：

```text
用三句话说明你现在能做什么。
```

收到流式回复表示 Web 已连到 Server，模型也能正常响应。想在终端试用时，运行 `./deploy.sh tui`，继续阅读 [在终端使用 DataAgent](guides/tui.md)。

模型能回复后，可以继续完成 [用自然语言查订单并导出 CSV](guides/sqlite-tutorial.md)，查询样例订单并核验 CSV 产物；再按[选择案例并准备示例数据](guides/scenarios.md)体验主子代理分析。

<a name="next-capability"></a>

## 按任务增加能力

| 下一件事 | 阅读入口 |
| --- | --- |
| 用样例数据跑通查询或主子分析 | [选择案例并准备示例数据](guides/scenarios.md) |
| 安装已有操作说明 | [Skill 安装与使用](guides/skills.md) |
| 启用内置或已有插件 | [插件安装、启用与配置](guides/plugins.md) |
| 连接已有工具服务 | [连接 MCP 服务](guides/integrate/extensions/mcp.md) |
| 修改文件、模型或输入目录 | [配置模型并验证首次调用](guides/configuration.md) |

需要解释多份配置最终怎样生效时，再查[配置加载顺序与覆盖规则](guides/configuration-merge.md)。编写新扩展从[开发者导读：从扩展到源码](../development/index.md)进入。

<a name="_2"></a>

<a name="部署详情"></a>

## 部署详情

- <a name="manual-prerequisites"></a>[手动源码部署 · 1. 准备工具和下载源](guides/deploy-source-manual.md#manual-prerequisites)
- <a name="manual-verification"></a>[手动源码部署 · 5. 验证健康与模型调用](guides/deploy-source-manual.md#manual-verification)
- <a name="connect-source-frontends"></a>连接已有 Server 的 [用 Web 工作台提问 · 只启动 Web 并连接已有 Server](guides/web.md#connect-server)或 [在终端使用 DataAgent · 连接已有 Server](guides/tui.md#connect-server)
- [故障排查](guides/troubleshooting.md)
