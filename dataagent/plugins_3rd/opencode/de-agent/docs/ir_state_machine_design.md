# P5 设计：IR 结构化字段 + 队列 + 门禁 + 答后融合

核心原则：**不把旧 `fill.py` 的 LLM 逻辑搬进 Hook**。IR 拆成“MCP 写入字段 +
Hook 维护队列/门禁 + resolver 负责代答”的三段式，避免 Hook 进程调用模型，也
避免多个进程争写同一份 JSON。

## 1. 总体数据流

```text
主 Agent / IR 提取子代理
        │  update_ir_fields（MCP）
        ▼
state/ir_fields.json  ──┐
                        ├── read_merged_ir ──► 队列同步 ──► 门禁 deny
state/ir.json  ─────────┘                         │
（tasks / queue / 计数）                           ▼
                                             AskUserQuestion
                                                   │
                                      hitl_auto_resolver 代答
                                                   │
                                        state/hitl.json（seq + 答案）
                                                   │
                                          下次门禁 sync
                                                   │
                                    清队列 / 熔断 / 记录 best_effort
```

代答本身不直接写 IR，只写 `state/hitl.json`。IR 队列在下一次门禁或 `read_ir`
时通过 `seq` 差集吸收答案，resolver 因此保持 model-free，也不会和 Hook 抢写
`ir.json`。

## 2. 状态文件

### 2.1 `state/ir_fields.json`（MCP 独占写）

```json
{
  "version": 1,
  "fields": {
    "identity": {"value": null, "unresolved": [], "question": "", "rationale": "", "provenance": ""},
    "sources": {"value": null, "unresolved": [], "question": "", "rationale": "", "provenance": ""},
    "time_context": {"...": "..."},
    "output_features": {"...": "..."},
    "pipeline": {"...": "..."},
    "sequence": {"...": "..."}
  },
  "updated_at": "2026-12-18T..."
}
```

固定 field_id：`identity / sources / time_context / output_features / pipeline /
sequence`。`unresolved` 规范为 `list[str]`，`question` 规范为 `str`；不做业务
schema 校验，避免把 MCP 变成规则引擎。

### 2.2 `state/ir.json`（Hook 独占写）

保留 `tasks`，扩展队列和计数：

```json
{
  "version": 1,
  "tasks": [],
  "hitl_queue": [{"field_id": "sources", "title": "数据来源与关联", "question": "源表用哪张？", "unresolved": []}],
  "hitl_fingerprint": "sha256:...",
  "fingerprint_ask_counts": {"sha256:...": 1},
  "field_ask_counts": {"sources": 1},
  "cleared_fields": {"sources": "<question-hash>"},
  "processed_ask_seq": 12,
  "ir_feedback_digest": "sha256:...",
  "best_effort": false,
  "best_effort_reason": "",
  "last_good_rendered": "",
  "updated_at": "..."
}
```

- `cleared_fields` 从 list 改为 `{field_id: question_hash}`：同一字段后来出现
  **不同问题**时可以重新入队，不会被旧熔断永久压制。
- `last_good_rendered` 存最近一次成功渲染的 IR 文本，供降级使用。
- `best_effort_reason` 用于交付说明和 pending 列表。

### 2.3 `state/ir_last_good.json`（降级快照）

```json
{"fields": {}, "hitl_queue": [], "saved_at": "..."}
```

`read_merged_state` 解析失败时回退 last-good 并标记 `degraded=true`，不返回空
对象。

### 2.4 `state/hitl.json` 扩展

```json
{
  "ask_seq": 12,
  "asks": [
    {
      "seq": 12,
      "call_id": "toolu_xxx",
      "questions": ["...【数据来源与关联】...？"],
      "answers": "...",
      "asked_at": "...",
      "auto": true,
      "action": "IR_QUESTION"
    }
  ]
}
```

- `ask_seq` 在文件根上单调递增，每条 ask 写 `seq`；
- payload 有 `tool_use_id` / `tool_call_id` 就写 `call_id`，IR 同步以 `seq` 为准；
- `asks` 仍只保留最近 20 条，`processed_ask_seq` 保证截断后不会误判新增。

