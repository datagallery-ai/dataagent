"""按任务查看执行轨迹的只读路由。

OTLP 解析与记录组装在 ``dataagent/extensions/trace_records.py``；本模块只
负责会话归属校验和 REST 形状。返回的数字全部来自 trace 文件，与任务记录一致。
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import HTTPException, Query

from dataagent import find_run_record, list_run_records
from dataagent.server.envelopes import success
from dataagent.server.instances import active_agents, read_agents


def register_trace_routes(app, user_id, *, agent_header) -> None:
    """注册路由；会话归属与实例校验语义与 outputs 路由一致。"""

    @asynccontextmanager
    async def trace_root(thread_id: str, agent_id: str | None):
        # 读租约只覆盖 Runtime 查找与路径解析，比 outputs 路由（持锁做文件
        # I/O）刻意更窄：trace 解析（to_thread，include=io 时含全量 IO 展开）
        # 较慢，持锁会拖住等待读者的实例删除；解析只读已解析的路径、不触
        # Runtime 资源，且实例删除仅标记数据库并释放资源、不清理会话文件，
        # 锁外读取无失效窗口。
        if agent_id is None:
            agents = active_agents(app)
            if agents is None:
                raise HTTPException(409, "Agent runtime is not ready")
            try:
                session = agents.runtime.paths.for_session(thread_id)
            except ValueError:
                raise HTTPException(400, "Invalid session id") from None
        else:
            async with read_agents(app, agent_id) as agents:
                if agents is None:
                    # 已删除实例：会话详情与绑定产物仍可读取，trace 文件属于
                    # 实例会话目录、无绑定通道，按实例不可用处理。
                    raise HTTPException(409, "Agent instance is not loaded")
                try:
                    session = agents.runtime.paths.for_session(thread_id)
                except ValueError:
                    raise HTTPException(400, "Invalid session id") from None
        row = await app.state.sessions.get(user_id, thread_id)
        if row is None or (agent_id is not None and row["agent_id"] != agent_id):
            raise HTTPException(404, "Session not found")
        yield session

    @app.get("/api/v1/sessions/{thread_id}/traces")
    async def list_traces(
        thread_id: str,
        agent_id: str | None = agent_header,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        async with trace_root(thread_id, agent_id) as session:
            runs = await asyncio.to_thread(list_run_records, session.traces, thread_id, limit)
        return success({"threadId": thread_id, "runs": runs})

    @app.get("/api/v1/sessions/{thread_id}/traces/{run_id}")
    async def get_trace(
        thread_id: str,
        run_id: str,
        agent_id: str | None = agent_header,
        include: str = Query(default=""),
    ):
        include_io = "io" in {part.strip() for part in include.split(",") if part.strip()}
        async with trace_root(thread_id, agent_id) as session:
            record = await asyncio.to_thread(
                find_run_record, session.traces, thread_id, run_id, include_io=include_io
            )
        if record is None:
            raise HTTPException(404, f"No trace for run {run_id} in this session")
        return success(record)
