# 运行 nl2sql-react ver6.4

插件默认不启用。本目录 [config.yaml](config.yaml) 选择独立的 `nl2sql-react-example` 副本；
在其 `.plugin.yaml` 中配置业务参数，数据库路径可通过环境变量填写。
功能、预算、结果选择及配置边界见 [插件说明](../../dataagent/plugins/nl2sql-react/README.md)。

## SDK 示例

在仓库根目录的 Python 3.12 环境中：

1. 将 `.env.example` 复制为本目录 `.env`，填写模型配置与数据库路径。
2. 在本目录创建 question.json，例如：

   ```json
   {"question": "How many schools are there?", "evidence": ""}
   ```

3. 执行 `python examples/nl2sql-react/run.py`。

`run.py` 读取本目录的 `config.yaml` 和 `.env`，由宿主按 `dataagent.model`
加载模型。供应商的请求参数可填在 `models.<别名>.extra_body`。
从旧版升级时，在 `plugins.enabled` 中选择新插件 ID，将原 `plugins.config` 参数迁入该插件 `.plugin.yaml` 的 `params`，
并移除旧配置中的 `preserve_reasoning_content`。
如果供应商要求跨工具调用回传 `reasoning_content`，需要选用支持该字段的模型客户端。

每次答案执行保存 query.sql、data.json、data.csv、metadata.json，交付选择保存 final.json。
根 Agent 可继续组织回答。多条成功 SQL 通过 select_result 选择；重复任务复用结果。
SDK 可从最终消息的 `additional_kwargs` 读取本轮的 Local 结果和所选 `query_id`。


主配置仅选择插件；业务参数修改 `plugins/nl2sql-react-example/.plugin.yaml`。首次运行前：

```bash
uv run python examples/copy_plugin.py nl2sql-react examples/nl2sql-react/plugins/nl2sql-react-example
```