## 3. 写入路径：`update_ir_fields` MCP 工具

```python
@mcp.tool()
def update_ir_fields(fields: dict, replace: bool = False, source: str = "") -> dict: ...
```

- `replace=False` 按 field_id 合并，只覆盖传入字段；
- `replace=True` 用传入字段整体替换；
- 未知 field_id 返回 `ok=false`，避免拼写错误静默丢失；
- 原子写 `state/ir_fields.json`，返回规范化后的字段和 `updated_at`。

调用方：P5 最小方案由**主 Agent 在 metadata recall 之后、调用 nl2sql 之前显式
调用**。不把旧 `fill.py` 搬进 Hook，因为 Hook 不能调模型，且每次 PreToolUse 都
产生模型调用不可接受。后续可新增 `de-agent:ir-extract` 子代理，但 P5 不依赖。

## 4. 队列同步

新增 `servers/common/checks/ir_queue.py`：

```python
def sync_queue(workspace: Path, config) -> IrView: ...
```

`IrView` 包含 `fields / queue / cleared_fields / best_effort / degraded /
answered_fields / fingerprint / changed`。

### 4.1 读取顺序

1. `read_merged_state`：`ir.json` 的 tasks/queue/计数 + `ir_fields.json` 的
   fields；解析失败回退 `ir_last_good.json`；
2. 读取 `state/hitl.json` 的 asks 与 `processed_ask_seq`。

### 4.2 新增答复识别

```text
new_asks = [ask for ask in asks if ask.seq > processed_ask_seq]
```

只处理 `new_asks`，避免历史选表/OUTPUT 答复反复参与熔断。

### 4.3 IR 标记与字段定位

问题文本满足任一条件才算 IR 答复：

- 含 `DataTaskIR`；
- 含 `待确认业务口径` / `未确认口径`；
- 含 `【标题】`，且标题能反查到 field_id。

```python
IR_HITL_USER_TITLES = {
    "identity": "统计主键",
    "sources": "数据来源与关联",
    "time_context": "时间范围",
    "output_features": "输出指标",
    "pipeline": "计算步骤",
    "sequence": "排序与截断",
}
```

有标记但解析不出标题 → `*`（熔断上一轮全部队列字段）；非 IR 问题不参与任何
清队列动作。这是 `e9f514c6` 回归保护。

### 4.4 收集候选问题

只收集 `blocking_fields` 内、`unresolved` 非空、`question` 非空的字段，按
`identity → sources → time_context → output_features` 排序，`max_items` 截断
（默认 2）。

### 4.5 过滤与熔断

1. `cleared_fields` 命中且 question hash 未变化 → 跳过；
2. `field_ask_counts[field_id] >= max_same_field_asks` → 跳过并 fuse；
3. 本轮 IR 答复已覆盖该字段 → 跳过（答后不重复问）；
4. 计算新 queue 的 fingerprint；
5. `fingerprint_ask_counts[fingerprint] >= max_same_fingerprint_asks` → 清空
   队列，`best_effort=true`。

计数只在**门禁真正 deny 时**增加，不用全局 `ask_count`，否则选表和 OUTPUT
问答复会消耗 IR 预算。

### 4.6 状态回写

- `hitl_queue` / `hitl_fingerprint` / `cleared_fields`；
- `processed_ask_seq = max(ask.seq)`；
- `ir_feedback_digest` 只基于最近一次 IR 标记答复：
  `sha256(last_ir_seq + "\n" + question_norm + "\n" + answer)`；
- `best_effort` / `best_effort_reason`。

非 IR 答复不改变 digest，`predates`/stale 判定不会被选表答复误导。

## 5. 门禁接入

### 5.1 模块归属

