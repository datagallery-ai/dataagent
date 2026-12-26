# HITL 自动代答（auto resolver）迁移设计

本文说明如何把 `dataagent`（LangGraph 宿主）插件里的 HITL auto resolver 迁移到
CodeAgent Plugin（本仓库），并用 CodeAgent 自身完成“自动交互代答”。

## 1. 两套 HITL 的差异

| 维度 | 旧宿主（dataagent / LangGraph） | 本仓库（CodeAgent Plugin） |
| --- | --- | --- |
| 交互入口 | `request_human_feedback` 工具 + `HITLMiddleware` 拦截 | 内置 `AskUserQuestion` 工具 + `PreToolUse` / `PostToolUse` / `Stop` Hook |
| 暂停机制 | `interrupt()`，框架持有 checkpoint 并负责恢复 | Hook 用 `permissionDecision=deny` / `decision=block` 阻止下一步 |
| 提问策略 | `HITLHandler.trigger_policy`（`after_model` 等生命周期） | `hooks/hitl.py` 的三个门禁（caliber / ir_question / final） |
| 自动代答 | `hitl.hitl_auto_resolve=true` + `answer_service`，`collect_answer` 在 `interrupt` 之前分流 human/auto | **当前不存在**；非交互模式直接拒绝提问 |
| 回答来源 | `GoldenSQLAnswerService`：golden SQL 索引匹配 + 规则 + LLM | 需要新增；用 CodeAgent 自身生成 |
| 框架与模型边界 | HITL 框架可持有 `answer_service`（插件可调 LLM） | 插件 Python 层刻意“无模型”；模型只在 CodeAgent 主进程里 |

结论：旧的 auto resolver 不能整段照搬。可迁移的是**问题分类、预算/去重、程序化优先、
出口校验**等确定性逻辑；原先“调用 LLM 生成回答”的部分改为**调用 CodeAgent headless
子进程**完成。交互层的 `interrupt` 语义由 CodeAgent Hook 的 `deny` 语义等价替代。

## 2. 目标形态

新增一个“自动代答模式”，在 `AskUserQuestion` 真正弹出前拦截并给出答复：

```text
模型调用 AskUserQuestion
  │
  ▼
PreToolUse Hook: hooks.hitl:auto_resolve_or_guard_ask_user
  ├─ auto_resolve 关闭 ──► 现有行为（交互放行 / 非交互 deny）
  └─ auto_resolve 开启
       ├─ 问题归一化、预算检查、历史去重
       ├─ 程序化快速路（表确认/输出结构/列枚举等确定性类别）
       ├─ 否则调用 CodeAgent headless 子进程生成答复
       ├─ 出口校验（防泄漏、防假确认、截断）
       ├─ 落盘 state/hitl.json（问答、预算、stage 标记）
       └─ 返回 PreToolUse deny，reason 携带 AUTO_ANSWER 答复
  │
  ▼
模型把 reason 中的答复当作“用户反馈”，继续执行；不再等待真人
```

`deny` 是 CodeAgent Hook 唯一能“在不执行工具的前提下把信息回灌模型”的通道：
`permissionDecisionReason` 会作为该工具调用的结果文本回到上下文。为了区别于真实
拒绝，reason 必须以固定前缀标注（见 §5），并在 `prompts/hitl.md` 中约定模型的处理方式。

> 不采用 `updatedInput`：它只能改写提问内容，无法跳过真人交互。
> 不采用 `PostToolUse`：它发生在工具已经执行（真人已回答）之后。

## 3. 配置

沿用旧配置语义，新增到 `interaction` / `hitl` 两段：

```jsonc
{
  "interaction": {
    "non_interactive": false,
    // 自动代答总开关。与 non_interactive 正交：
    //   auto_resolve=false: 保持交互/非交互现有行为
    //   auto_resolve=true : AskUserQuestion 一律由代答服务回答
    "auto_resolve": false,
    "auto_resolve_timeout_seconds": 90,
    "auto_resolve_model": "",          // 空 = 继承当前会话默认模型
    "auto_resolve_max_reply_chars": 2000
  },
  "hitl": {
    "budget": 4,                       // 复用现有 hitl.budget 作为代答预算
    // 与旧 GoldenSQLAnswerService 对应的可选增强项（阶段二）
    "golden_index_path": ""
  }
}
```

