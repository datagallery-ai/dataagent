# 架构与设计

本文面向维护者，说明 de-agent 插件的组件划分、运行时状态、任务目录与关键设计决策。安装和使用请看 [README](../README.md)。

## 目标形态

`de-agent` 从 DataAgent 宿主内插件迁移为 CodeAgent Plugin：

- **Skills**：按任务类型路由工作流（特征开发、加列、SQL 规则、历史 SQL 检索等）。
- **Agents**：把需要独立上下文的步骤拆成子代理（元数据召回、历史 SQL 召回、NL2SQL、SQL 检查与发布、质量评审）。
- **MCP Servers**：把原来进程内的工具改成 3 个独立 Server（metadata / checks / dataops）。
- **Hooks**：文件护栏、意图门禁、证据注入、交付门禁、HITL 拦截。

迁移范围和实施步骤见[迁移方案](de-agent-codeagent-migration.md)。

## 仓库结构

```text
.
├── .cac-plugin/plugin.json      # CodeAgent 清单
├── codeagent-extension.json     # AI Market 上传用，与 plugin.json 保持一致
├── .mcp.json                    # 声明 metadata / checks / dataops 三个 Server
├── config.json                  # 通用配置，服务地址与凭据由环境变量提供
├── config.json.example          # 配置全集（带注释与环境变量映射）
├── agents/                      # 子代理：task-router / metadata-recall / history-sql-recall / nl2sql / check-and-repair-sql / sql-fix / quality-review
├── skills/                      # 内置技能和参考资料，readbook 目录仅占位
├── data/                        # 本地词根表目录，仓库仅保留占位文件
├── prompts/                     # main.md（主 Agent 提示词）
├── hooks/                       # Hook 函数 + hooks.json
├── servers/
│   ├── common/                  # 共享逻辑与客户端（不 import mcp）
│   │   ├── checks/              # sql_rules / dataops_quality / dataops_correctness / dataops_report / delivery_contract / dataops_budget
│   │   ├── dataops/             # 确定性平台适配层（无模型）：identifiers / schema / rewrite / evidence / compare / validate / trial
│   │   ├── semantic_client.py
│   │   ├── dataops_client.py    # 真实 DataOps MCP 传输（mock=false 时使用）
│   │   ├── history_sql.py       # 历史 SQL 语料下载/落盘/对比
│   │   ├── validation/          # 多表链式交付校验（plan / rewrite / runner / state / schema_ir）
│   │   └── session_paths.py
│   ├── metadata_server.py       # Server 名：metadata
│   ├── checks_server.py         # Server 名：checks（start_task / sql_candidate / check_sql / check_sql_plan / 质量评审 / 词根 / IR / artifacts）
│   ├── dataops_server.py        # Server 名：dataops（probe / verify_candidate / trial_compute_table / trial_compute_plan / validate / reconcile / report）
│   └── dataops_mock/            # mock fixtures
├── scripts/
│   ├── run_hook.py              # Hook 统一入口（解释器解析 + 共享 checks）
│   ├── run_with_python.js       # 跨平台解析 Python 解释器（Node 引导）
│   ├── run_with_python.sh       # POSIX 兼容入口（手动调用）
│   ├── download_history_sql.py  # 下载历史 SQL 语料，支持 --verified-only 过滤
│   ├── build_marketplace.py     # 跨平台打包本地 CodeAgent marketplace
│   ├── install/                 # 一键安装脚本模板（随包分发）
│   └── m5_eval.py               # M5 端到端评测
├── tests/                       # 单元测试（unittest）
└── requirements.txt             # 用户预装依赖（Python >= 3.11）
```

## 工作流

以下以新建特征表为例。主 Agent 负责任务编排，子代理负责生成、修复和评审 SQL。单表和多表共用同一条交付流程。

```text
用户输入
  ├─ 请求识别：UserPromptSubmit Hook 识别意图、缓存请求并注入主提示词
  ├─ 任务初始化：判断与历史任务的关系，新建或复用工作目录
  ├─ 资料召回：metadata-recall 获取元数据，按需由 history-sql-recall 检索本地历史 SQL
  ├─ 口径确认：启用 DataTaskIR 时提取、复核并更新口径，按需向用户确认
  ├─ SQL 生成
  │    ├─ 主 Agent 编写 DDL，写入后由 Hook 触发词根校验
  │    └─ nl2sql 生成 INSERT，主 Agent 将暂存结果写入工作目录
  ├─ SQL 检查与发布：check-and-repair-sql
  │    ├─ 建立候选版本，静态检查，按需修复并复检
  │    ├─ 按配置验证候选 SQL 能否在 DataOps 执行
  │    └─ 发布通过验证的 SQL，登记交付报告
  ├─ SQL 质量评审：quality-review 复用交付报告，逐对核对业务口径、关联、排序和空值处理
  ├─ 按需试算或校验数据：检查实际产出，完整数据校验由用户明确发起
  └─ 交付门禁：Stop Hook 核对当前 SQL 对的交付凭证，缺失或失效时阻止结束
```