- `hooks/ir.py::ensure_ir_ready`：IR 初始化 / `require_fields` 检查；
- `hooks/ir.py::guard_ir_question`：读队列并 deny（Task/Agent consumer）；
- `hooks/ir.py::guard_ir_sql_write`：交付 SQL 写门禁；
- `hooks/ir.py::guard_ir_stop`：Stop 门禁；
- `hooks/hitl.py::guard_ir_question`：consumer 启动前的口径复核（caliber）门禁，
  与 `hooks.ir::guard_ir_question` 并列挂到 Task/Agent；前者只保证 caliber 已确认，
  后者只保证 IR 队列已清空。两者分别用 `denial_count("caliber")` 与
  `denial_count("ir_question")` 计预算，互不消耗。

### 5.2 `ensure_ir_ready`

```text
if not ir_enabled: pass
if no ir.json and no ir_fields.json: deny("先初始化 IR")
if require_fields and no ir_fields.json: deny("先写入 IR 字段")
```

`require_fields` 默认 `false`，避免已有任务全部被拦；主 Agent prompt/skill 更新
后再默认开启。

### 5.3 `guard_ir_question`

触发条件：

- `data_task_ir.enabled`；
- `hitl.enabled` 且 `hitl.ir_question.enabled`；
- `auto_resolve=true` 或交互模式（不能沿用 `_interactive()` 一刀切）；
- target 属于 `consumer_tools`。

行为：

```text
view = sync_queue(root, config)
if view.degraded or not view.queue or view.best_effort: 放行
if denial counts >= caps: 写 best_effort，放行
record_denial(...); return deny(reason)
```

reason 必须包含 `DataTaskIR 未确认口径`、每个 `【标题】` 与问题、
“请调用 AskUserQuestion，禁止直接调用 nl2sql / 写交付 SQL”，以及预算耗尽时
“基于已确认口径 best-effort”。

### 5.3.1 口径复核的 consumer 门禁与预算隔离

`hooks/hitl.py::guard_ir_question` 在 nl2sql / check-and-repair-sql 启动前检查
`is_confirmed("caliber")`，未确认时 deny。它只在真正 deny 时
`record_denial(root, "caliber")`，`caliber_review.max_fires` 也按该计数判断；
`hooks/ir.py` 的 IR 队列预算只按 `denial_count("ir_question")` 计算。因此：

- 一次 IR 问答不会消耗 caliber 的 `max_fires`；
- 一次 caliber deny 也不会提前触发 IR 队列的 best-effort；
- 全局 `hitl.budget` 仍以 `ask_count` 作为总提问上限。

两个门禁可能在同一轮同时 deny，但计数与熔断彼此独立，任一条件满足后只影响
自己的 stage。

### 5.4 非交互模式

```text
gate_active = hitl.enabled and ir_question.enabled
              and (not non_interactive or auto_resolve)
```

- `non_interactive=true + auto_resolve=true`：仍 deny，让模型调用
  `AskUserQuestion`，resolver 代答；
- `non_interactive=true + auto_resolve=false`：无法提问，降级放行 + pending 列表。

### 5.5 SQL 写门禁

只对交付 SQL（`create_*/insert_*/alter_*.sql`，排除 `state/nl2sql` 暂存）；
队列非空且未熔断 → deny；与 `guard_caliber_review` 独立，reason 不混写。

### 5.6 Stop 门禁

`Stop` 增加 `hooks.ir:guard_ir_stop`：队列非空且未 `best_effort` → block；已
熔断或 `auto_resolve=false` 的非交互 → 放行，pending 写入交付说明。

## 6. 代答链路

### 6.1 `record_ask` 增加序号

```python
def record_ask(..., call_id: str = "") -> dict:
    state["ask_seq"] = int(state.get("ask_seq", 0)) + 1
    record["seq"] = state["ask_seq"]
    if call_id:
        record["call_id"] = call_id
```

resolver 和 `record_ask_user` 从 payload 提取 `tool_use_id/tool_call_id`；旧调用
不传也能工作。

### 6.2 resolver 识别 IR 问题

