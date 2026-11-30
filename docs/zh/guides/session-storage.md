<a name="session-storage"></a>

# 用 SQLite 检查会话记录

本文说明如何只读检查会话索引、输入输出绑定和 LangGraph 检查点，以及怎样读取已经保存的消息。先确认运行进程实际使用的 [查找 Home 目录与运行文件](home-layout.md)，再检查其中的文件。

<a name="two-databases"></a>

## 两个数据库各自保存什么

| 文件与表 | 内容 | 用途 |
| --- | --- | --- |
| `runtime/sessions.sqlite` → `sessions` | 用户、线程、标题、时间、状态、最后的运行号和检查点 ID | 服务端会话列表及续接位置 |
| 同库 → `session_bindings` | `(user_id, thread_id)` 对应的 `output_dir` 和 `workspaces` | 输入目录与最终产物目录绑定 |
| 同库 → `submitted_runs` | 只有 `thread_id`、`run_id` | 判断轮次是否重复提交 |
| `runtime/checkpoints.sqlite` → `checkpoints` | 检查点及其父 ID、命名空间、序列化的图状态和元数据 | 恢复图执行，读取对应状态 |
| 同库 → `writes` | 检查点关联的任务、通道与序列化写入 | 保存步骤中的中间写入，支持恢复 |

这不是两个独立的聊天消息库。`sessions.title` 是首次提交文本合并空白后的前 100 个字符，后续轮次不重写它；索引没有整段聊天正文。真实消息与其他图状态由 checkpointer 保存，产物和卸载正文还可能位于数据库之外。

Server 使用 SQLite checkpointer。直接使用 SDK 时，`create_agent(checkpointer=None)` 不会自动建立 `checkpoints.sqlite`，但会话绑定仍可写入 `sessions.sqlite`；SDK 也不维护服务端的 `sessions` 和 `submitted_runs` 表。因此文件或某张表不存在时，先确认入口和持久化方式。

<a name="locate-files"></a>

## 确认 Home 和打开方式

以 Server 启动时的 `DATAAGENT_HOME` 为准，默认 `~/.dataagent`。服务就绪时，`GET /healthz` 的 `conversation.home` 和 `conversation.user` 可帮助核对。客户端与后端不在同一机器时，检查后端所在机器。把下面的绝对路径替换成实际 Home：

```bash
agent_home='/absolute/path/to/dataagent-home'
session_db="$agent_home/runtime/sessions.sqlite"
checkpoint_db="$agent_home/runtime/checkpoints.sqlite"
ls -l -- "$session_db" "$checkpoint_db"
```

下面使用 SQLite CLI 的 `-readonly`，避免路径写错时创建新库。所有 SQL 中的 `replace-with-thread-id` 和 `replace-with-checkpoint-id` 都是示例值，执行前替换成实际 ID；用户示例使用 `default`。

```bash
sqlite3 -readonly -header -column "$session_db"
```

进入提示符后先查看实际结构：

```text
.tables
.schema sessions
.schema session_bindings
.schema submitted_runs
```

<a name="inspect-session-index"></a>

## 查会话、绑定和已提交轮次

先列出当前用户的最近会话：

```sql
SELECT user_id, thread_id, title, status, updated_at,
       last_run_id, last_checkpoint_id
FROM sessions
WHERE user_id = 'default'
ORDER BY updated_at DESC, thread_id DESC
LIMIT 20;
```

查看指定会话及时间的真实存储类型：

```sql
SELECT user_id, thread_id, status, last_run_id, last_checkpoint_id,
       created_at, typeof(created_at) AS created_storage,
       updated_at, typeof(updated_at) AS updated_storage
FROM sessions
WHERE user_id = 'default' AND thread_id = 'replace-with-thread-id';
```

两个时间字段是 UTC ISO 8601 **文本**，例如 `2026-11-27T10:00:00+00:00`，不是 Unix 秒数。原始状态可为 `running`、`completed`、`error`、`interrupted`、`waiting_for_input`；A2A 等待人工反馈时内部还使用 `waiting`，REST 会将其显示为 `interrupted`。

`last_checkpoint_id` 是服务端记录的续接位置，不等于“最后成功完成整轮”的位置：失败或取消后，如果已有可保存的消息，也可能更新它。`last_run_id` 是宿主轮次号，不能拿它替代检查点 ID。

输入输出绑定按用户与线程共同定位：

```sql
SELECT user_id, thread_id, output_dir, workspaces,
       typeof(workspaces) AS workspaces_storage
FROM session_bindings
WHERE user_id = 'default' AND thread_id = 'replace-with-thread-id';
```

