# 配置参考

配置优先级：**环境变量 > `config.json` > 代码内默认值**。

- `config.json` 默认配置。
- 环境变量：覆盖同名配置，也是密码/凭据的唯一推荐入口。
- `config.json.example`：**配置全集**，每个字段都标注了对应的环境变量；新增配置时先改这里。

MCP Server 需要的环境变量通过 `.mcp.json` 的 `env` 块显式转发；Hook 作为 CodeAgent 子进程直接继承会话环境。CodeAgent 本体变量（`MCP_STDIO_TOOL_TIMEOUT` 等）不属于插件配置，见示例文件末尾说明。

## 语义服务

元数据召回和历史 SQL 下载需要语义服务，使用本插件前请先配置语义服务地址：

```bash
export SEMANTIC_BASE_URL='<语义服务地址>'
```

需要认证时，通过 `SEMANTIC_USERNAME` 和 `SEMANTIC_PASSWORD` 提供账号和密码。需要绕过代理时，在启动环境的 `NO_PROXY` 或 `no_proxy` 中追加 `<语义服务主机名>`。

语义服务请求和预召回默认均为 30 秒，预召回使用 `semantic.timeout` 与 `semantic.recall_timeout` 的较小值，慢请求需同时提高这两项。

## 常用配置

| 配置 | 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `workspace` | `DE_AGENT_WORKSPACE` | 空 | 精确工作目录；留空时使用 `<cwd>/de-agent-outputs` 的任务级布局 |
| `interaction.non_interactive` | `DE_AGENT_NON_INTERACTIVE` | `false` | 非交互模式；评测/headless 时设为 `true` |
| `history_sql.enabled` | `DE_AGENT_HISTORY_SQL_ENABLED` | `false` | 是否启用历史 SQL 召回 |
| `history_sql.corpus_path` | `DE_AGENT_HISTORY_SQL_CORPUS` | `~/.cac/de-agent/history_sql` | 历史 SQL 语料目录 |
| `read_scope.enabled` | `DE_AGENT_READ_SCOPE` | `false` | 是否限制读取范围 |
| `read_scope.strict` | `DE_AGENT_READ_SCOPE_STRICT` | `false` | 严格模式：只允许当前 workspace 与 `skills/` |
| `quality_gate.required` | `DE_AGENT_QUALITY_GATE_REQUIRED` | `true` | 交付前是否要求质量评审通过 |
| `delivery.require_dataops` | `DE_AGENT_DELIVERY_REQUIRE_DATAOPS` | `true` | DataOps 开启时，交付是否要求当前 SQL 对有通过记录。候选远端验证通过并发布后即可满足 |
| `data_task_ir.enabled` | `DE_AGENT_IR_ENABLED` | `true` | 是否生成 DataTaskIR |

## HITL 门禁

`hitl` 段对齐旧版 `.plugin.yaml` 的 HITL 策略；非交互模式下全部跳过。

| config.json 字段 | 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `hitl.enabled` | `DE_AGENT_HITL_ENABLED` | `true` | 总开关 |
| `hitl.budget` | `DE_AGENT_HITL_BUDGET` | `4` | 单任务提问总预算 |

`CaliberReview`（生成 SQL 前的口径复核）：

| 字段 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `hitl.caliber_review.enabled` | `false` | 是否启用 |
| `hitl.caliber_review.max_fires` | `1` | 最多提问次数；达到后 best-effort 继续 |

`IRQuestionGuard`（启动 `nl2sql` / 修复前的门禁）：

| 字段 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `hitl.ir_question.enabled` | `true` | 是否启用 |
| `hitl.ir_question.budget` | `8` | 提问预算 |
| `hitl.ir_question.max_fires` | `2` | 最大触发次数；与 budget 取较小值 |
| `hitl.ir_question.max_same_fingerprint_asks` | `2` | 同一 fingerprint 重复提问上限 |
| `hitl.ir_question.max_same_field_asks` | `2` | 同一字段重复提问上限 |
| `hitl.ir_question.blocking_fields` | `identity/sources/time_context/output_features` | 阻塞字段（用于门禁提示） |
| `hitl.ir_question.consumer_tools` | `nl2sql/check-and-repair-sql` | 需要门禁的子代理后缀 |

`HumanFeedbackGuard`（交付前的最终确认）：

| 字段 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `hitl.final_confirmation.enabled` | `true` | 是否启用 |
| `hitl.final_confirmation.conditions` | `[]` | 预留参数，当前固定提问不会附加这些检查项 |