- `classification.py` 在关键字分类**之前**判断 IR 标记，新增 `IR_QUESTION`，
  避免被 `OUTPUT_SCHEMA_PREVIEW` / `AMBIGUITY_CLARIFY` 抢走；
- `prompts.py` 增加 `IR_QUESTION` directive，`build_prompt` 加入 IR 字段/队列
  上下文；
- `programmatic_answer` 对 `IR_QUESTION` 返回 `None`，交给 CodeAgent 基于 IR
  字段 + golden SQL + 用户需求回答。

### 6.3 代答后是否更新 IR

| 动作 | 由谁做 | 结果 |
| --- | --- | --- |
| 记录问答 | `record_ask` | `hitl.json` 增加 seq/答案 |
| 清队列 / 熔断 | 下次 `sync_queue` | `cleared_fields`、`processed_ask_seq` 更新 |
| 写回字段值 | 主 Agent 调 `update_ir_fields` | `ir_fields.json` 的 `value/unresolved` 更新 |

自动闭环：

```text
IR 门禁 deny → 模型 AskUserQuestion → resolver 代答 → record_ask(seq)
  → 下次 consumer 前 sync_queue → 清队列/更新 processed_ask_seq → 门禁放行
```

字段值本身不会由 resolver 自动写入：门禁 reason 和 prompt 要求主 Agent 拿到
答复后调用 `update_ir_fields`；后续可加 `de-agent:ir-extract` 子代理。无论哪种，
`sync_queue` 都必须先保证“答后不重复问”，否则主 Agent 忘记写字段会无限追问。

## 7. last-good、reserved 与失败策略

- `sync_queue` 成功后写 `ir_last_good.json`；解析失败回退并 `degraded=true`；
  `guard_ir_question` 对 degraded 默认放行，避免坏文件死锁；
- `guard_ir_question` 不再顺手 `mark_ready("caliber")`，避免 IR 预算误放行口径
  门禁；reserved 绕过全局 budget 但仍受 `max_fires` 约束；
- `best_effort=true` 时门禁放行、`read_ir` 暴露 `best_effort_reason`、交付说明
  列出未确认项、Stop 门禁不再 block。

## 8. 代码落点

| 文件 | 改动 |
| --- | --- |
| `servers/common/checks/ir_state.py` | `read_raw_state` / `read_fields` / `read_merged_state` / `write_fields` / last-good |
| `servers/common/checks/ir_queue.py`（新） | 常量、`IrView`、`sync_queue`、`gate_reason` |
| `servers/checks_server.py` | `update_ir_fields`；`read_ir` 返回合并字段/队列/degraded |
| `hooks/ir.py` | `ensure_ir_ready` + 三个门禁 + `update_ir` |
| `hooks/hitl.py` | 兼容 wrapper、`record_ask_user` 传 `call_id` |
| `servers/common/checks/hitl_state.py` | `record_ask` 增加 `seq`/`call_id` |
| `servers/common/checks/hitl/classification.py` | `IR_QUESTION` |
| `servers/common/checks/hitl/prompts.py` | IR directive + 上下文 |
| `servers/common/checks/hitl_auto_resolver.py` | merged 上下文、`call_id` |
| `hooks/hooks.json` | IR 门禁指向 `hooks.ir` |
| `servers/common/config.py` | `data_task_ir.require_fields`、`ir_question.queue_max_items/failure_policy` |
| `prompts/main.md` / `prompts/hitl.md` / `skills/feature-engineering/SKILL.md` | `update_ir_fields` 调用时机 |

## 9. 测试

- 状态层：合并/替换/未知 field_id/类型规范化；损坏回退；`record_task` 不把
  fields 写进 `ir.json`；last-good 回退。
- 队列层：blocking/unresolved/question 过滤、优先级、截断、标题映射、`*`
  通配、fingerprint/field 熔断、question hash 变化后重新入队。
- 门禁层：队列非空 deny、队列空放行；`non_interactive+auto_resolve` 仍 deny；
  `non_interactive` 且无 auto_resolve 放行；SQL 交付 deny、暂存放行；Stop
  block/best_effort 放行。
