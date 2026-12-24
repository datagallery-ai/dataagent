---
search:
  exclude: true
---

# REST 接口调用 · 接口清单

[REST 接口调用 · 接口清单](1.3-http-ag-ui.md#sessions-and-runs)

<script>
{
  const link = document.currentScript.previousElementSibling.querySelector("a[href]");
  const target = new URL(link.href);
  target.search = location.search;
  if (location.hash !== "#rest-api") target.hash = location.hash || target.hash;
  location.replace(target);
}
</script>

## 浏览器后台运行与最后一问编辑

浏览器宿主可在 `POST /api/v1/runs` 的原 AG-UI 请求中设置 `background: true`。
此模式由 Runtime 持有执行任务，关闭 HTTP/SSE 连接不会停止模型或工具；
显式停止仍使用 `POST /api/v1/runs/{runId}/cancel`。原有客户端省略该字段时维持原连接生命周期。

- `GET /api/v1/runs/{runId}` 返回 `{runId, threadId, status}`。
- `GET /api/v1/runs/{runId}/events?after=N` 续传序号大于 N 的 SSE 事件，事件带 `id:`。
- 相同 run ID 和相同请求重复 POST 只订阅已受理任务；不同输入复用 ID 返回 409。
- 回放按实例和用户隔离。每轮保留最近 10,000 条、约 32 MiB 事件（至少最新单个事件），最近 256 个结束运行保留正文；幂等记录不随正文删除。
- 过期窗口返回 410，客户端应读取会话快照；超前游标返回 409。Runtime 重启后未完成任务为 interrupted，不自动重执行工具。

`GET /api/v1/sessions/{threadId}` 的 `editableMessageId` 指示可编辑的最后一条用户消息。
使用新的 run ID、单条修改后的用户消息和 `editMessageId` 重新提交，Runtime 从该问题开始前的检查点继续，
会话 ID 不变且前文保留。运行中或更早消息不能编辑；没有记录起点的历史消息不开放编辑。
这不是 fork，也不会撤销已经发生的外部写入。

`POST /api/v1/session-title` 接收 `{"question":"..."}`，返回 `data.title`。
这是单次辅助模型调用，无工具、无会话写入；输入上限 2,000 字符、输出上限 64 Token、超时 12 秒、并发上限 4。
失败返回 503，宿主应保留首问摘录，不能因此阻断主任务。

`GET /api/v1/sessions/{threadId}/outputs/download?path=...` 下载会话产物，使用 attachment 响应，沿用预览接口的路径和隔离约束。
