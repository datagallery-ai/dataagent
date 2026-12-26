# de-agent CodeAgent Plugin

`de-agent` 是面向数据仓库/特征开发场景的 CodeAgent 插件：从用户需求出发，完成元数据召回、历史 SQL 参考、NL2SQL、SQL 静态检查、质量评审和交付门禁。

## 功能概览

- **意图识别与主提示词**：识别数仓/特征开发任务，注入专用工作流。
- **元数据召回**：按原始问题预召回候选表，再补充 schema、Join、UDF 证据。
- **历史 SQL 召回**：从本地历史 SQL 语料中检索相似实现（默认关闭，启用前需准备语料）。
- **NL2SQL**：子代理按 JSON 契约产出 INSERT，避免主 Agent 手写。
- **加列（修改已有特征表）**：对已有表执行 `ALTER TABLE ADD COLUMNS`，并按最小变更原则同步修改 INSERT。
- **SQL 校验**：DDL/INSERT 静态检查、词根校验、质量评审（静态 + 语义）。
- **DataOps 试算**：临时表试算与数据质量校验，默认开启。无服务的离线环境请设置 `DATAOPS_ENABLED=false`。
- **交付门禁**：Stop Hook 检查成对 SQL、delivery PASS、质量评审和 DataOps 预算。
- **人工确认**：交互模式在写 DDL/INSERT 前询问指标口径、空值、分区、枚举等业务语义。
- **任务隔离**：同一对话里的多个 SQL 任务各自使用独立的任务目录和状态。
- **任务短标题**：目录名由时间戳 + 主 Agent 生成的 10–20 字短标题组成，避免冗长命令词。

## 环境要求（任何一项不具备，向用户反馈并中止安装）

- CodeAgent CLI（Linux / macOS / Windows）
- Node.js：CodeAgent 自带并在启动时加入 PATH，用于跨平台启动 Python
- 能访问语义服务。启动 CodeAgent 前设置 `SEMANTIC_BASE_URL`，示例中的 `<...>` 需替换为实际值。

支持矩阵：

| 平台 | 状态 | 说明 |
| :--- | :--- | :--- |
| Linux | ✅ | README 的 bash 命令可直接使用 |
| macOS | ✅ | 与 Linux 相同，使用 bash/zsh |
| Windows CMD / PowerShell | ✅ | 使用下文的 PowerShell 命令；MCP/Hook 通过 `node scripts/run_with_python.js` 启动 |
| WSL | ✅ | 按 Linux 步骤执行 |

## 从安装包安装

安装包中已内置依赖环境（不含CodeAgent），解压安装包后，直接执行install-xxx 脚本安装即可。例如在Windows上，直接执行 install-windows.bat脚本即可安装。

## 从源代码安装

从仓库根目录进入插件目录。

```bash
cd dataagent/plugins_3rd/opencode/de-agent
```

### 0. 准备 Python 环境

若已有Python >= 3.11，直接创建虚拟python环境并安装 `<插件目录>/requirements.txt`，设置DE_AGENT_PYTHON环境变量为对应虚拟环境的python。

若没有Python >= 3.11，则按以下步骤执行。

**Linux / macOS**

```bash
curl -LsSf "<受信任的 uv 安装脚本地址>" | sh
uv python install 3.11
uv venv --python 3.11
uv pip install --python .venv/bin/python -r <插件目录>/requirements.txt
export DE_AGENT_PYTHON="$PWD/.venv/bin/python"
```

**Windows PowerShell**

```powershell
powershell -ExecutionPolicy ByPass -c "irm '<受信任的 uv PowerShell 安装脚本地址>' | iex"
uv python install 3.11
uv venv --python 3.11
uv pip install --python .venv\Scripts\python.exe -r <插件目录>\requirements.txt
$env:DE_AGENT_PYTHON = "$PWD\.venv\Scripts\python.exe"
```

### 1. 打包本地 Marketplace

打包脚本已改为跨平台 Python 实现，Windows 和 Linux/macOS 都使用同一条命令：

```bash
python scripts/build_marketplace.py
```

默认输出 `dist/de-agent-market/`，脚本会自动执行 `codeagent plugin validate`。自定义输出目录和市场名：

