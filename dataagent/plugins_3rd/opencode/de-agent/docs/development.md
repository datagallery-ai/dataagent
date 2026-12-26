# 开发与发布

本文面向插件维护者。安装和使用请看 [README](../README.md)。

## 开发环境

```bash
uv venv --python 3.11 .venv
source .venv/bin/activate
uv pip install --python "$VIRTUAL_ENV/bin/python" -r requirements.txt
```

该 venv 由 `uv` 创建、**没有 pip**，统一用 `uv pip install --python <venv>/bin/python ...`。

解释器解析顺序见 [配置参考](configuration.md#python-解释器)。本地开发只要先 `source .../activate`，或设置 `DE_AGENT_PYTHON`。

## 测试与校验

```bash
python -m unittest discover -s tests -q
codeagent plugin validate .
```

本地加载调试：

```bash
codeagent --plugin-dir . --skip-safe-check
```

## 打包本地 Marketplace

```bash
python scripts/build_marketplace.py
```

默认输出：

```text
dist/de-agent-market/
├── .cac-plugin/marketplace.json
├── install-linux.sh           # 一键安装脚本
├── install-windows.cmd
├── install-windows.ps1
└── plugins/de-agent/          # 插件副本，约 1.4 MB
```

同时会在 `dist/` 下生成安装包：Linux 为 `.tar.gz`，Windows 为 `.zip`，命名形如
`de-agent-market-0.1.0-linux-x86_64.tar.gz`。加 `--no-archive` 可只保留目录。

脚本会：

- 从 `.cac-plugin/plugin.json` 读取插件名和版本；
- 排除本地配置、运行产物、缓存、评测题与参考答案、`skills/readbook/` 和 `data/full_roots.csv`。包内包含 `config.json`，请保持地址和凭据字段为空。
- 生成合法的 `marketplace.json`；
- 自动执行 `codeagent plugin validate`；
- 打印安装命令。

自定义输出目录和市场名：

```bash
python scripts/build_marketplace.py /tmp/my-market my-market
```

### 离线安装包

加 `--bundle-python` 会把独立 Python 运行时和 `requirements.txt` 依赖打进插件，目标机器无需预装 Python 或访问 PyPI：

```bash
export UV_PYTHON_INSTALL_MIRROR='<Python 运行时镜像根地址>'

# 当前平台
python scripts/build_marketplace.py --bundle-python

# 在 Linux 上打 Windows 包
python scripts/build_marketplace.py --bundle-python --platform windows --arch x86_64
```

产物结构新增 `plugins/de-agent/python-runtime/`，`run_with_python.js` / `run_with_python.sh` 会在 `DE_AGENT_PYTHON`、`VIRTUAL_ENV` 之后自动使用它。包体约 150–200 MB。

注意：

- `--platform linux|windows` 与 `--arch x86_64|aarch64` 决定目标运行时；在 Linux 上可以直接打 Windows 包，无需 Windows 构建机；
- 构建机需要 `uv`。通过 `UV_PYTHON_INSTALL_MIRROR` 或 `--python-mirror` 指定运行时镜像，下载路径为 `<镜像根地址>/<PYTHON_BUILD_TAG>/<运行时压缩包名>`。脚本根据 Python 版本、平台和架构拼出包名。
- 依赖沿用 uv 的配置。可设置 `UV_INDEX_URL='<依赖索引地址>'` 或传入 `--index-url`。使用 `--offline` 时仅依赖安装走本地缓存，仍需下载 Python 运行时。
- `python-runtime/` 已加入打包排除列表，重复构建不会把它再复制进包；
- 生成的 `.tar.gz` / `.zip` 包内附带 `install-linux.sh` 或 `install-windows.cmd` / `.ps1`，解压后直接运行即可。

## Git 工作流

目标是**逐步迭代、每一步可回溯**：

1. **分支**：`main` 始终保持可加载（`plugin validate` 通过）；功能开发用 `feat/<module>`，完成并验证后合并回 `main`。
2. **提交粒度**：一个模块或一个可独立验证的变更 = 一个 commit。不要把“骨架 + 业务逻辑 + 文档”混在一个提交里。
3. **提交信息**：`<type>(<scope>): <summary>`，例如
   - `feat(server): add metadata server skeleton`
   - `feat(checks): implement check_sql static rules`
   - `test(checks): cover ddl/insert rule union`
   - `docs(readme): record M4.1 decisions`
   - `type` 取值：`feat` / `fix` / `refactor` / `test` / `docs` / `chore`。
4. **里程碑打 tag**：`m0-scaffold`、`m1-metadata`、`m2-guard`、`m3-nl2sql`、`m4-dataops-mock`、`m5-release`。
5. **提交前检查**：`codeagent plugin validate .`；涉及 MCP 时再跑对应契约测试。
6. **回溯方式**：`git log --oneline --decorate`、`git tag`、`git show <tag>`。

## 迭代计划

| 里程碑 | 内容 | 退出条件 |
| :--- | :--- | :--- |
| M0 脚手架 | manifest、目录、README、依赖清单 | `plugin validate` 通过 |
| M1 元数据 | `common/semantic_client.py` + `metadata_server.py`（7 工具） | 可查表/列/UDF/Join，证据落盘 |
| M2 文件护栏 | `checks_server.py` + `check_sql` + Hook 骨架 | 非法 DDL/INSERT 能反馈 |
| M3 NL2SQL | `agents/nl2sql.md` + 元数据/检查工具串联 | 产出唯一 INSERT |
| M4 交付闭环 | 词根、IR、`dataops_server.py`（真实/mock 双链路）、Stop 门禁 | 一期 E2E 跑通 |
| M5 发布 | 评测、文档、安装/更新/回滚 | 安装包可用 |