## HITL 自动代答

`interaction.auto_resolve=true` 时，`AskUserQuestion` 不再等待真人，而由 CodeAgent
headless 子进程代为回答（答复经 `【AUTO_ANSWER】` 前缀回灌模型）。与
`interaction.non_interactive` 正交，二者同时开启时以自动代答为准；预算复用
`hitl.budget`。设计与分阶段计划见 [HITL 自动代答迁移设计](hitl-auto-resolver.md)。

| config.json 字段 | 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `interaction.auto_resolve` | `DE_AGENT_HITL_AUTO_RESOLVE` | `false` | 自动代答总开关 |
| `interaction.auto_resolve_timeout_seconds` | `DE_AGENT_HITL_AUTO_RESOLVE_TIMEOUT` | `90` | 单次代答超时 |
| `interaction.auto_resolve_model` | `DE_AGENT_HITL_AUTO_RESOLVE_MODEL` | 空 | 代答模型；空表示继承默认模型 |
| `interaction.auto_resolve_max_reply_chars` | `DE_AGENT_HITL_AUTO_RESOLVE_MAX_CHARS` | `2000` | 答复最大长度 |
| `interaction.auto_resolve_cache` | `DE_AGENT_HITL_AUTO_RESOLVE_CACHE` | `true` | 缓存 CodeAgent 代答结果（key = `question_norm` + 原始需求） |
| `interaction.auto_resolve_cache_ttl_seconds` | `DE_AGENT_HITL_AUTO_RESOLVE_CACHE_TTL` | `604800` | 缓存有效期（秒）；`0` 表示不过期 |
| `interaction.auto_resolve_cache_path` | `DE_AGENT_HITL_AUTO_RESOLVE_CACHE_PATH` | 空 | 缓存文件；空使用 `~/.cac/de-agent/hitl_cache.json` |
| `hitl.golden_index_path` | `DE_AGENT_HITL_GOLDEN_INDEX` | 空 | 可选 golden SQL 索引（JSON list，元素含 `query`/`name`/`golden_sql_path`），供自动代答内部参考 |

自动代答优先使用程序化答复（列枚举拒答、输出列数比对、源表确认）；程序化无法
判定时再调用 CodeAgent，并把 golden 索引或 `history_sql` 语料中匹配到的参考 SQL
作为内部上下文注入 prompt。出口 vet 会剥离 SQL 代码块和参考中独有的表名/字段名。
历史 SQL 参考复用 `history_sql.*` 配置（仅当 `history_sql.enabled=true`）。

CodeAgent 答复默认跨任务缓存到 `~/.cac/de-agent/hitl_cache.json`；key 同时包含
`question_norm` 与原始需求，需求不同不会复用。程序化答复不写缓存。离线 A/B
报告可读取各任务 `state/hitl.json` 对比自动代答与真人答复：

```bash
python scripts/hitl_ab_report.py --workspace de-agent-outputs
```

门禁状态写在 `state/hitl.json`。模型完成口径门禁或最终确认后调用
`checks.mark_hitl_ready(stage="caliber"|"final", reason=...)` 登记。

## DataOps

DataOps 由 `dataops.enabled` 参数控制。默认值为 `true`。关闭时跳过远端执行，交付不要求 DataOps 通过记录。开启后由 `dataops.mock` 决定走真实链路还是 mock：`mock=false` 使用 `servers/common/dataops_client.py` 连接真实环境。