## 任务目录设计

默认输出根目录是可见的 `<cwd>/de-agent-outputs/`，每个数据任务一个子目录：

```text
de-agent-outputs/
├── current_task              # 当前任务文件夹名
└── 20261120-153012-省市区县日级天气汇总/
    ├── task.json             # name / title / initial_prompt / status / created_at / updated_at
    ├── state/                # artifacts、evidence、预算、IR、last_user_prompt
    ├── metadata/
    └── reports/
```

- **命名**：先创建仅含时间戳的 provisional 目录；主 Agent 开工第一步调用 `checks.start_task(title=...)`，用 10–20 字短标题重命名为 `<timestamp>-<title>`。标题由模型生成，不包含斜杠命令词。
- **稳定性**：一旦任务目录已有 metadata/SQL 等产物，`start_task` 只更新 `task.json.title`，不再重命名，避免 artifacts、evidence、报告中的路径失效。
- **回退**：模型未调用 `start_task` 时保留时间戳目录；斜杠命令前缀会被剥离，不进入任务名。
- **复用/新建**：任务边界由“是否同一任务”决定，不由 session 决定，也不由 Hook 的字符串匹配决定。Hook 始终复用当前目录，只把显式标记（新建任务/另一个任务/再做一版/换表）、`db.table` 集合和继续/修改类表述作为提示信号，交给模型判断。显式指代（“继续刚才/上一个任务/该任务”）可跨 session 复用。
- **模型判断**：主 Agent 调 `checks.get_task_context()` 读取当前/最近任务原话与提示信号；`confidence` 不是 `high` 时先调 `de-agent:task-router` 子代理；仍为 `uncertain` 时用 `AskUserQuestion` 让用户选“继续当前任务/新建任务”。
- **最终裁决**：`checks.start_task(title=..., new_task=true|false)`。同一 session 内的不同任务传 `true`；跨 session 继续旧任务传 `false`。模型应在任何 metadata/写文件动作之前调用。
- **隔离**：`state/artifacts.json`、`state/evidence.json`、`state/dataops_budget.json`、`state/quality_reviews/` 都在任务目录内，Stop 门禁只检查当前任务。
- **精确覆盖**：`DE_AGENT_WORKSPACE` 与 `config.json` 的 `workspace` 是精确目录，评测时一题一个 workspace，不会额外加任务子目录。

### 任务目录的创建路径

关键词意图门禁会漏掉不含“特征/建表”等词的合法数据任务，因此任务目录有多个创建入口：

1. `UserPromptSubmit` 命中数仓关键词 → 立即创建 provisional 时间戳目录。
2. 关键词没命中，但模型随后调用了 de-agent 的 MCP 工具 → 首次工具调用时用缓存的最新 prompt 创建任务目录。
3. 模型直接调用 `checks.start_task(title=...)` → 创建带标题的任务目录，或重命名仍为空的 provisional 目录。

prompt 缓存在 `~/.cac/de-agent/prompts/`（按 cwd 哈希），不写用户工作目录。纯聊天既不命中关键词、也不会调用 de-agent 工具，因此不会创建目录。

`UserPromptSubmit` 会忽略 `<task-notification>`、`<system-reminder>` 等合成消息，避免子代理完成通知覆盖 `state/last_user_prompt.txt` 和 `task.json.last_prompt`，也避免用通知文本做元数据召回。

### legacy 兼容

只有包含真实任务状态（`state/artifacts.json` 或 `state/ir.json`）的扁平目录才当作 legacy 当前任务保留（`current_task` 写 `.`）。只有 `evidence.json`、`metadata/` 的空壳目录会被忽略，下次数据动作仍会创建任务文件夹。

## 运行时状态

工具在当前任务目录中登记以下状态。

- `state/artifacts.json`：已登记的 DDL/DML 对、报告路径和 NL2SQL 暂存信息
- `state/evidence.json`：metadata 工具登记的证据文件路径
- `state/quality_reviews/<hash>.json`：按 DDL/DML 内容哈希保存的评审结论（多对交付互不覆盖）
- `state/candidates.json`：候选 SQL、修复记录和发布状态
- `state/validation_budget/`：候选远端验证的 DDL、DML 尝试次数
- `state/dataops_budget.json`：独立试算预算及按 SQL 内容登记的 DataOps 通过记录
- `state/ir.json`：DataTaskIR（仅 `data_task_ir.enabled=true` 时生成）

上下文丢失时用 `read_artifacts` 恢复交付清单。放弃已登记的 SQL 对时用 `retire_artifact` 撤销登记。

