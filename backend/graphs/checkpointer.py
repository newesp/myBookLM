"""Shared AsyncSqliteSaver checkpointer helper for LangGraph workflows.

Stores LangGraph checkpoint state in `data/checkpoints.db` (separate from
`data/app.db`) so interrupted HITL workflows survive server reloads/restarts.
"""
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


@asynccontextmanager
async def open_checkpointer(db_path: Path) -> AsyncIterator[AsyncSqliteSaver]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
        yield saver