环境变量映射（与现有风格一致）：

| 配置 | 环境变量 |
| --- | --- |
| `interaction.auto_resolve` | `DE_AGENT_HITL_AUTO_RESOLVE` |
| `interaction.auto_resolve_timeout_seconds` | `DE_AGENT_HITL_AUTO_RESOLVE_TIMEOUT` |
| `interaction.auto_resolve_model` | `DE_AGENT_HITL_AUTO_RESOLVE_MODEL` |
| `hitl.budget` | `DE_AGENT_HITL_BUDGET`（已存在） |

旧字段到新字段的映射：

| 旧 `.plugin.yaml` | 新 `config.json` |
| --- | --- |
| `hitl.hitl_auto_resolve` | `interaction.auto_resolve` |
| `hitl.hitl_budget` | `hitl.budget` |
| `hitl.hitl_task_index_path` | `hitl.golden_index_path`（阶段二） |
| `hitl.answer_service` | 固定为 `codeagent`（不再可插拔任意 Python 服务） |

## 4. 代答上下文与 CodeAgent 调用

Hook 进程拿不到完整会话消息，但任务上下文都在 workspace 里，足以代答：

- `state/last_user_prompt.txt`：本轮原始需求（`task_query` 的等价物）。
- `state/ir.json`：DataTaskIR（源表、主键、时间窗口、未决口径）。
- `state/evidence.json`：已召回的表/列/指标/UDF/Join 证据。
- `state/artifacts.json` + workspace 内 `create_*.sql` / `insert_*.sql`：已产出的 SQL。
- `hitl.json`：历史问答，用于去重与预算。

构造请求时把 `AskUserQuestion.tool_input.questions[*]` 展开，逐项带上 `question`、
`header`、`options`、`multiSelect`；选项必须进入 prompt，代答优先返回**选项原文**，
便于模型直接采纳。

调用方式（headless、无工具、跳过 Hook，避免递归）：

```bash
codeagent -p \
  --bare \
  --no-session-persistence \
  --permission-mode dontAsk \
  --tools "" \
  --output-format json \
  [--model "$DE_AGENT_HITL_AUTO_RESOLVE_MODEL"] \
  --append-system-prompt "<代答系统约束>" \
  "<由上述上下文拼成的代答 prompt>"
```

要点：

- `--bare`：跳过 Hook / 插件 / MCP / memory，杜绝代答进程再次触发 HITL 门禁或读隔离。
- `--tools ""`：纯文本推理，不允许改文件或查库。
- `--output-format json`：Python 侧解析 `result` 字段后取答复。
- 子进程带超时（默认 90s）、捕获异常；失败时走 §7 的兜底，不阻塞主流程。
- 可执行文件用 `shutil.which("codeagent")` 解析，取不到时记录并兜底。

`--append-system-prompt` 约束建议：

```text
你是数据工程 HITL 自动代答器。只输出给主 Agent 的简短答复，不输出 SQL 之外的代码。
优先选择候选选项原文；没有合适选项时给出最保守且可执行的确定结论。
不得编造元数据未证明的表、列、指标；不确定时明确写出保守假设。
答复控制在 300 字内，不要复述问题，不要输出 golden/历史 SQL 原文。
```

## 5. 与 CodeAgent 的协议约定

代答结果通过 `deny` 回灌，固定格式：

```text
【AUTO_ANSWER】已自动代答，请直接采用以下答复继续，禁止重试 AskUserQuestion。

问题：
<归一化后的完整问题>

答复：
<answer>

（来源：auto / programmatic | codeagent）
```

并在 `prompts/hitl.md` 增加一条硬约束：