| config.json 字段 | 环境变量 | 说明 |
| :--- | :--- | :--- |
| `dataops.enabled` | `DATAOPS_ENABLED` | 总开关 |
| `dataops.mock` | `DATAOPS_MOCK` | `true` 走本地 mock，`false` 走真实链路 |
| `dataops.environment` | `DATAOPS_ENV` | 运行环境；`prod` 用 `base_url`，非 prod 且配置了 `integration_url` 时优先用它 |
| `dataops.base_url` | `DATAOPS_MCP_URL` | 真实 DataOps MCP 地址 |
| `dataops.integration_url` | `DATAOPS_INTEGRATION_URL` | 联调地址（可选） |
| `dataops.authorization` | `DATAOPS_AUTHORIZATION` | 平台授权凭据，默认留空 |
| `dataops.exec_user` | `DATAOPS_EXEC_USER` | DataOps 平台执行账号，用于审计与凭据核对 |
| `dataops.request_timeout_seconds` | `DATAOPS_MCP_TIMEOUT` | 单次 MCP 请求超时（默认 300 秒） |
| `dataops.timeout_s` | `DATAOPS_TIMEOUT_S` | 整轮作业轮询超时（默认 3600） |
| `dataops.poll_interval_ms` | `DATAOPS_POLL_INTERVAL_MS` | 作业轮询间隔（毫秒，默认 30000） |
| `dataops.temp_schema` | `DATAOPS_TEMP_SCHEMA` | 试算临时 schema，默认 `adhoctemp` |
| `dataops.trial_row_limit` | `DATAOPS_TRIAL_ROW_LIMIT` | 试算抽样行数 |
| `dataops.partition_col` | `DATAOPS_PARTITION_COL` | 分区字段，默认 `pt_d` |
| `dataops.partition_offset_days` | `DATAOPS_PARTITION_OFFSET_DAYS` | 分区回退天数 |
| `dataops.drop_before_create` | `DATAOPS_DROP_BEFORE_CREATE` | 试算前是否先 DROP 临时表 |
| `dataops.disable_temp_cleanup` | `DATAOPS_DISABLE_TEMP_CLEANUP` | 是否禁用临时表清理 |
| `dataops.max_attempts` | `DATAOPS_MAX_ATTEMPTS` | 最大尝试次数 |
| `dataops.table_suffix` | — | 临时表名后缀（可选） |

质量校验配置按工具独立设置，**互不继承**（与 `.plugin.yaml` 一致）：

- `trial_compute_table.quality_check` —— 试算工具；
- `dataops_validate_data.quality_check` —— 独立数据校验工具。

两段结构相同（`sample_size` / `checks` / `correctness_checks` 只能通过 `config.json` 分别配置，不支持环境变量）：

| 字段 | 环境变量 | 说明 |
| :--- | :--- | :--- |
| `enabled` | — | 是否启用质量校验 |
| `sample_size` | — | 采样行数；`<=0` 表示全量 |
| `checks` | — | 质量校验项（逗号分隔） |
| `correctness_checks` | — | 正确性校验项：`pk_duplicate_rate` / `negative_count` |
| `partition_col` | — | 分区列，默认 `pt_d` |
| `thresholds` | — | 各校验项阈值（`null_rate_threshold` 等） |
| `exclude_fields` | — | 覆盖率统计排除字段 |
| `ratio_fields` / `ratio_field_patterns` | — | 比率类字段识别 |
| `primary_key_columns` | — | 主键列；留空时取 semantic 元数据的主键标记 |
| `count_fields` / `count_field_patterns` / `negative_exclude_patterns` | — | 计数型字段识别 |
| `common_sense_sample_size` / `reconcile_sample_size` | — | 流程型校验抽样行数 |
| `relative_tolerance` / `absolute_tolerance` | — | 回源比对数值容差 |
| `self_correct_enabled` / `self_correct_max_rounds` | — | 自修正开关与轮数（由主流程执行） |

> 两个工具完全独立：某工具未配置 `quality_check` 时使用代码内默认值，
> 不会继承另一个工具的配置，也不再读取旧的 `dataops.quality_check`。

无法访问服务时请设置 `dataops.enabled=false`。默认 `dataops.mock=false`。模拟试算不满足候选远端验证要求。