- `e9f514c6` 回归：`sources` unresolved → 非 IR 选表答复 → `sources` 仍在队列
  → 带 `DataTaskIR` + `【数据来源与关联】` 答复 → 清出队列；非 IR 答复推进
  `ask_seq` 但不改变 `ir_feedback_digest`。

## 10. 实施顺序

1. 状态层 + MCP 工具，先只读写字段不接门禁；
2. 队列同步纯函数 + `read_ir` 展示，用单测验证“非 IR 不清队列”；
3. 门禁接入，先默认关闭或只在测试 workspace 开启；
4. 代答链路（`IR_QUESTION`、prompt、seq/call_id）；
5. 熔断/last-good/reserved；
6. Prompt/skill 接线；
7. evo-eval 小样本回归：IR 未决阻断 nl2sql、代答后放行、非 IR 答复不误清。

`enable_ir_hitl` 保留为可配置开关，建议先关闭；`e9f514c6` 回归和一轮 eval
通过后再默认开启，避免 P5 一上来改变所有现有任务的执行路径。

## 11. P5.1–P5.4：模板与结构校验落地

P5 状态机只保证“未决口径能拦住、答完能继续”，不保证字段内容符合旧 IR 契约。
因此补入模板层，保持与旧分支一致的字段结构：

| 阶段 | 落点 | 内容 |
| --- | --- | --- |
| P5.1 | `skills/feature-engineering/references/data_task_ir_templates.yaml` | 原样移植旧 `templates.yaml`（1644 行，template_version 1.2.0）：`contract` / `consistency_contract` / `predicate_protocol` / 6 个字段的 `field_instructions`、`writable_template`、`value_schema` |
| P5.1 | `skills/feature-engineering/references/data_task_ir_schema.md` | 路由索引：按字段给 YAML 行区间，只读当前字段；汇总跨字段硬规则与写入协议 |
| P5.2 | 同一 YAML | 18 个 few-shot 原样保留；`data_task_ir_schema.md` 规定 few-shot 只演示协议、禁止复制业务值 |
| P5.3 | `servers/common/checks/ir_schema.py` | 加载 catalog，按 `value_schema` 递归校验 `value` 的 type/object/array/enum/required/additionalProperties/minLength |
| P5.3 | `servers/checks_server.py::update_ir_fields` | 返回 `schema_ok` / `schema_warnings`；`strict=true` 时结构不合法返回 `ok=false`（`error=schema_invalid`），默认只告警不阻断 |
| P5.4 | `servers/checks_server.py::read_ir` | 返回 `schema_status`（`ok`/`warnings`/`unchecked`）、`schema_warnings`、`template_version` |
| 接线 | `SKILL.md` / `prompts/main.md` / `prompts/hitl.md` | 写字段前先读 schema 索引；收到代答后按模板写回 |

设计取舍：

- 不让 Hook 或 MCP 调用模型；模板只作为主 Agent 的只读规范，校验只做结构，
  不做业务裁决；
- 不把 1644 行塞进常驻 prompt，按字段区间读取，避免上下文膨胀；
- 默认不硬拒绝，避免存量自由格式字段把任务卡死；需要严格模式时由调用方传
  `strict=true`。

## 12. P6–P10：渲染、语义检查、提取、会话与复核

P5 解决“结构与门禁”，但消费端还需要确定性的渲染契约、语义告警、字段抽取
路径和多轮上下文。P6–P10 全部实现为纯函数模块或只读子代理，Hook 仍不调用
模型、不合成工具调用。