- 收到 `【AUTO_ANSWER】` 前缀的工具结果时，视为用户已回答：
  直接按答复继续；不得以同一问题再次调用 `AskUserQuestion`；不得把答复当成“拒绝”。

`deny` 仍然会记录一次工具调用失败，因此 Hook 需在返回前自行完成原先
`PostToolUse` 才做的落盘（`record_ask` + 必要的 `mark_ready`），否则门禁状态会缺档。

## 6. 代答逻辑（可迁移部分）

### 6.1 预算与去重（直接迁移 `hitl_answers.automatic_answer`）

对 `hitl.json` 中的自动问答按顺序判定：

1. `len(answers) >= budget` 且当前问题不是“最终复核豁免”类 → 返回
   `CONVERGENCE`：“已达交互预算上限，请基于已有信息完成最终 SQL，不再询问。”
2. 历史中存在相同 `question_norm` → 复用该答复（`DEDUP_HIT`）。
3. 否则进入程序化/模型代答。

`question_norm` 沿用旧算法：去掉空白与中英文标点、转小写。
`budget` 按“自动问答条数”计，不按模型调用次数计，与旧实现一致。

### 6.2 问题分类（迁移 `golden_classifier` + `classify_hitl_action`）

保留两阶段分类骨架：关键词匹配 + override 链。建议迁移的类别与处理：

| action | 处理 |
| --- | --- |
| `TABLE_CONFIRM`（确认源表/候选表） | 程序化：从 IR/evidence 中给出已确认主表，拒绝已拒表 |
| `OUTPUT_SCHEMA_PREVIEW`（输出列/列顺序） | 程序化：从现有 DDL/INSERT 提取列名与顺序 |
| `COLUMN_ENUMERATION`（要用户列清单） | 程序化：拒绝代替枚举，要求按需求原文推导 |
| `IR_CALIBER_REVIEW`（口径复核） | 模型代答（带 IR 已确认口径），保留“预算外一次”豁免 |
| `AMBIGUITY_CLARIFY`（其余口径歧义） | 模型代答 |
| 未命中 | 模型代答（兜底） |

`_ACTION_PROMPTS` 里的旧 prompt 依赖 golden SQL，阶段一先不迁移；阶段二可从
`history_sql` 语料或 golden 索引注入参考 SQL。

### 6.3 出口校验（迁移高价值子集）

旧实现有大量 vet，迁移时优先保留与“防止误导模型”直接相关的确定性检查：

- **防泄漏**：答复中不得出现 `select ... from`、golden SQL 路径、未在 IR/证据中出现的
  英文表名/列名。
- **防假确认**：答复不能“顺着问题”确认与 IR 已确认口径冲突的选项。
- **防发明**：答复提到的表/列必须能在 evidence 或已确认 IR 中找到。
- **长度截断**：`auto_resolve_max_reply_chars` 截断，避免灌爆上下文。

其余细粒度 vet（时间窗、序列截断、布局因子等）依赖 golden SQL 语义，随阶段二按需迁移。

## 7. 兜底策略

任何失败都不允许把“自动模式”变回“卡死等待真人”：

| 情况 | 行为 |
| --- | --- |
| CodeAgent 超时 / 非零退出 / 输出为空 | 使用 `FALLBACK`：“请基于已有元数据和题意自主判断并继续，无需再就此事询问。” |
| 预算耗尽 | 使用 `CONVERGENCE` 并 `mark_ready` 当前 stage |
| 问题命中“最终复核”豁免 | 允许超出预算最多一次，之后按耗尽处理 |
| `auto_resolve=true` 但 CodeAgent 不可用 | 记录一次告警，回退到“非交互保守模式”的固定拒绝文案 |
| `auto_resolve=false` | 完全保持现有 `guard_ask_user` 行为 |

同时建议保留 `interaction.non_interactive` 的语义：它表示“不允许真实提问”，
`auto_resolve` 表示“用自动答复代替真实提问”。两者同时开启时以 `auto_resolve` 为准。

## 8. 落盘与状态