真实试算的 AdHoc 适配、超时设置见 [架构与设计](architecture.md#dataops-真实链路)。

## SQL 检查与修复

`check-and-repair-sql` 通过 `sql_candidate` 创建候选版本、提交补丁并复检。启用候选远端验证后，子代理先调用 `verify_candidate`，验证通过后再发布。发布成功会写入交付报告，并为已通过远端验证的 SQL 登记 DataOps 通过记录。详见[工作流](architecture.md#工作流)。

| config.json 字段 | 环境变量 | 说明 |
| :--- | :--- | :--- |
| `sql_checkers.repair_max_rounds` | `DE_AGENT_SQL_REPAIR_MAX_ROUNDS` | 最大修复轮数（默认 6） |
| `sql_checkers.repair_attempts` | — | 每个 issue 的最大修复尝试次数（默认 2） |
| `sql_checkers.max_model_calls` | — | 单轮检查/修复的最大模型调用次数（默认 6） |
| `sql_checkers.timeout_seconds` | — | 单轮检查/修复超时（默认 600） |
| `sql_checkers.disabled_rules` | — | 静态检查禁用的规则名 |
| `sql_checkers.dataops_validation_enabled` | `DE_AGENT_SQL_DATAOPS_VALIDATION` | 同时开启 DataOps 时，是否要求发布前通过真实远端执行验证 |
| `sql_checkers.enable_thinking` | — | 子代理是否开启 thinking |

> `model` 不放进 `config.json`：CodeAgent 的模型由子代理 frontmatter 决定；旧版 `model: primary` 对应 `agents/check-and-repair-sql.md` 的 `model: mainModel`。

## 词根表

使用词根校验时，设置 `DE_AGENT_WORD_ROOTS_CSV="<词根表绝对路径>"`。默认查找插件目录下的 `data/full_roots.csv`，文件缺失时跳过校验。

## 历史 SQL 语料

历史 SQL 检索默认关闭。使用前设置 `history_sql.enabled=true` 或 `DE_AGENT_HISTORY_SQL_ENABLED=1`。**下载和刷新时可用 `--verified-only` 只收录已验证的 SQL，默认不按验证状态过滤。** 检索子代理直接搜索本地语料，切换过滤方式需要重新下载。

先配置[语义服务](#语义服务)，再从插件根目录选择一条命令执行。

```bash
export DE_AGENT_HISTORY_SQL_ENABLED=1

# 仅收录已验证的 SQL
python scripts/download_history_sql.py --if-enabled --verified-only

# 默认模式，保留所有符合收录条件的 SQL
python scripts/download_history_sql.py --if-enabled
```

- `--if-enabled` 控制是否执行下载。历史 SQL 检索关闭时，带此参数的命令会跳过下载。
- `--verified-only` 检查 `sql_process_properties.is_verified`。仅接受布尔值 `true` 和忽略大小写、首尾空格后等于 `"true"` 的字符串。缺失、为假、数字 `1` 或属性无法解析的记录都会跳过。
- 下载结果中的 `unverified` 统计未标记为真的记录，`unrecognized_properties` 统计属性无法解析的记录。可在语料目录的 `.history_sql_manifest.json` 中查看本次生成的 `verified_only` 值。

**刷新时请继续传入 `--verified-only`。** 脚本不会沿用上一次的过滤选项。使用该参数刷新时，已撤销验证的记录会从新清单移除，脚本只清理旧清单中内容未变的受管文件。Linux 安装脚本的 `--download-history-sql` 选项只传入 `--if-enabled`。如需仅收录已验证的 SQL，请单独运行上面的第一条命令。

默认目录为 `~/.cac/de-agent/history_sql`。可通过 `DE_AGENT_HISTORY_SQL_CORPUS` 或 `history_sql.corpus_path` 指定下载和检索共用的目录。`--output-dir` 只覆盖本次下载目录，需传绝对路径。以下示例将已验证语料单独保存，并与旧语料对比。

```bash
python scripts/download_history_sql.py --verified-only --output-dir /abs/verified --compare-dir /abs/old
```

语料目录中没有可用 SQL 时，检索返回 `not_ready`。历史 SQL 的验证标记只用于筛选参考资料，当前需求仍需单独核对业务口径和表结构。

## Python 解释器

`.mcp.json` 和 `hooks/hooks.json` 不直接写死 `python3`，而是通过跨平台启动器 `scripts/run_with_python.js`（由 CodeAgent 自带的 Node 执行）解析解释器，顺序为：

1. `DE_AGENT_PYTHON`（显式指定，最稳）
2. `VIRTUAL_ENV` 下的 `Scripts/python.exe`（Windows）或 `bin/python`（POSIX）
3. 内置离线运行时 `<插件根>/python-runtime/runtime/`（`--bundle-python` 构建的包才有）
4. `<插件根>/.venv/Scripts/python.exe` 或 `<插件根>/.venv/bin/python`
5. Windows：`py -3` / `python`；POSIX：`python3` / `python`

启动器会校验 Python >= 3.11 且能导入目标依赖。因此本地开发只要先 `source .../activate`（Windows 为 `.venv\Scripts\Activate.ps1`）即可；不想激活时设置 `DE_AGENT_PYTHON`：

```bash
# Linux / macOS
export DE_AGENT_PYTHON="<虚拟环境目录>/bin/python"
```

```powershell
# Windows PowerShell
$env:DE_AGENT_PYTHON = "C:\path\to\.venv\Scripts\python.exe"
```

两者都没有且系统 Python 缺依赖时，MCP Server 会以明确的 “未找到可导入 'mcp' 的 Python” 退出，而不是静默失败。
