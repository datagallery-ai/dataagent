# HITL 演示：订单分析与命令授权

两个插件可以分别启用。建议先跑一次数据质量检查，再读对应的 Handler。

## 启动

在仓库根目录准备 Python 环境。模型需要支持工具调用，演示并行分支还要求模型能在一条回复中生成多次工具调用。在环境变量或 `~/.dataagent/.env` 中配置 `LLM_MODEL`、`LLM_BASE_URL` 和 `LLM_API_KEY`。

```bash
uv sync --frozen --group dev
.venv/bin/python examples/hitl/run.py
```

如需指定其他环境文件，可追加 `--env-file /path/to/model.env`。也可以使用下面的命令向已有的 HITL 客户端提供后端服务。

```bash
.venv/bin/dataagent serve --config examples/hitl/config.example.yaml
```

终端脚本每次创建一个新会话，用内存 Checkpoint 演示暂停和恢复。每题输入选项编号或文字，一批收齐后脚本才提交，下一批继续提问。退出后无法从该脚本恢复。报告保存在启动时打印的会话输出目录。

## 三个演示任务

### 1. 并行检查和串行决策

直接运行脚本即可。主模型在一次响应中分别调用两次 `data-analysis__profile_orders` 时，可以看到下面的过程。

| 分支 | 第一批 | 第二批 |
| --- | --- | --- |
| 线上 | 64 条记录里有 4 条旧版本，决定保留哪个版本 | 没有其他问题 |
| 线下 | 60 条记录里有 3 笔大额订单，决定是否排除 | 根据上一题决定询问如何处理缺失地区 |

线下 5 笔缺失地区的订单中有 2 笔是大额订单。保留大额订单会问如何处理 5 笔，排除大额订单则只需要处理 3 笔。后一种情况下，按门店补全 2 笔，还有 1 笔地区未知。

两个分支的题目显示顺序可能变化。若模型分两次调用检查工具，问题会分批到达。下方的离线测试可以稳定复现两题再一题的流程。

### 2. 自主澄清、查询审核、交付和重做

```bash
.venv/bin/python examples/hitl/run.py '帮我按地区分析近 30 天订单的销售情况。口径不清楚的地方先问我，最后交付分析报告和汇总 CSV。'
```

1. 用户没给出来源，先选合并两个来源。模型可以自主询问销售额口径，试着回答“用实付减退款，单列退款额”。
2. 线上保留最新版本，线下排除大额订单、按门店补全地区。分支汇合后，决定线上收货地和线下门店所在地是否统一。
3. 审核模型生成的 SQL。可以输入“先只看华东”，原查询会跳过，模型重新规划。选择取消则结束本轮。
4. 报告和 CSV 生成后，输入“把排除的大额订单加回来，对比两种口径”。模型可用 `include_outliers=true` 重新查询，审核时会明确说明。新文件使用新名称，旧版本保留。

模拟数据覆盖最近 30 天。工具按本轮决定清洗副本，每次查询都构建独立的 SQLite 内存库，只接受单条只读查询，最多返回 200 行。每次先查一次，再单独调用报告工具，交付最近的查询结果。数字、缺失值和文件来自实际计算。模型负责选择工具、解释取舍、写 SQL 和报告，因此实际问题、调用次数和结果会有差异。

### 3. 独立的 Shell 审批

```bash
.venv/bin/python examples/hitl/run.py '请用 execute 分两次依次执行 printf first > demo.txt 和 printf second > demo.txt。等第一条成功后再发起第二条。'
```

每次调用都需要单独授权。第二条命令如果获得许可，且文件已存在，才会继续询问能否覆盖。尝试拒绝或改用新文件名，观察模型收到反馈后的行为。

**只批准已核对的命令。** 原生 execute 使用宿主权限。覆盖检查只演示简单的重定向、cp、mv、zip 和 Python 脚本的 --output 参数，不解析复杂 Shell 语法，也不限制其他写入工具。仅启用数据插件时没有 Shell 授权保护。

## 阅读代码

[config.example.yaml](config.example.yaml) 的 `plugins.enabled` 控制启用哪些插件，`plugins.paths` 指向对应插件目录。若只想学习一个插件，保留它的 enabled 列表项即可。两个清单分别声明 [通用审批](general-guard/.plugin.yaml) 和 [数据分析](data-analysis/.plugin.yaml)。

| 阶段 | 入口 | 阅读重点 |
| --- | --- | --- |
| before_tool | [bash_approval.py](general-guard/bash_approval.py) | 最简单的处理器。只有明确允许才会放行，按 priority 从小到大串行审批 |
| before_agent | [workflow.py](data-analysis/workflow.py) 的 DataSourceSelection | 根据本轮请求判断是否缺少来源 |
| model_request | [instructions.md](data-analysis/instructions.md) | 模型自主调用框架工具 request_human_feedback。提问单独发出，得到回答再规划业务工具 |
| after_tool | [quality.py](data-analysis/quality.py) 和 [questions.py](data-analysis/questions.py) | 三个策略分别实现 trigger_policy，复用 DataChoice 的问题构造和回答处理 |
| before_model | [workflow.py](data-analysis/workflow.py) 的 DataConsistencyReview | 两个来源都有结果后才检查地区口径 |
| after_model | 同文件的 QueryPlanReview | 从最新 AIMessage 读取工具计划，在执行多源、复杂或对比查询前审核 |
| after_agent | 同文件的 DeliveryReview | 只复核本轮生成且尚未处理的报告，允许 replan 回到模型 |

业务问题由规则计算事实和候选操作，辅助模型结合任务生成提问。选项直接映射为业务值，自由文本可由模型识别为等价选项。无法匹配时返回 replan。辅助模型失败仍可通过原始事实和按钮继续。Shell 授权不使用模型推断。所有问题都由人回答。

[tools.py](data-analysis/tools.py) 通过 Command 同时返回 ToolMessage 和业务状态更新。[state.py](data-analysis/state.py) 用字典合并并行分支提交的不同键，每个新任务重置本插件状态。[orders.py](data-analysis/orders.py) 展示如何把决策应用到实际数据。[run.py](run.py) 展示客户端如何按 interrupt ID 一次提交整批回答。

## 离线验证

```bash
.venv/bin/python -m pytest -q tests/test_hitl_example.py
```

[测试](../../tests/test_hitl_example.py) 使用可控的模型回复和真实的 Agent 图、插件、SQLite 与临时文件。Shell 测试记录调用，不执行系统命令。