扩展 `servers/common/checks/hitl_state.py` 的 `asks` 记录，新增字段不影响旧读取：

```jsonc
{
  "asks": [
    {
      "questions": ["用户标识用 user_id 还是 device_id？"],
      "answers": "使用 user_id；与历史 SQL 一致。",
      "asked_at": "...",
      "auto": true,
      "source": "auto",
      "reply_mode": "programmatic | codeagent | fallback | dedup | budget",
      "question_norm": "用户标识用userid还是deviceid",
      "action": "AMBIGUITY_CLARIFY",
      "budget_after": 1
    }
  ],
  "caliber": {"confirmed": true, "reason": "auto: ..."},
  "final": {"confirmed": true, "reason": "auto: ..."}
}
```

`record_ask` 增加可选关键字参数（`auto`, `source`, `reply_mode`, `question_norm`,
`action`），保持对现有调用方向后兼容。预算计数只统计 `auto=true` 的记录，
避免与真人历史混淆。

## 9. 代码落点

| 文件 | 改动 |
| --- | --- |
| `servers/common/config.py` | `PluginConfig` 增加 auto-resolve 字段；解析 env 与 JSON |
| `servers/common/checks/hitl_auto_resolver.py` | **新增**：归一化、预算/去重、分类、程序化应答、CodeAgent 调用、出口校验 |
| `servers/common/checks/hitl_state.py` | `record_ask` 扩展；新增 `auto_answers()` 读取器 |
| `hooks/hitl.py` | 新增 `auto_resolve_or_guard_ask_user`；`guard_ask_user` 保留为关闭态分支 |
| `hooks/hooks.json` | `AskUserQuestion` 的 `PreToolUse` 改指向新函数，timeout 调到 120s |
| `prompts/hitl.md` | 增加 `【AUTO_ANSWER】` 处理约定与自动模式说明 |
| `docs/evaluation.md` / `docs/configuration.md` | 补充 auto_resolve 用法 |
| `tests/test_hitl_auto_resolver.py` | **新增**：预算、去重、分类、子进程 mock、兜底、开关 |
| `tests/test_hitl_gate.py` | 补充 `guard_ask_user` 在开关两种状态下的行为 |

伪代码骨架：

```python
def auto_resolve_or_guard_ask_user(payload: dict) -> dict | None:
    if payload.get("tool_name") != "AskUserQuestion":
        return None
    config = load_config()
    if not config.interaction.auto_resolve:
        return guard_ask_user(payload)  # 保持现状

    root = workspace(payload, create=False)
    if not root.is_dir():
        return guard_ask_user(payload)

    request = build_request(payload, root)  # question/options/query/context
    request["question_norm"] = normalize_question(request["question"])
    history = auto_answers(root)

    early = automatic_answer(request, history, config.hitl.budget)
    if early:
        record_auto(root, request, early, mark_stage=True)
        return auto_answer_denial(request, early["answer"], early["reply_mode"])

    answer = programmatic_answer(request, root) or codeagent_answer(request, config)
    if not answer:
        answer = {"answer": FALLBACK, "reply_mode": "fallback"}
    answer["answer"] = vet_and_truncate(answer["answer"], request, root, config)
    record_auto(root, request, answer, mark_stage=True)
    return auto_answer_denial(request, answer["answer"], answer["reply_mode"])
```

## 10. 分阶段实施

**阶段一（可用最小闭环）**
1. 配置字段 + 开关。
2. `AskUserQuestion` 拦截、预算/去重、CodeAgent headless 代答、兜底。
3. 落盘与 `mark_ready`，prompt 协议约定。
4. 单测覆盖开关、预算、去重、超时兜底。

**阶段二（对齐旧 resolver 质量）**
1. 迁移问题分类与程序化应答（源表确认、输出结构、列枚举）。✅
   - 分类：`OUTPUT_SCHEMA_PREVIEW > TABLE_CONFIRM > AMBIGUITY_CLARIFY > UNA`，
     含口径复核、口径缺口、列构成改判。
   - 程序化：列枚举拒绝替用户列清单；输出列数优先解析任务自身 DDL/INSERT，
     缺失时用参考 SQL；源表确认用参考 SQL 的源表集合判定，不报未提及的表名。
