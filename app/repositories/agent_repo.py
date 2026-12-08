"""Persistence for the agent layer's own state (sessions, messages, runs,
events, tool calls). The agent layer never touches business tables."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import selectinload

from app.models import AgentMessage, AgentRun, AgentRunEvent, AgentSession, AgentToolCall
from app.repositories.base import Repository


class AgentRepository(Repository):
    async def get_session(self, session_key: str, *, for_update: bool = False) -> AgentSession | None:
        stmt = select(AgentSession).where(AgentSession.session_key == session_key)
        if for_update and self.dialect == "postgresql":
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_sessions(self, customer_number: str, offset: int, limit: int) -> tuple[list[AgentSession], int]:
        """A customer's live (not deleted) sessions, most recent activity first."""
        live = (AgentSession.customer_number == customer_number, AgentSession.deleted_at.is_(None))
        total = (await self.session.execute(select(func.count()).select_from(AgentSession).where(*live))).scalar_one()
        stmt = (
            select(AgentSession)
            .where(*live)
            .order_by(AgentSession.last_activity_at.desc(), AgentSession.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars()), int(total)

    async def soft_delete_sessions(self, customer_number: str, now: datetime) -> int:
        stmt = (
            update(AgentSession)
            .where(AgentSession.customer_number == customer_number, AgentSession.deleted_at.is_(None))
            .values(deleted_at=now, pending_action=None)
        )
        return (await self.session.execute(stmt)).rowcount or 0

    async def runs_by_id(self, run_ids: set[int]) -> dict[int, AgentRun]:
        if not run_ids:
            return {}
        rows = (await self.session.execute(select(AgentRun).where(AgentRun.id.in_(run_ids)))).scalars()
        return {r.id: r for r in rows}

    async def recent_messages(self, session_id: int, limit: int) -> list[AgentMessage]:
        stmt = (
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.id.desc())
            .limit(limit)
        )
        return list(reversed(list((await self.session.execute(stmt)).scalars())))

    async def messages_after(self, session_id: int, after_id: int | None, limit: int) -> list[AgentMessage]:
        """The latest ``limit`` messages not yet folded into the stored summary, oldest first."""
        stmt = select(AgentMessage).where(AgentMessage.session_id == session_id)
        if after_id is not None:
            stmt = stmt.where(AgentMessage.id > after_id)
        stmt = stmt.order_by(AgentMessage.id.desc()).limit(limit)
        return list(reversed(list((await self.session.execute(stmt)).scalars())))

    async def count_runs_since(self, customer_number: str, since: datetime) -> int:
        stmt = select(func.count()).select_from(AgentRun).where(
            AgentRun.customer_number == customer_number, AgentRun.started_at >= since)
        return int((await self.session.execute(stmt)).scalar_one())

    async def list_messages(self, session_id: int, offset: int, limit: int) -> tuple[list[AgentMessage], int]:
        total = (
            await self.session.execute(select(func.count()).where(AgentMessage.session_id == session_id))
        ).scalar_one()
        stmt = (
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.id)
            .offset(offset)
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars()), int(total)

    async def get_run(self, run_key: str, *, with_children: bool = False) -> AgentRun | None:
        stmt = select(AgentRun).where(AgentRun.run_key == run_key)
        if with_children:
            stmt = stmt.options(selectinload(AgentRun.events), selectinload(AgentRun.tool_calls))
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_runs(self, session_id: int, offset: int, limit: int) -> tuple[list[AgentRun], int]:
        total = (await self.session.execute(select(func.count()).where(AgentRun.session_id == session_id))).scalar_one()
        stmt = (
            select(AgentRun)
            .where(AgentRun.session_id == session_id)
            .options(selectinload(AgentRun.events), selectinload(AgentRun.tool_calls))
            .order_by(AgentRun.id)
            .offset(offset)
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars()), int(total)

    async def session_key_for(self, session_id: int) -> str:
        return (
            await self.session.execute(select(AgentSession.session_key).where(AgentSession.id == session_id))
        ).scalar_one()

    def add_events(self, events: list[AgentRunEvent], tool_calls: list[AgentToolCall]) -> None:
        self.session.add_all([*events, *tool_calls])