```bash
python scripts/build_marketplace.py /tmp/my-market my-market
```

如果需要**离线安装包**（把 Python 运行时和依赖一起打进插件，目标机器无需 Python/PyPI），加 `--bundle-python`：

```bash
# 镜像根目录下应包含按发布标签划分的运行时压缩包
export UV_PYTHON_INSTALL_MIRROR='<Python 运行时镜像根地址>'
# 可选，留空时请省略此行，沿用 uv 的依赖源配置
export UV_INDEX_URL='<Python 依赖索引地址>'

# 打 Linux 包（默认当前平台）
python scripts/build_marketplace.py --bundle-python

# 在 Linux 上打 Windows 包
python scripts/build_marketplace.py --bundle-python --platform windows
```

- 会在 `plugins/de-agent/python-runtime/` 内置独立 Python 3.11 和 `requirements.txt` 依赖；
- 启动器会优先使用内置运行时，因此可跳过下面的第 3 步；
- `--platform linux|windows` 指定目标平台，`--arch x86_64|aarch64` 指定架构；在 Linux 上可以直接打 Windows 包；
- 默认会在 `dist/` 下生成 `de-agent-market-<版本>-<平台>-<架构>.tar.gz`（Linux）或 `.zip`（Windows），包内附带对应平台的一键安装脚本；`--no-archive` 可只生成目录；
- 构建机需要 `uv`。也可用 `--python-mirror` 指定运行时镜像，用 `--index-url` 指定依赖源。使用 `--offline` 时，依赖从 uv 缓存安装，运行时仍需从镜像下载。
- 注意：执行离线安装包前，退出所有codeagent进程，否则安装可能会卡住

### 2. 安装插件

**Linux / macOS**

```bash
codeagent plugin marketplace add "$(pwd)/dist/de-agent-market"
codeagent plugin install de-agent@de-agent-market --scope user
# 重启 CodeAgent
```

**Windows PowerShell**

```powershell
codeagent plugin marketplace add "$(Resolve-Path .\dist\de-agent-market)"
codeagent plugin install de-agent@de-agent-market --scope user
# 重启 CodeAgent
```

如果之前装过旧版本：

```bash
codeagent plugin uninstall de-agent
codeagent plugin install de-agent@de-agent-market --scope user
```

验证：

```bash
codeagent plugin list
# ❯ de-agent@de-agent-market
#   Status: ✔ enabled
```

### 3. 检查 MCP Server：

```bash
codeagent mcp list
```

期望三个 Server 都是 `✓ Connected`：

```text
plugin:de-agent:metadata: node .../run_with_python.js mcp .../metadata_server.py - ✓ Connected
plugin:de-agent:checks:   node .../run_with_python.js mcp .../checks_server.py   - ✓ Connected
plugin:de-agent:dataops:  node .../run_with_python.js mcp .../dataops_server.py  - ✓ Connected
```

`DE_AGENT_PYTHON` 未设置时，启动器会依次尝试 `VIRTUAL_ENV`、插件内置运行时（`python-runtime/`）、插件内 `.venv`、`py -3`/`python`（Windows）或 `python3`/`python`（POSIX），并校验 Python >= 3.11 且能导入依赖。

### 4. 按需开启历史 SQL 并下载语料

默认关闭。要测试历史 SQL，请在启动 CodeAgent 的同一终端开启检索，再用已安装依赖的 Python 准备语料。

```bash
# Linux / macOS（已 export DE_AGENT_PYTHON）
export DE_AGENT_HISTORY_SQL_ENABLED=1
"$DE_AGENT_PYTHON" scripts/download_history_sql.py --if-enabled
```

```powershell
# Windows PowerShell
$env:DE_AGENT_HISTORY_SQL_ENABLED="1"
& $env:DE_AGENT_PYTHON scripts/download_history_sql.py --if-enabled
```

语料默认写入 `~/.cac/de-agent/history_sql`，可用 `DE_AGENT_HISTORY_SQL_CORPUS` 覆盖。

## 使用

默认是**交互模式**，需要确认口径时插件会调用 `AskUserQuestion`：

```bash
codeagent
```

```text
/de-agent:feature-engineering 帮我开发如下序列特征xxx
```

评测 / headless（`codeagent -p`）时打开非交互模式：