2. 接入 golden 索引（`hitl.golden_index_path`）或 `history_sql` 语料作为参考。✅
   - golden 索引为 JSON list，元素含 `query`/`name`/`golden_sql_path`，按问题与
     `query`/`name` 的词元重合度取前 3；相对路径按索引文件目录解析。
   - `history_sql` 仅在 `history_sql.enabled=true` 时按文件名与问题词元重合度取前
     `history_sql.max_files` 个。
3. 迁移防泄漏 / 防假确认 / 防发明 vet。✅
   - 剥除代码围栏与 SQL 语句；参考 SQL 中未被提问提及的表名替换为占位；
     提问/需求中未出现的 snake_case 字段自然化为“相应字段”。
   - 程序化源表确认只允许报出提问中已出现的表名，参考表名仅用于内部判定。
4. 用历史回归集对比旧 resolver 的答复采纳率与 SQL 正确率（需接入 `evo-eval_data`
   回归集后执行，脚本不在本仓库）。

**阶段三（可选）**
1. 代答结果与真人答复的 A/B，评估预算与分类阈值。✅
   - `scripts/hitl_ab_report.py` 扫描一个或多个输出根下的 `state/hitl.json`，
     按 `question_norm` 配对 auto/human 答复，输出 `reply_mode`/`action` 分布、
     重叠问题数与采纳率；`--json` 输出机器可读结果。
   - 真人基线仍需由真实交互会话或标注回归集产生，本脚本只做聚合。
2. 缓存相同 `question_norm` 的 CodeAgent 答复，降低时延与成本。✅
   - 默认开启，key = `question_norm` + 原始需求哈希，跨任务共享
     `~/.cac/de-agent/hitl_cache.json`。
   - TTL 默认 7 天（`auto_resolve_cache_ttl_seconds`），过期与超量（200 条）自动清理。
   - 只缓存 CodeAgent 答复；程序化答复与兜底答复不写缓存。

## 11. 风险与注意事项

- **递归风险**：代答子进程必须 `--bare --tools ""`，否则会再次触发 Hook/MCP。
- **时延与成本**：每次代答是一次模型调用；通过预算、去重、程序化快速路控制次数。
- **Hook 超时**：`AskUserQuestion` 的 Hook timeout 必须覆盖代答超时（如 120s）。
- **上下文缺失**：Hook 无会话消息，只能依赖 workspace；`last_user_prompt` 缺失时应早退到兜底。
- **deny 语义**：模型可能把 deny 当成失败；必须靠固定前缀 + prompt 约定纠正，并在预算耗尽时用
  `CONVERGENCE` 明确停止提问。
- **安全边界**：代答 prompt 不得注入 golden SQL 原文或跨任务文件；遵守 `read_scope`。
- **可观测性**：在 `hitl.json` 记录 `reply_mode`、`action`、`budget_after`，便于离线分析命中率。

## 12. 验收用例

1. `auto_resolve=true`，调用 `AskUserQuestion` → 返回 `【AUTO_ANSWER】`，`hitl.json` 记录一条 `auto=true`，模型继续。
2. 同一 `question_norm` 再问 → 复用历史答复，`reply_mode=dedup`，不再调用 CodeAgent。
3. 连续提问超过 `hitl.budget` → 返回 `CONVERGENCE`，`caliber`/`final` 标记为 best-effort。
4. CodeAgent 子进程超时 → 返回 `FALLBACK`，主流程不中断。
5. `auto_resolve=false` + 交互 → AskUserQuestion 放行；`auto_resolve=false` + 非交互 → 现有 deny。
6. 最终确认阶段自动代答 → `final` 被标记，`guard_final_confirmation` 放行 Stop。
7. 代答答复含 SQL/未证明字段 → vet 拦截并改写为安全表述。