`workspaces` 是 JSON 文本数组，如 `[{"name":"inputs","path":"/srv/inputs"}]`；`output_dir` 是该会话最终产物目录的绝对路径。只读检查不要修改这些绑定。SDK 可能只有绑定而没有服务端会话索引行。

查看已提交的轮次：

```sql
SELECT thread_id, run_id
FROM submitted_runs
WHERE thread_id = 'replace-with-thread-id'
ORDER BY run_id;
```

该表没有时间、状态、消息或结果列。这里按 ID 排序，不能据此判断提交先后或还原聊天顺序。服务端同一 Home 内的 `sessions.thread_id` 还有唯一约束，不能由不同用户重复占用。

<a name="inspect-checkpoints"></a>

## 查检查点是否存在及其元数据

先退出当前 CLI，再只读打开另一个库：

```text
.quit
```

```bash
sqlite3 -readonly -header -column "$checkpoint_db"
```

```text
.tables
.schema checkpoints
.schema writes
```

当前锁定的 SQLite saver 使用以下结构：

| 表 | 列及主键 |
| --- | --- |
| `checkpoints` | `thread_id`、`checkpoint_ns`、`checkpoint_id`、`parent_checkpoint_id`、`type`、`checkpoint`、`metadata`；主键是前三列 |
| `writes` | `thread_id`、`checkpoint_ns`、`checkpoint_id`、`task_id`、`idx`、`channel`、`type`、`value`；主键是前五列 |

按线程统计各命名空间的检查点：

```sql
SELECT checkpoint_ns, COUNT(*) AS checkpoint_count
FROM checkpoints
WHERE thread_id = 'replace-with-thread-id'
GROUP BY checkpoint_ns
ORDER BY checkpoint_ns;
```

根图的 `checkpoint_ns` 是空字符串 `''`；子图可以有非空命名空间。不要把不同命名空间的“最新一条”混在一起。

查看根图最近的检查点及元数据。本查询需要 SQLite 的 JSON 函数：

```sql
SELECT checkpoint_id, parent_checkpoint_id, type,
       typeof(checkpoint) AS checkpoint_storage,
       length(checkpoint) AS checkpoint_bytes,
       typeof(metadata) AS metadata_storage,
       CASE WHEN json_valid(metadata) THEN json(metadata) END AS metadata_json
FROM checkpoints
WHERE thread_id = 'replace-with-thread-id' AND checkpoint_ns = ''
ORDER BY checkpoint_id DESC
LIMIT 10;
```

当前默认 serializer 将 `checkpoint` 保存为标记了 `type` 的二进制数据，通常是 `msgpack`。`metadata` 虽也声明为 BLOB，saver 写入的是 UTF-8 JSON 字节，常见字段有 `source`、`step` 和 `parents`。`step` 是图执行步数，不是用户对话轮数；这些表没有单独的 `created_at` 列。

不要把 `checkpoint` 或 `writes.value` 用 `CAST(... AS TEXT)` 当作 JSON 解读。按 `typeof`、`type` 和实际序列化格式区分。若本机 SQLite 不支持所需 JSON 函数或不接受 JSON 字节值，可先去掉元数据表达式查看 ID、类型与长度，再使用下节的原生接口读取。

将索引中的 `last_checkpoint_id` 连同线程、根命名空间一起核对：

```sql
SELECT EXISTS (
    SELECT 1 FROM checkpoints
    WHERE thread_id = 'replace-with-thread-id'
      AND checkpoint_ns = ''
      AND checkpoint_id = 'replace-with-checkpoint-id'
) AS saved_checkpoint_exists;
```

结果 `1` 表示这个复合键有记录，`0` 表示没有。只按 `checkpoint_id` 或 `run_id` 查是不完整的关联。本流程无需 `ATTACH`，从索引复制线程和检查点 ID 即可。

按同一个复合键查看步骤写入的摘要，不尝试直接解码消息：

```sql
SELECT task_id, idx, channel, type, length(value) AS value_bytes
FROM writes
WHERE thread_id = 'replace-with-thread-id'
  AND checkpoint_ns = ''
  AND checkpoint_id = 'replace-with-checkpoint-id'
ORDER BY task_id, idx;
```

`writes` 行是任务与通道的写入记录，不是一行一条用户聊天。检查点的两张表没有 `user_id` 列；SDK 多用户共享同一个 checkpointer 时，调用方必须安排线程隔离。

<a name="read-messages"></a>