| 阶段 | 落点 | 职责 |
| --- | --- | --- |
| P6 | `servers/common/checks/ir_render.py` | 字段渲染、`expand_output_features`（flat/cartesian + `attach_rank`）、最终输出列契约、逐特征聚合粒度契约、去重约束、HITL 文案 humanize、复核摘要 |
| P6 | `servers/checks_server.py` | `render_ir(constraints=False)` MCP 工具；`read_ir` 返回 `rendered_context` |
| P7 | `servers/common/checks/ir_semantic.py` | JOIN 关联键误当主键、`list_agg` 无证据、`aggregation.kind` 非法、小时分区（pt_d/pt_h）不完整、时间/过滤列不在已知 schema |
| P7 | `servers/checks_server.py` | `update_ir_fields` 返回 `semantic_ok`/`semantic_warnings`；`read_ir` 返回 `semantic_status`/`semantic_warnings` |
| P8 | `agents/ir-extract.md` | `de-agent:ir-extract` 子代理：按 `data_task_ir_schema.md` 路由读模板，用元数据证据逐字段写 IR，禁止写 SQL，完成后 `render_ir` 自检 |
| P9 | `servers/common/checks/ir_session.py` | `state/ir_session.json` 的 query/feedback 时间线；`context()` 在 UserPromptSubmit 注入历史原话与答复 |
| P10 | `servers/common/checks/ir_caliber.py` | 已确认口径摘要 + 待确认业务口径；`review_reason()` 提供给 `guard_caliber_review` 的 deny reason |

### 12.1 渲染契约（P6）

- 入参兼容 `{field_id: entry}` 与 list；只渲染已确认值，`unresolved` 时只剪
  掉 `None`/空容器，不删除非空已确认值；
- `expand_output_features` 支持 `flat`/`cartesian`；`attach_rank=true` 时按维度
  追加百分位排名列，保持旧版输出列语义；
- 输出列契约与逐字段聚合粒度契约原样移植，避免“渲染文本对、建表列不对”；
- `render_ir` 只读，不写状态；`read_ir.rendered_context` 便于主 Agent 在写
  SQL 前核对。

### 12.2 语义检查（P7）

- 检查只产警告，不修改字段、不阻塞本轮；`update_ir_fields` 与 `read_ir` 都
  暴露告警，主 Agent / `ir-extract` 负责修正；
- 小时分区检查区分“单小时（pt_d+pt_h）”与“当天全部小时（仅 pt_d）”，并识别
  自相矛盾的声明；
- schema 列检查只作用于已提供 `schema_by_table` 的场景，未确认 schema 时不误报。

### 12.3 提取子代理（P8）

- 字段抽取需要模型与元数据工具，因此不塞进 Hook，而由
  `de-agent:ir-extract` 承担；
- 子代理只调用 metadata 召回、`read_ir`、`update_ir_fields`、`render_ir` 与
  只读文件工具，不调用 nl2sql、不写交付 SQL；
- 未确认信息写 `unresolved`/`question`，交由 IR 门禁走 AskUserQuestion。

### 12.4 会话继承（P9）

- `record_turn` 持久化每轮用户原话（幂等），`sync_feedback` 吸收
  `state/hitl.json` 的新答复；
- `context()` 只回放“历史任务原话 / 该轮用户答复 / 本轮原话”，不做
  continue/new 的 LLM 判定——任务关系仍交给 `get_task_context` 与
  `task-router`；
- 旧口径只作参考，仍需按当前要求核验，避免把历史答案当成本轮事实。

### 12.5 口径复核（P10）

- `review_context` 汇总已确认口径与待确认项，`review_reason` 生成结构化 deny
  reason；
- `guard_caliber_review` 与旧 `guard_ir_question` 在有 workspace 时使用该摘要，
  读取失败回退通用文案，不影响门禁可用性。

### 12.6 验证

- `pytest tests/test_ir_queue.py`：渲染、cartesian+`attach_rank`、语义告警、
  session、caliber 复核等用例通过；
- `ruff check` 新增/修改文件全部通过；相关 Hook / MCP 测试套件除本地
  `config.json` 的 `non_interactive=true` 导致的既有用例外均通过。

### 12.7 答复写回闭环

只清队列不等价于 IR 已更新。`sync_queue` 在吸收 IR 答复时为字段记录一条
`pending_answer_fields` 快照（value/unresolved/question 的 digest），门禁在
“已答复但字段未变化”时继续 deny，直到 `update_ir_fields` 真正改变字段。

