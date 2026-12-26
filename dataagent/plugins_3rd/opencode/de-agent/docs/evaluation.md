# 评测与隔离

评测使用 `scripts/m5_eval.py`，默认开启严格读取隔离。评测时一题一个 workspace，通过 `DE_AGENT_WORKSPACE` 精确指定，不会产生任务子目录。

DataOps 默认开启，真实验证需要服务和鉴权。仅评测本地生成且没有 DataOps 服务时，运行前设置 `DATAOPS_ENABLED=false`。M5 不会自动关闭 DataOps 或 DataTaskIR。

## 非交互模式

评测 / headless（`codeagent -p`）时不能真的问人，需要打开非交互模式：

```bash
export DE_AGENT_NON_INTERACTIVE=1
```

等价于在 `config.json` 中设置：

```json
{
  "interaction": {
    "non_interactive": true
  }
}
```

非交互模式下 `AskUserQuestion` 会被 Hook 拒绝，模型按最保守假设继续，并在交付时输出 `pending_confirmations`。

如果希望评测时保留完整 HITL 流程、由模型自动代答而不是直接跳过，可改用自动代答模式：

```bash
export DE_AGENT_HITL_AUTO_RESOLVE=1
```

细节见 [HITL 自动代答迁移设计](hitl-auto-resolver.md)。

## 读取隔离

评测需要限制读取范围，避免读到其他 workspace 或 golden 数据：

```bash
export DE_AGENT_READ_SCOPE=on          # 开启目录限制
export DE_AGENT_READ_SCOPE_STRICT=1    # 严格模式：只允许当前 workspace 与 skills/
```

注意：`DE_AGENT_READ_SCOPE=on` 是**开启**限制，不是关闭；不设置时默认不限制目录。

严格模式下，Bash 的 `find` 只允许搜索当前任务工作区和插件的技能目录。省略搜索起点或使用 `.` 时，按命令的实际工作目录判断。指定多个起点时，所有起点都必须在允许范围内。M5 以当前题目的工作区启动进程，可以直接用 `find . -name '*.sql'`。

Hook 会解析起点的符号链接，拒绝指向范围外的起点、递归跟随链接的选项和无法静态确定的搜索范围。使用动态命令替换或切换目录后再做相对搜索时，请改用明确的绝对路径。该检查只覆盖工具调用，不提供操作系统级隔离。

## 历史 SQL

历史 SQL 检索默认关闭。评测前可分别准备两份语料，避免刷新时互相覆盖。以下命令从插件根目录执行。

```bash
export DE_AGENT_HISTORY_SQL_ENABLED=1

# 默认语料，不按验证状态过滤
export DE_AGENT_HISTORY_SQL_CORPUS="$HOME/.cac/de-agent/history_sql"
python scripts/download_history_sql.py --if-enabled

# 仅收录已验证的 SQL
export DE_AGENT_HISTORY_SQL_CORPUS="$HOME/.cac/de-agent/history_sql_verified"
python scripts/download_history_sql.py --if-enabled --verified-only
```

运行 M5 时，`DE_AGENT_HISTORY_SQL_CORPUS` 指向哪份语料，就使用哪份。执行完上面两组命令后，当前终端使用已验证语料。要切回默认语料，重新设置第一组的目录即可。要关闭历史 SQL 检索，设置 `DE_AGENT_HISTORY_SQL_ENABLED=0`。

`--verified-only` 仅传给下载脚本。若过滤后没有可用 SQL，检索返回 `not_ready`，评测时应与检索未命中区分。详见[历史 SQL 语料](configuration.md#历史-sql-语料)。

## 运行

```bash
python scripts/m5_eval.py --help
```

仓库中的 `tasks.json` 是格式示例。实际题集和结果目录请放在仓库外。

```bash
python scripts/m5_eval.py --tasks "<题集路径>" --out "<结果目录>" --count 33 --jobs 2 --generate-only
```