## 查看实际保存的消息

已有 Server 时，优先读取会话详情，将地址和线程 ID 换成实际值：

```bash
curl --fail-with-body --silent --show-error \
  http://127.0.0.1:8790/api/v1/sessions/replace-with-thread-id
```

响应在 `data` 中包含会话信息、AG-UI 格式的 `messages`、`pendingInteractions` 和 `notice`。GET 不发起新的模型运行；它可能打开会话绑定、校验依赖并装配会话图，然后读取图状态。它优先取索引记录的检查点；索引没有 ID 才取该线程的最新根图状态。运行中读取也遵循此规则，可能仍显示前一个续接点。详情接口没有消息条数 `limit` 参数；会话列表的 `limit` 不用于分页消息。404 表示当前服务端用户下未找到会话，绑定无法打开时可返回 409。详见[REST API 参考 · 读取会话](../reference/rest-api.md#session-detail)。

在已连接**同一个持久化 checkpointer** 的 SDK 宿主中，可让 LangGraph 重建对应状态，以下代码接续现有 `agent`：

```python
thread_id = "replace-with-thread-id"
config = {
    "configurable": {
        "thread_id": thread_id,
        "checkpoint_ns": "",
        "checkpoint_id": "replace-with-checkpoint-id",
    }
}
snapshot = await agent.graph_for(thread_id).aget_state(config)
messages = snapshot.values.get("messages", [])
```

索引没有检查点 ID 时，省略 `checkpoint_id` 读取线程头。`graph_for` 及宿主条件见 [Python API 参考 · 宿主接口（dataagent.host）](../reference/python-api.md#host-api)。底层 saver 的 `get_tuple` / `aget_tuple` 返回检查点、元数据与待提交写入，并按 `type` 使用对应 serializer；原始 `channel_values` 可能包含需要重建的通道状态，不能把它当成已整理的完整消息列表。

不要为了只读查看而新建 saver 连接运行库：SQLite saver 的首次读取会调用 `setup()`，其中有 WAL 和建表操作。需要离线解码时，对可信、完整的备份使用与写入方一致的 saver、serializer 和图定义。

每个检查点代表一个执行步骤，不一定是一整轮结束；自动摘要、消息裁剪和长正文卸载也会改变有效消息。因此既不能把所有检查点的消息简单拼接，也不能保证最新状态含一份完整聊天全文。被卸载正文应按保存的文件路径查看。图状态、[上下文压缩机制](../../development/architecture/context-compression.md)和[查找会话产物与恢复会话](sessions-and-outputs.md)需要一起理解；逐轮执行过程看[用执行轨迹对接评测框架](trace-evaluation.md)。

<a name="without-sqlite-cli"></a>

## 没有 SQLite CLI 时

可用 Python 标准库以 `mode=ro` 打开同一文件。下面先列出表与实际建表语句，再查询会话索引；不会创建或更新运行库：

```bash
python3 - "$session_db" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

path = Path(sys.argv[1]).resolve(strict=True)
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
    db.row_factory = sqlite3.Row
    for row in db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"):
        print(row["name"], row["sql"])
    for row in db.execute(
        "SELECT user_id, thread_id, status, last_checkpoint_id FROM sessions WHERE user_id=?",
        ("default",),
    ):
        print(dict(row))
PY
```

检查 `checkpoints.sqlite` 时，传入 `$checkpoint_db`，并将末尾查询换成上面的检查点 SELECT；在 Python 中可把示例 ID 改为 `?`，通过参数元组传入。Python 的 `bytes` 返回值不代表损坏，也不代表 JSON。

<a name="consistent-reading"></a>

## 一致性与备份

只读连接不会改业务记录，但运行中的服务仍会写入，两库的独立查询不构成跨文件的同一时刻快照。先记下线程、检查点及查询时间，避免把前后两次读取当成严格一致的结果。

备份或迁移前，协调停止同一 Home 的后端及 SDK 写入，并一起保留两库、绑定和被状态引用的产物。`checkpoints.sqlite` 使用 WAL；只复制正在写入的主文件可能漏掉已提交数据。不要删除 `-wal` / `-shm` 文件来“修复”查看结果。更多边界见[状态与存储](../../development/architecture/state-and-storage.md)。

实现依据：[会话索引](../../../dataagent/server/sessions.py)、[目录绑定](../../../dataagent/bootstrap/paths.py)、[会话读取](../../../dataagent/server/app.py)。SQLite saver 版本以仓库 [uv.lock](../../../uv.lock) 为准。