```bash
# Linux / macOS
export DE_AGENT_NON_INTERACTIVE=1
```

```powershell
# Windows PowerShell
$env:DE_AGENT_NON_INTERACTIVE = "1"
```

交互模式下 Hook 会强制口径门禁：写 DDL/INSERT 或启动 `nl2sql` / `check-and-repair-sql` 前必须完成 `AskUserQuestion` 并调用 `mark_hitl_ready(stage="caliber")`；交付前还需最终确认（`stage="final"`）。

非交互模式下 `AskUserQuestion` 会被 Hook 拒绝，上述门禁自动跳过；模型按最保守假设继续，并在交付时输出 `pending_confirmations`。

### 输出目录

默认在 `<cwd>/de-agent-outputs/` 下按任务建子目录：

```text
de-agent-outputs/
├── current_task
└── 20261120-153012-省市区县日级天气汇总/
    ├── task.json             # name / title / initial_prompt / status
    ├── state/
    ├── metadata/
    └── reports/
```

命名规则：

- 先创建仅含时间戳的 provisional 目录，例如 `20261120-153012`
- 主 Agent 开工第一步调用 `mcp__plugin_de-agent_checks__start_task(title="<10-20字短标题>")`
- 目录重命名为 `20261120-153012-省市区县日级天气汇总`
- 如果目录里已经有 metadata/SQL 等产物，则不再重命名，只更新 `task.json.title`，保证路径稳定
- 模型未调用 `start_task` 时，保留时间戳目录作为回退

斜杠命令前缀（如 `/de-agent:feature-engineering`）不会进入任务名；子代理完成通知等合成消息也不会覆盖当前任务 prompt。