- `pending_answer_fields` / `pending_answer_counts` 存于 `state/ir.json`；
- `update_ir_fields` 写回后调用 `reconcile_pending_answers`，字段 digest 变化
  才清除 pending；
- `read_ir` 返回 `pending_answers`，并同步队列；
- 只改 `rationale` 不改变 digest，不能绕过写回门禁；
- `max_unapplied_answer_asks`（默认 2）限制重复拦截次数，超过后放弃等待，
  避免模型不写回时死锁；
- `ir_caliber.review_context` 改用同步后的队列，已答复问题不再出现在
  “待确认业务口径”，但仍会以“已答复但尚未写回”列出。

## 13. 尚未落地的 IR 后续工作

以下内容来自旧分支 `dev_fix_post_answer_fuze` 的迁移设计，当前**未实现**，
仅作为后续落点记录；不要把它们当成已生效行为。

### 13.1 读侧门禁：readbook / 调度变量 / annotated 隔离（P4）

目标：SQL 写入门禁除了 IR 队列与 caliber，还要确认“写 SQL 前读过对应口径”。

- `hooks/hooks.json` 增加 `PostToolUse` 的 `Read` matcher，把已读文件、
  readbook 是否满足、scheduler-variables 是否已读写入
  `state/read_state.json`；
- `PreToolUse Read` 增加 annotated 隔离：只允许读 confirmed / locked 源表对应的
  `annotated_tables/<table>.md`，阻断近名兄弟表；
- `PreToolUse Write|Edit` 对 `create_*/insert_*.sql`：
  - 未读对应表级 readbook 口径 → deny；
  - 轨迹像滚动/多日窗口但未读 `scheduler-variables.md` → deny；
- 发明 `${date-N}` 等未知宏继续由静态规则 `UNKNOWN_SCHEDULER_MACRO` 兜底。

### 13.2 confirmed-table schema 绑定强化（4.6）

当前 `ir_semantic` 对 IR 中超出已知 schema 的时间/过滤列只产生
`semantic_warnings`，不阻断；`state/confirmed_tables.json` 已由选表答复写入，
但尚未与 IR 字段/SQL 源表做强绑定。

后续：

- IR `time_context` / filters / `sources` 引用的列必须属于已确认表 schema；
- 源表引用必须落在 confirmed / locked 集合内；
- SQL 静态检查对未知列继续报 `METADATA_COLUMN_UNKNOWN`；
- schema 来源复用 metadata evidence，**不在 Hook 进程内调 `get_table_schema`**。

### 13.3 IR 自动证据采集、一致性门禁与定向修复

旧 `ir_hooks` 除字段写入外还有三块能力，当前由模型/子代理手工完成：

- **自动证据采集**：从 metadata evidence 自动提取表/列/JOIN 并回填 IR
  `sources`，减少主 Agent 手工抄写；
- **LLM 一致性门禁**：在 nl2sql 前对 IR 字段与用户原话/历史 SQL 做一次一致性
  判断，冲突时定向提问；
- **定向修复**：门禁 deny 时只指出需要修的字段与证据缺口，由 `ir-extract`
  （或定向 MCP 工具）修复，而不是重新全量抽取。

宿主适配约束：Hook 不能调模型、不能合成工具调用，因此一致性判断仍由主 Agent /
`de-agent:ir-extract` 承担；Hook 只负责读状态、给出结构化缺口与门禁。

### 13.4 交付序列复检与未使用 confirmed 表提醒（P6）

- 命中 `SEQUENCE_*` 规则时最多强制修复 2 次，之后继续 block；计数写
  `state/sequence_repair_guard.json`；
- confirmed 表未被任何交付 SQL `FROM/JOIN` 引用时在交付阶段提醒。

### 13.5 reserved caliber ask（4.4 第 8 条）

- `hitl.budget` 耗尽时仍为 caliber 保留一次提问额度；
- pending 文案避免把宽表诱导成窗口行维窄表。