## HITL 口径门禁

交互式会话会在写 DDL/INSERT 前触发“开工前口径门禁”（`AskUserQuestion`），把指标定义、分母、空值、调度依赖、枚举取值、历史 SQL 冲突等业务语义一次问全。

Hook 侧实现了三个强制门禁（`hooks/hitl.py`）：

- `guard_caliber_review`：首次写 `create_/insert_*.sql` 前，若未登记口径门禁则拒绝；
- `guard_ir_question`：启动 `nl2sql` / `check-and-repair-sql` 前做同样检查；
- `guard_final_confirmation`：Stop 时若已产生 SQL 且未做最终确认则阻止结束。

HITL 指令单独放在 `prompts/hitl.md`，只在 `hitl.enabled=true` 时由 `UserPromptSubmit`
追加到 `prompts/main.md` 之后；关闭时主提示词不包含任何 HITL 指令。

门禁状态写在 `state/hitl.json`。模型在提问结束（或确认无需提问）后调用
`checks.mark_hitl_ready(stage="caliber"|"final", reason=...)` 登记；`PostToolUse`
的 `AskUserQuestion` 会记录问答，并在 SQL 已存在时自动登记最终确认。

非交互模式由 `interaction.non_interactive`（或 `DE_AGENT_NON_INTERACTIVE=1`）控制。开启后 Hook 会拒绝提问并跳过上述门禁，模型改为保守假设继续并输出 `pending_confirmations`。

自动代答模式由 `interaction.auto_resolve` 控制：`AskUserQuestion` 在弹出前被 `PreToolUse` Hook 拦截，由 CodeAgent headless 子进程生成答复并通过带 `【AUTO_ANSWER】` 前缀的拒绝原因回灌模型，配合 `hitl.budget` 做预算与去重。迁移与实现细节见 [HITL 自动代答迁移设计](hitl-auto-resolver.md)。

## DataOps 真实链路

DataOps 由 `dataops.enabled` 参数控制。开启后由 `dataops.mock` 决定走真实链路还是 mock：`mock=false` 使用 `servers/common/dataops_client.py` 连接真实平台。

真实试算链路会自动适配生产 AdHoc 的限制：

- 临时表命名为 `adhoctemp.tmp_<exec_user>_<分区日期>_<目标表名>`；
- 试算 DDL 中的 `CREATE EXTERNAL TABLE` 改写为 `CREATE TABLE`；
- 试算 DML 里的 `WITH` CTE 展开为派生表（AdHoc 会把 CTE 名当物理表）；
- 只读 `SELECT` 走 `Spark_Sync` 引擎，DDL/DML 走 `Spark` 引擎（`Spark_Sync` 只接受查询 SQL）；
- 试算前 `DROP TABLE IF EXISTS` 失败（首次运行时表不存在）会被忽略，结束后再尽力清理临时表；
- 质量校验链路把 `pt_d` 范围收敛为单日，并解析 `$date` / `${start_time,-N,yyyyMMdd}` 等调度宏（DataOps 后端不替换它们）；
- 试算 INSERT 末尾追加 `LIMIT N`（N = 采样量），只影响写入量、不改变采样结论。

**确定性层与模型层的边界**：`servers/common/dataops/` 只做 SQL 改写、执行、字段解析、
指标计算、样本采集与报告渲染，**不调用模型**。常识判定、回源 SQL 生成、自修正补丁
由主流程完成：工具返回 `evidence`（抽样行 / 源表 / 主键 / 跳过项 / 结构化违规），
主流程据此判定，再用 `dataops_reconcile_rows` 执行只读回源 SQL、用 `dataops_build_report`
渲染固定 11 段报告。这样 MCP 仍是纯 stdio 子进程，不持有模型句柄。

真实试算一次 Spark 作业通常需要 2–5 分钟，而 CodeAgent 默认的 MCP 工具超时是 120 秒，会把已成功的试算截断成 `timed out`。使用真实 DataOps 时请调大本体超时（毫秒），例如写进 `~/.cac/settings.json` 的 `env`：

```json
{
  "env": {
    "MCP_STDIO_TOOL_TIMEOUT": "900000",
    "MCP_TOOL_TIMEOUT": "900000"
  }
}
```

## 读取隔离

评测/隔离环境建议开启 `read_scope.enabled=true` + `read_scope.strict=true`（或 `DE_AGENT_READ_SCOPE=on`、`DE_AGENT_READ_SCOPE_STRICT=1`），只允许读取当前 workspace 与 `skills/`，避免读到本机其他会话或历史产物。`scripts/m5_eval.py` 默认开启严格隔离。

注意：`DE_AGENT_READ_SCOPE=on` 是**开启**限制，不是关闭；不设置时默认不限制目录。