同一对话里追问会复用当前任务；说“新建/另一个任务/换表”会新建任务目录。纯聊天不会创建目录。完整规则见 [架构与设计](docs/architecture.md#任务目录设计)。

### 历史 SQL 语料

历史 SQL 检索默认关闭。首次使用时先开启检索并准备语料。

```bash
export DE_AGENT_HISTORY_SQL_ENABLED=1
python scripts/download_history_sql.py --if-enabled
```

语料目录默认 `~/.cac/de-agent/history_sql`，可用 `DE_AGENT_HISTORY_SQL_CORPUS` 或 `history_sql.corpus_path` 覆盖。语料未准备时检索子代理返回 `not_ready` 并跳过，不会伪造“无匹配”。

## 配置

配置优先级：**环境变量 > `config.json` > 代码内默认值**。

- `config.json` 中的服务地址、账号和凭据用空字符串占位。请在启动 CodeAgent 前通过环境变量提供实际值。
- `config.json.example`：配置全集，每个字段都标注了对应的环境变量。
- 环境变量：覆盖同名配置，也是密码/凭据的唯一推荐入口。

常用配置：

| 配置 | 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `workspace` | `DE_AGENT_WORKSPACE` | 空 | 精确工作目录；留空时使用任务级布局 |
| `interaction.non_interactive` | `DE_AGENT_NON_INTERACTIVE` | `false` | 非交互模式 |
| `history_sql.enabled` | `DE_AGENT_HISTORY_SQL_ENABLED` | `false` | 历史 SQL 召回 |
| `data_task_ir.enabled` | `DE_AGENT_IR_ENABLED` | `true` | 结构化业务口径 |
| `hitl.enabled` | `DE_AGENT_HITL_ENABLED` | `true` | 人工交互，默认开启最终确认，关闭整体口径审阅 |
| `read_scope.enabled` | `DE_AGENT_READ_SCOPE` | `false` | 限制读取范围 |
| `read_scope.strict` | `DE_AGENT_READ_SCOPE_STRICT` | `false` | 严格隔离 |
| `quality_gate.required` | `DE_AGENT_QUALITY_GATE_REQUIRED` | `true` | 交付前要求质量评审 |
| `delivery.require_dataops` | `DE_AGENT_DELIVERY_REQUIRE_DATAOPS` | `true` | 交付前要求 DataOps（关闭时跳过） |

### 配置 DataOps 校验

DataOps 默认开启，使用真实服务。未配置服务或鉴权失败时，候选远端验证不能通过。

连接真实 DataOps 服务时，请设置以下环境变量。

| 字段 | 环境变量 | 说明 |
| :--- | :--- | :--- |
| `dataops.enabled` | `DATAOPS_ENABLED` | 设置为 `true` 开启校验 |
| `dataops.base_url` | `DATAOPS_MCP_URL` | DataOps MCP 服务地址 |
| `dataops.authorization` | `DATAOPS_AUTHORIZATION` | 平台授权凭据 |
| `dataops.exec_user` | `DATAOPS_EXEC_USER` | 平台执行账号 |

Bash 示例

```bash
export DATAOPS_ENABLED=true
export DATAOPS_MCP_URL='<DataOps MCP 服务地址>'
export DATAOPS_AUTHORIZATION='<授权凭据>'
export DATAOPS_EXEC_USER='<执行账号>'
```

PowerShell 示例

```powershell
$env:DATAOPS_ENABLED='true'
$env:DATAOPS_MCP_URL='<DataOps MCP 服务地址>'
$env:DATAOPS_AUTHORIZATION='<授权凭据>'
$env:DATAOPS_EXEC_USER='<执行账号>'
```

请通过 DataOps 平台申请访问权限并获取凭据。不要将真实凭据写入仓库。

其余参数（临时表 schema、分区列与回退天数、行数上限、超时、质量阈值等）都有默认值，按需覆盖即可，见 [配置参考](docs/configuration.md)。`sql_checkers.dataops_validation_enabled` 与 `delivery.require_dataops` 默认开启；无法访问服务时把 `DATAOPS_ENABLED` 设为 `false`。本地 mock 不能替代候选远端验证。

### 配置语义服务

根据目标数据域设置 `SEMANTIC_BASE_URL`。如需认证，同时设置 `SEMANTIC_USERNAME` 和 `SEMANTIC_PASSWORD`。

```bash
export SEMANTIC_BASE_URL='<语义服务地址>'
```

### 配置评测题目

仓库中的 `tasks.json` 仅展示字段格式。运行 M5 时，用 `--tasks "<仓库外的任务文件路径>"` 指定实际题集。

## 文档

- [功能清单](docs/feature-list.md) 按业务模块列出已实现功能、默认开关、使用条件和对应产物。
- [架构与设计](docs/architecture.md)：组件划分、工作流、任务目录、运行时状态、HITL、DataOps 真实链路。
- [配置参考](docs/configuration.md)：全部配置项、环境变量、DataOps、历史 SQL、Python 解释器。
- [开发与发布](docs/development.md)：开发环境、测试、打包、Git 工作流、里程碑。
- [评测与隔离](docs/evaluation.md)：非交互模式、读取隔离、历史 SQL 基线。

## 故障排查

**MCP Server 显示 `Failed to connect`**

系统 `python3` 通常没有 `mcp`。设置 `DE_AGENT_PYTHON` 指向已安装依赖的解释器，再运行 `codeagent mcp list`。

**任务目录名只有时间戳，或仍然很长**

确认插件版本包含 `start_task`，并检查主 Agent 是否在开工第一步调用了 `mcp__plugin_de-agent_checks__start_task(title="...")`。如果任务目录里已经有 metadata/SQL 等产物，`start_task` 不会重命名，只更新 `task.json.title`，这是为了避免路径失效。

**交付被 Stop Hook 拦住**

根据阻断原因补齐对应步骤。缺少交付报告或候选远端验证时，用 `de-agent:check-and-repair-sql` 检查、修复并发布。缺少语义评审时，用 `de-agent:quality-review` 评审当前 SQL。需要单独试算时见[工作流](docs/architecture.md#工作流)。放弃交付的 SQL 对需用 `retire_artifact` 撤销登记。

**DataOps 试算超时**

真实 Spark 作业通常需要 2–5 分钟，把 `MCP_STDIO_TOOL_TIMEOUT` / `MCP_TOOL_TIMEOUT` 调到 `900000` 毫秒，见 [架构与设计](docs/architecture.md#dataops-真实链路)。

## 开发本插件

```bash
python -m unittest discover -s tests -q
codeagent plugin validate .
codeagent --plugin-dir . --skip-safe-check
```

打包与 Git 工作流见 [开发与发布](docs/development.md)。
